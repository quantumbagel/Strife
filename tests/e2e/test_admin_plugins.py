"""Owner plugin commands and third-party plugin loading, driven through Discord."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from strife.plugins import manager as plugin_manager
from strife.plugins.errors import PluginError
from tests.harness.bot import BotHarness
from tests.harness.driver import start_match
from tests.harness.operator import (
    TEMPLATE,
    git,
    git_plugin_repo,
    owner_command,
    play_choices,
    plugins_yaml,
    stamp_template,
)
from tests.harness.render import buttons, text

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

def _write_broken_encoding(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    dest.joinpath("plugin.toml").write_bytes(
        b'key = "badenc"\nversion = "1.0.0"\n\xff\xfe not utf-8\n'
    )
    dest.joinpath("__init__.py").write_text("GAME = None\n", encoding="utf-8")


def _write_broken_types(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    dest.joinpath("plugin.toml").write_text(
        'key = "badtypes"\nversion = "1.0.0"\nplatform_version = "3.0.0"\ndependencies = 5\n',
        encoding="utf-8",
    )
    dest.joinpath("__init__.py").write_text("GAME = None\n", encoding="utf-8")


def _write_broken_syntax(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    dest.joinpath("plugin.toml").write_text(
        'key = "badsyntax"\nversion = "1.0.0"\nplatform_version = "3.0.0"\ndependencies = []\n',
        encoding="utf-8",
    )
    dest.joinpath("__init__.py").write_text("def (\n", encoding="utf-8")


def _write_broken_import(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    dest.joinpath("plugin.toml").write_text(
        'key = "boomimport"\nversion = "1.0.0"\nplatform_version = "3.0.0"\ndependencies = []\n',
        encoding="utf-8",
    )
    dest.joinpath("__init__.py").write_text(
        "raise RuntimeError('import boom')\n", encoding="utf-8"
    )


def _bump_plugin_version(repo: Path, version: str) -> None:
    toml_path = repo / "plugin.toml"
    lines = []
    for line in toml_path.read_text(encoding="utf-8").splitlines(keepends=True):
        if line.startswith("version "):
            lines.append(f'version = "{version}"\n')
        else:
            lines.append(line)
    toml_path.write_text("".join(lines), encoding="utf-8")
    game = repo / "game.py"
    game.write_text(
        game.read_text(encoding="utf-8") + f"\n# updated to {version}\n",
        encoding="utf-8",
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-m", f"bump to {version}")


def _play_values(choices: list[dict]) -> set[str]:
    return {str(c.get("value") or c.get("name") or "") for c in choices}


def _join_lobby(harness: BotHarness, channel_id: int | None = None) -> dict:
    channel = int(channel_id or harness.games_channel_id)
    for message in reversed(harness.discord.messages_in(channel)):
        if any(b.source == "join" for b in buttons(message)):
            return message
    raise AssertionError(f"no lobby with join control in {channel}")


async def _play_pass_to_win(harness: BotHarness, game_key: str) -> int:
    thread = await start_match(
        harness, game_key, creator=harness.alice, joiners=[harness.bob]
    )
    board = next(
        m
        for m in reversed(harness.thread_messages(thread.id))
        if any(b.source == "pass" for b in buttons(m))
    )
    await harness.alice.click(board, source="pass")

    async def _completed() -> bool:
        status = await harness.db.fetchval(
            "SELECT status FROM matches WHERE thread_id = $1", thread.id
        )
        return status == "completed"

    await harness.wait_for(_completed, message=f"{game_key} did not finish after Pass")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    return int(row["id"])


async def test_boot_template_plugin_is_playable(boot) -> None:
    """A valid copy of templates/game-plugin in plugins_dir is offered by /play and finishes."""
    toml = (TEMPLATE / "plugin.toml").read_text(encoding="utf-8")
    assert 'key = "my_game"' in toml
    assert "dependencies = []" in toml or "dependencies = [" in toml

    harness = await boot(
        plugins={
            "my_game": lambda dest: stamp_template(
                dest, key="my_game", name="My Game"
            )
        }
    )
    stamped = (harness.plugins_dir / "my_game" / "plugin.toml").read_text(
        encoding="utf-8"
    )
    assert 'key = "my_game"' in stamped

    choices = await play_choices(harness)
    assert "my_game" in choices
    enabled_keys = {meta.key for meta in harness.enabled_games()}
    for key in enabled_keys:
        assert key in choices, f"enabled game {key} missing from /play autocomplete"
    assert "my_game" in enabled_keys

    match_id = await _play_pass_to_win(harness, "my_game")
    row = await harness.match_row(match_id=match_id)
    assert row is not None
    assert row["game_key"] == "my_game"
    assert row["status"] == "completed"

    players = {
        r["user_id"]: r["result"]
        for r in await harness.db.fetch(
            "SELECT user_id, result FROM match_players WHERE match_id = $1",
            match_id,
        )
    }
    assert players[harness.alice.id] == "win"
    assert players[harness.bob.id] == "loss"


async def test_broken_plugins_do_not_block_good_or_builtins(boot) -> None:
    """Bad manifests/imports are skipped; a good neighbor and builtins stay playable."""
    harness = await boot(
        plugins={
            "passwin": lambda dest: stamp_template(
                dest, key="passwin", name="Pass Win"
            ),
            "badenc": _write_broken_encoding,
            "badtypes": _write_broken_types,
            "badsyntax": _write_broken_syntax,
            "boomimport": _write_broken_import,
        }
    )
    choices = await play_choices(harness)
    assert "passwin" in choices
    assert "tictactoe" in choices
    for bad in ("badenc", "badtypes", "badsyntax", "boomimport"):
        assert bad not in choices

    listing = await owner_command(harness, "strife/plugins", contains="passwin")
    assert "passwin" in listing
    assert "loaded" in listing
    assert "badsyntax" in listing
    assert "NOT loaded" in listing
    assert "boomimport" in listing
    for absent in ("badenc", "badtypes"):
        assert absent not in listing

    match_id = await _play_pass_to_win(harness, "passwin")
    row = await harness.match_row(match_id=match_id)
    assert row is not None
    assert row["status"] == "completed"
    assert row["game_key"] == "passwin"

    await harness.carol.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    lobby = next(
        m
        for m in reversed(harness.discord.messages_in(harness.games_channel_id))
        if any(b.source == "join" for b in buttons(m))
    )
    assert any(b.source == "join" and not b.disabled for b in buttons(lobby))


async def test_install_update_uninstall_local_git_and_restart(boot, tmp_path) -> None:
    """strife/install from a local git path, update, restart keeps it, uninstall removes it."""
    repo = git_plugin_repo(tmp_path / "src", key="gitpass", name="Git Pass")
    harness = await boot()
    assert "gitpass" not in await play_choices(harness)

    installed = await owner_command(
        harness,
        f"strife/install {repo}",
        contains="Installed",
        timeout=15.0,
    )
    assert "gitpass" in installed
    assert "v1.0.0" in installed
    assert "strife/sync" in installed

    state = plugins_yaml(harness)
    assert "gitpass" in (state.get("installed") or {})
    installed_src = (state["installed"]["gitpass"] or {}).get("source")
    assert installed_src is not None
    assert str(repo) == str(installed_src)
    games = yaml.safe_load(
        (harness.config_dir / "games.yaml").read_text(encoding="utf-8")
    )
    assert games["games"]["gitpass"]["enabled"] is True
    assert (harness.plugins_dir / "gitpass" / "plugin.toml").is_file()

    choices = await play_choices(harness)
    assert "gitpass" in choices
    match_id = await _play_pass_to_win(harness, "gitpass")
    finished = await harness.match_row(match_id=match_id)
    assert finished is not None
    assert finished["status"] == "completed"

    _bump_plugin_version(repo, "1.0.1")
    updated = await owner_command(
        harness,
        "strife/update gitpass",
        contains="Updated",
        timeout=15.0,
    )
    assert "gitpass" in updated
    assert "v1.0.1" in updated
    assert "Match history" in updated
    kept = await harness.db.fetchval(
        "SELECT count(*) FROM matches WHERE game_key = 'gitpass'"
    )
    assert kept == 1

    await harness.restart()
    assert "gitpass" in await play_choices(harness)
    listing = await owner_command(harness, "strife/plugins", contains="gitpass")
    assert "v1.0.1" in listing
    assert "loaded" in listing

    warn = await owner_command(
        harness,
        "strife/uninstall gitpass",
        contains="deletes all matches",
    )
    assert "strife/uninstall gitpass confirm" in warn
    assert "gitpass" in await play_choices(harness)
    assert (
        await harness.db.fetchval(
            "SELECT count(*) FROM matches WHERE game_key = 'gitpass'"
        )
        == 1
    )

    gone = await owner_command(
        harness,
        "strife/uninstall gitpass confirm",
        contains="Uninstalled",
        timeout=15.0,
    )
    assert "installed" in gone.lower()
    assert (
        await harness.db.fetchval(
            "SELECT count(*) FROM matches WHERE game_key = 'gitpass'"
        )
        == 0
    )
    assert (
        await harness.db.fetchval(
            "SELECT count(*) FROM user_game_stats WHERE game_key = 'gitpass'"
        )
        == 0
    )
    assert "gitpass" not in await play_choices(harness)
    assert not (harness.plugins_dir / "gitpass").exists()
    state = plugins_yaml(harness)
    assert "gitpass" not in (state.get("installed") or {})

    refused = await harness.alice.slash("play", game="gitpass")
    blob = "\n".join(
        text(p)
        for p in (refused.message, *refused.followups, *harness.alice.ephemerals())
        if p
    )
    assert harness.shows(blob, "errors.unknown_game") or harness.shows(
        blob, "errors.game_disabled"
    ), blob


async def test_uninstall_closes_live_lobby_and_match(harness: BotHarness) -> None:
    """Uninstall without confirm is a no-op; with confirm it stops lobby + live match and wipes data."""
    live_thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    live_row = await harness.match_row(thread_id=live_thread.id)
    assert live_row is not None
    assert live_row["status"] == "live"
    match_id = int(live_row["id"])
    board = None
    for message in reversed(harness.thread_messages(live_thread.id)):
        tiles = [b for b in buttons(message) if (b.source or "").startswith("tile_")]
        if len(tiles) == 9:
            board = message
            break
    assert board is not None
    board_id = int(board["id"])

    await harness.carol.slash("play", game="tictactoe")
    lobby = _join_lobby(harness)
    lobby_id = int(lobby["id"])

    warn = await owner_command(
        harness,
        "strife/uninstall tictactoe",
        contains="deletes all matches",
    )
    assert "strife/uninstall tictactoe confirm" in warn

    still = await harness.match_row(match_id=match_id)
    assert still is not None
    assert still["status"] == "live"
    assert harness.discord.get_message(lobby_id) is not None
    assert any(
        b.source == "join" and not b.disabled
        for b in buttons(harness.discord.get_message(lobby_id) or {})
    )
    assert "tictactoe" in await play_choices(harness)
    assert "tictactoe" not in (plugins_yaml(harness).get("removed") or [])

    reply = await owner_command(
        harness,
        "strife/uninstall tictactoe confirm",
        contains="Uninstalled",
        timeout=18.0,
    )
    assert "Stopped" in reply
    assert "live match" in reply.lower()
    assert "lobby" in reply.lower()

    assert harness.discord.get_message(lobby_id) is None
    assert (
        await harness.db.fetchval(
            "SELECT count(*) FROM matches WHERE game_key = 'tictactoe'"
        )
        == 0
    )
    assert (
        await harness.db.fetchval(
            "SELECT count(*) FROM user_game_stats WHERE game_key = 'tictactoe'"
        )
        == 0
    )
    assert (
        await harness.db.fetchval(
            "SELECT count(*) FROM moves WHERE match_id = $1", match_id
        )
        == 0
    )
    assert "tictactoe" in (plugins_yaml(harness).get("removed") or [])
    assert "tictactoe" not in await play_choices(harness)

    board_now = harness.discord.get_message(board_id)
    tiles_now = [
        b for b in buttons(board_now or {}) if (b.source or "").startswith("tile_")
    ]
    assert board_now is not None
    assert tiles_now
    assert all(b.disabled for b in tiles_now), (
        f"live match board still interactive after uninstall (board={board_now})"
    )

    for actor in (harness.alice, harness.bob, harness.carol):
        await actor.slash("play", game="connect_four")
    connect = _join_lobby(harness)
    assert any(b.source == "join" for b in buttons(connect))
    for actor in (harness.alice, harness.bob, harness.carol):
        blob = "\n".join(text(p) for p in actor.ephemerals() if p)
        assert not harness.shows(blob, "errors.already_in_session")

    refused = await harness.dave.slash("play", game="tictactoe")
    blob = "\n".join(
        text(p)
        for p in (refused.message, *refused.followups, *harness.dave.ephemerals())
        if p
    )
    assert harness.shows(blob, "errors.unknown_game") or harness.shows(
        blob, "errors.game_disabled"
    ), blob


async def test_reuninstall_wipes_leftover_history(harness: BotHarness) -> None:
    """A second uninstall of an already-removed plugin deletes leftover matches/stats."""
    first = await owner_command(
        harness,
        "strife/uninstall tictactoe confirm",
        contains="Uninstalled",
        timeout=12.0,
    )
    assert "Deleted 0 match" in first or "0 match(es)" in first
    assert "tictactoe" in (plugins_yaml(harness).get("removed") or [])

    await harness.db.execute(
        "INSERT INTO guilds (guild_id) VALUES ($1) ON CONFLICT (guild_id) DO NOTHING",
        harness.guild_id,
    )
    await harness.db.execute(
        "INSERT INTO users (user_id, display_name) VALUES ($1, $2) "
        "ON CONFLICT (user_id) DO NOTHING",
        harness.alice.id,
        harness.alice.name,
    )
    match_id = await harness.db.fetchval(
        """
        INSERT INTO matches (code, game_key, guild_id, seed, settings, status)
        VALUES ('ABC234', 'tictactoe', $1, 1, '{}'::jsonb, 'completed')
        RETURNING id
        """,
        harness.guild_id,
    )
    await harness.db.execute(
        """
        INSERT INTO match_players (match_id, seat_index, user_id, is_bot, display_name, result)
        VALUES ($1, 0, $2, FALSE, $3, 'win')
        """,
        match_id,
        harness.alice.id,
        harness.alice.name,
    )
    await harness.db.execute(
        """
        INSERT INTO moves (match_id, turn_index, actor_seat, source, arguments)
        VALUES ($1, 0, 0, 'tile_00', '{}'::jsonb)
        """,
        match_id,
    )
    await harness.db.execute(
        """
        INSERT INTO user_game_stats (user_id, game_key, wins, losses, draws, played)
        VALUES ($1, 'tictactoe', 1, 0, 0, 1)
        """,
        harness.alice.id,
    )
    assert (
        await harness.db.fetchval(
            "SELECT count(*) FROM matches WHERE game_key = 'tictactoe'"
        )
        == 1
    )

    wiped = await owner_command(
        harness,
        "strife/uninstall tictactoe confirm",
        contains="Wiped leftover history",
    )
    assert "1 match" in wiped
    assert "1 stat" in wiped
    assert (
        await harness.db.fetchval(
            "SELECT count(*) FROM matches WHERE game_key = 'tictactoe'"
        )
        == 0
    )
    assert (
        await harness.db.fetchval(
            "SELECT count(*) FROM user_game_stats WHERE game_key = 'tictactoe'"
        )
        == 0
    )
    assert (
        await harness.db.fetchval(
            "SELECT count(*) FROM moves WHERE match_id = $1", match_id
        )
        == 0
    )


async def test_disabled_game_not_offered_by_play(harness: BotHarness) -> None:
    """games.yaml enabled: false is hidden from /play autocomplete and refused if forced."""
    data = yaml.safe_load(
        (harness.config_dir / "games.yaml").read_text(encoding="utf-8")
    )
    assert data["games"]["test"]["enabled"] is False

    choices = await play_choices(harness)
    assert "test" not in choices
    assert "tictactoe" in choices

    result = await harness.alice.slash("play", game="test")
    blob = "\n".join(
        text(p)
        for p in (result.message, *result.followups, *harness.alice.ephemerals())
        if p
    )
    assert harness.shows(blob, "errors.game_disabled"), blob
    assert harness.shows(blob, "errors_help.game_disabled"), blob
    assert not any(
        b.source == "join"
        for m in harness.discord.messages_in(harness.games_channel_id)
        for b in buttons(m)
    )


async def test_strife_sync_replies_when_sync_on_start_false(
    harness: BotHarness,
) -> None:
    """With sync_on_start=False, strife/sync still upserts commands and reports the count."""
    assert harness.bot.settings.sync_on_start is False
    reply = await owner_command(harness, "strife/sync", contains="Globally synced")
    assert "command" in reply.lower()
    count = int(reply.split("Globally synced", 1)[1].split("command", 1)[0].strip())
    assert count >= 2, reply


# --- option-like git arguments ------------------------------------------------

_OPTION_LIKE = "must not start with"


@pytest.fixture
def git_calls(monkeypatch) -> list[list[str]]:
    """Every ``git`` command the plugin manager runs (the real git still runs)."""
    calls: list[list[str]] = []
    real_run = subprocess.run

    def _run(cmd, *args, **kwargs):
        if cmd and cmd[0] == "git":
            calls.append([str(part) for part in cmd])
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(plugin_manager.subprocess, "run", _run)
    return calls


async def test_install_and_update_refuse_option_like_source_and_ref(
    boot, tmp_path, git_calls
) -> None:
    repo = git_plugin_repo(tmp_path / "src", key="dashguard", name="Dash Guard")
    harness = await boot()

    git_calls.clear()
    for command in (
        "strife/install --upload-pack=grabx.git",
        "strife/install -oProxyCommand=grabx.git",
        "strife/install -x",
        f"strife/install {repo} --upload-pack=grab",
        f"strife/install {repo} -x",
    ):
        reply = await owner_command(
            harness, command, contains=_OPTION_LIKE, timeout=5.0
        )
        assert "Installed" not in reply, command
    assert not git_calls
    assert not (plugins_yaml(harness).get("installed") or {})
    assert not (harness.plugins_dir / "dashguard").exists()

    await owner_command(harness, f"strife/install {repo}", contains="Installed")
    before = (harness.plugins_dir / "dashguard" / "plugin.toml").read_bytes()
    git_calls.clear()
    reply = await owner_command(
        harness,
        "strife/update dashguard --upload-pack=grab",
        contains=_OPTION_LIKE,
        timeout=5.0,
    )
    assert "Updated" not in reply
    assert not git_calls
    assert (harness.plugins_dir / "dashguard" / "plugin.toml").read_bytes() == before


async def test_git_commands_separate_positionals_with_double_dash(
    boot, tmp_path, git_calls
) -> None:
    harness = await boot()
    repos = {
        key: git_plugin_repo(tmp_path / "src", key=key, name=key.title())
        for key in ("dashdefault", "dashbranch", "dashfull", "dashshort")
    }
    sha = {key: git(repo, "rev-parse", "HEAD") for key, repo in repos.items()}
    refs = {
        "dashdefault": "",
        "dashbranch": " main",
        "dashfull": f" {sha['dashfull']}",
        "dashshort": f" {sha['dashshort'][:8]}",
    }

    git_calls.clear()
    for key, repo in repos.items():
        await owner_command(
            harness, f"strife/install {repo}{refs[key]}", contains="Installed"
        )
        for cmd in git_calls:
            if cmd[1] not in ("clone", "remote", "fetch"):
                continue
            assert "--" in cmd, cmd
            positionals = cmd[cmd.index("--") + 1 :]
            if cmd[1] == "clone":
                assert positionals[0] == str(repo), cmd
                assert len(positionals) == 2, cmd
            elif cmd[1] == "remote":
                assert positionals == ["origin", str(repo)], cmd
            else:
                assert positionals == ["origin", sha[key]], cmd
        seen = {cmd[1] for cmd in git_calls}
        assert "clone" in seen or seen >= {"remote", "fetch"}, git_calls
        git_calls.clear()

    _bump_plugin_version(repos["dashbranch"], "1.0.1")
    await owner_command(harness, "strife/update dashbranch", contains="v1.0.1")
    clones = [cmd for cmd in git_calls if cmd[1] == "clone"]
    assert clones
    for cmd in clones:
        assert cmd[-3:-2] == ["--"], cmd
        assert cmd[-2] == str(repos["dashbranch"]), cmd


def test_git_helpers_refuse_option_like_values_before_running_git(
    tmp_path, monkeypatch
) -> None:
    def _no_git(*args, **kwargs):
        raise AssertionError("git must not run for an option-like argument")

    monkeypatch.setattr(plugin_manager.subprocess, "run", _no_git)
    for value in ("--upload-pack=x.git", "-oProxyCommand=x", "-x", "  --config=x.git"):
        with pytest.raises(PluginError, match=_OPTION_LIKE):
            plugin_manager.normalize_source(value)
    cases = (
        ("--upload-pack=x.git", None),
        ("-oProxyCommand=x", "main"),
        ("https://example.invalid/repo.git", "--upload-pack=x"),
        ("https://example.invalid/repo.git", "-b"),
        ("https://example.invalid/repo.git", "-" + "a" * 40),
    )
    for url, ref in cases:
        with pytest.raises(PluginError, match=_OPTION_LIKE):
            plugin_manager._git_clone(url, tmp_path / "src", ref)
    assert not (tmp_path / "src").exists()
