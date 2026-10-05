"""Owner plugin commands and third-party plugin loading, driven through Discord."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.harness.bot import BotHarness
from tests.harness.driver import start_match
from tests.harness.render import buttons, find_message, text

pytestmark = pytest.mark.e2e

_REPO = Path(__file__).resolve().parents[2]
_TEMPLATE = _REPO / "templates" / "game-plugin"
_BUILTIN_PLAY = (
    "tictactoe",
    "connect_four",
    "coup",
    "liars_dice",
    "mafia",
    "spyfall",
    "chess",
)

_DISABLED_UNAVAILABLE = "That game is not available."
_DISABLED_HELP = (
    "That game is disabled on this server. Pick another game from the catalog."
)
_UNINSTALL_CONFIRM_HINT = "Run `strife/uninstall {key} confirm` to proceed."
_UNINSTALL_WIPES = "This deletes all matches, replays, and stats"


def _write_template_plugin(dest: Path, *, key: str, name: str) -> None:
    """Copy ``templates/game-plugin`` and stamp a unique, deterministic key."""
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(
        _TEMPLATE, dest, ignore=shutil.ignore_patterns(".git", "__pycache__")
    )
    toml = (dest / "plugin.toml").read_text(encoding="utf-8")
    toml = toml.replace('key = "my_game"', f'key = "{key}"')
    (dest / "plugin.toml").write_text(toml, encoding="utf-8")
    game = (dest / "game.py").read_text(encoding="utf-8")
    game = game.replace('key="my_game"', f'key="{key}"')
    game = game.replace('name="My Game"', f'name="{name}"')
    game = game.replace(
        "player_order=PlayerOrder.RANDOM",
        "player_order=PlayerOrder.CREATOR_FIRST",
    )
    (dest / "game.py").write_text(game, encoding="utf-8")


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


def _git(cwd: Path, *args: str) -> None:
    ident = [
        "-c",
        "user.email=e2e@strife.test",
        "-c",
        "user.name=e2e",
        "-c",
        "core.hooksPath=/dev/null",
    ]
    result = subprocess.run(
        ["git", *ident, *args],
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"git {args} failed in {cwd}: {result.stderr.strip() or result.stdout.strip()}"
        )


def _git_plugin_repo(root: Path, *, key: str, name: str) -> Path:
    dest = root / key
    _write_template_plugin(dest, key=key, name=name)
    _git(dest, "init", "-b", "main")
    _git(dest, "add", "-A")
    _git(dest, "commit", "-m", "initial plugin")
    return dest.resolve()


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
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", f"bump to {version}")


def _play_values(choices: list[dict]) -> set[str]:
    return {str(c.get("value") or c.get("name") or "") for c in choices}


def _plugins_yaml(harness: BotHarness) -> dict:
    path = harness.config_dir / "plugins.yaml"
    if not path.exists():
        return {"removed": [], "installed": {}}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    assert isinstance(data, dict)
    return data


def _new_bot_text(harness: BotHarness, before_ids: set[int]) -> str:
    blobs = []
    for message in harness.discord.messages_in(harness.games_channel_id):
        if int(message["id"]) in before_ids:
            continue
        blob = text(message)
        if blob:
            blobs.append(blob)
    return "\n".join(blobs)


async def _owner_admin(
    harness: BotHarness,
    command: str,
    *,
    contains: str,
    timeout: float = 12.0,
) -> str:
    """Send an owner ``strife/`` command and wait for a bot reply containing *contains*.

    Product listens for content starting with ``strife/`` (``strife/commands/admin.py:54``),
    not the mention prefix. ``FakeUser.say`` still marks the bot as mentioned.
    """
    channel = harness.games_channel_id
    before = {int(m["id"]) for m in harness.discord.messages_in(channel)}
    await harness.owner.say(channel, command)

    def _found() -> bool:
        return contains in _new_bot_text(harness, before)

    await harness.wait_for(
        _found,
        timeout=timeout,
        message=f"no owner-command reply containing {contains!r} after {command!r}",
    )
    return _new_bot_text(harness, before)


async def _play_choices(harness: BotHarness, user=None) -> set[str]:
    actor = user or harness.alice
    return _play_values(await actor.autocomplete("play", focused="game"))


async def _play_pass_to_win(harness: BotHarness, game_key: str) -> int:
    thread = await start_match(
        harness, game_key, creator=harness.alice, joiners=[harness.bob]
    )
    board = find_message(harness.thread_messages(thread.id), button_label="Pass")
    await harness.alice.click(board, label="Pass")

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
    toml = (_TEMPLATE / "plugin.toml").read_text(encoding="utf-8")
    assert 'key = "my_game"' in toml
    assert "dependencies = []" in toml or "dependencies = [" in toml

    harness = await boot(
        plugins={
            "my_game": lambda dest: _write_template_plugin(
                dest, key="my_game", name="My Game"
            )
        }
    )
    stamped = (harness.plugins_dir / "my_game" / "plugin.toml").read_text(
        encoding="utf-8"
    )
    assert 'key = "my_game"' in stamped

    choices = await _play_choices(harness)
    assert "my_game" in choices
    for key in _BUILTIN_PLAY:
        assert key in choices, (
            f"builtin {key} missing from /play after third-party boot"
        )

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
            "passwin": lambda dest: _write_template_plugin(
                dest, key="passwin", name="Pass Win"
            ),
            "badenc": _write_broken_encoding,
            "badtypes": _write_broken_types,
            "badsyntax": _write_broken_syntax,
            "boomimport": _write_broken_import,
        }
    )
    choices = await _play_choices(harness)
    assert "passwin" in choices
    assert "tictactoe" in choices
    for bad in ("badenc", "badtypes", "badsyntax", "boomimport"):
        assert bad not in choices

    listing = await _owner_admin(harness, "strife/plugins", contains="passwin")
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
    lobby = find_message(
        harness.discord.messages_in(harness.games_channel_id),
        button_label="Join",
    )
    assert any((b.label or "") == "Join" and not b.disabled for b in buttons(lobby))


async def test_install_update_uninstall_local_git_and_restart(boot, tmp_path) -> None:
    """strife/install from a local git path, update, restart keeps it, uninstall removes it."""
    repo = _git_plugin_repo(tmp_path / "src", key="gitpass", name="Git Pass")
    harness = await boot()
    assert "gitpass" not in await _play_choices(harness)

    installed = await _owner_admin(
        harness,
        f"strife/install {repo}",
        contains="Installed **gitpass**",
        timeout=15.0,
    )
    assert "v1.0.0" in installed
    assert "strife/sync" in installed

    state = _plugins_yaml(harness)
    assert "gitpass" in (state.get("installed") or {})
    assert str(repo) in str((state["installed"]["gitpass"] or {}).get("source") or repo)
    games = yaml.safe_load(
        (harness.config_dir / "games.yaml").read_text(encoding="utf-8")
    )
    assert games["games"]["gitpass"]["enabled"] is True
    assert (harness.plugins_dir / "gitpass" / "plugin.toml").is_file()

    choices = await _play_choices(harness)
    assert "gitpass" in choices
    match_id = await _play_pass_to_win(harness, "gitpass")
    finished = await harness.match_row(match_id=match_id)
    assert finished is not None
    assert finished["status"] == "completed"

    _bump_plugin_version(repo, "1.0.1")
    updated = await _owner_admin(
        harness,
        "strife/update gitpass",
        contains="Updated **gitpass** to v1.0.1",
        timeout=15.0,
    )
    assert "Match history was kept" in updated
    kept = await harness.db.fetchval(
        "SELECT count(*) FROM matches WHERE game_key = 'gitpass'"
    )
    assert kept == 1

    await harness.restart()
    assert "gitpass" in await _play_choices(harness)
    listing = await _owner_admin(harness, "strife/plugins", contains="gitpass")
    assert "v1.0.1" in listing
    assert "loaded" in listing

    warn = await _owner_admin(
        harness,
        "strife/uninstall gitpass",
        contains=_UNINSTALL_WIPES,
    )
    assert _UNINSTALL_CONFIRM_HINT.format(key="gitpass") in warn
    assert "gitpass" in await _play_choices(harness)
    assert (
        await harness.db.fetchval(
            "SELECT count(*) FROM matches WHERE game_key = 'gitpass'"
        )
        == 1
    )

    gone = await _owner_admin(
        harness,
        "strife/uninstall gitpass confirm",
        contains="Uninstalled **gitpass**",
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
    assert "gitpass" not in await _play_choices(harness)
    assert not (harness.plugins_dir / "gitpass").exists()
    state = _plugins_yaml(harness)
    assert "gitpass" not in (state.get("installed") or {})

    refused = await harness.alice.slash("play", game="gitpass")
    blob = "\n".join(
        text(p)
        for p in (refused.message, *refused.followups, *harness.alice.ephemerals())
        if p
    )
    assert "not recognized" in blob.lower() or "not available" in blob.lower(), blob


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
    lobby = find_message(
        harness.discord.messages_in(harness.games_channel_id),
        button_label="Join",
    )
    lobby_id = int(lobby["id"])

    warn = await _owner_admin(
        harness,
        "strife/uninstall tictactoe",
        contains=_UNINSTALL_WIPES,
    )
    assert _UNINSTALL_CONFIRM_HINT.format(key="tictactoe") in warn

    still = await harness.match_row(match_id=match_id)
    assert still is not None
    assert still["status"] == "live"
    assert harness.discord.get_message(lobby_id) is not None
    assert any(
        (b.label or "") == "Join" and not b.disabled
        for b in buttons(harness.discord.get_message(lobby_id) or {})
    )
    assert "tictactoe" in await _play_choices(harness)
    assert "tictactoe" not in (_plugins_yaml(harness).get("removed") or [])

    reply = await _owner_admin(
        harness,
        "strife/uninstall tictactoe confirm",
        contains="Uninstalled **tictactoe**",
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
    assert "tictactoe" in (_plugins_yaml(harness).get("removed") or [])
    assert "tictactoe" not in await _play_choices(harness)

    thread_blob = "\n".join(text(m) for m in harness.thread_messages(live_thread.id))
    games_blob = "\n".join(
        text(m) for m in harness.discord.messages_in(harness.games_channel_id)
    )
    visible = f"{thread_blob}\n{games_blob}".lower()
    board_now = harness.discord.get_message(board_id)
    tiles_now = [
        b for b in buttons(board_now or {}) if (b.source or "").startswith("tile_")
    ]
    abandoned_notice = "uninstalled" in visible or "abandoned" in visible
    board_disabled = bool(tiles_now) and all(b.disabled for b in tiles_now)
    if not abandoned_notice and not board_disabled:
        pytest.fail(
            "live match was not visibly abandoned "
            f"(thread/lobby text empty of Uninstalled/Abandoned; board={board_now})"
        )
    stored_thread = harness.discord.channels.get(live_thread.id)
    if stored_thread is not None:
        assert stored_thread.locked or abandoned_notice or board_disabled

    for actor in (harness.alice, harness.bob, harness.carol):
        await actor.slash("play", game="connect_four")
    connect = find_message(
        harness.discord.messages_in(harness.games_channel_id),
        button_label="Join",
    )
    assert any((b.label or "") == "Join" for b in buttons(connect))
    busy = "already in an active lobby or match"
    for actor in (harness.alice, harness.bob, harness.carol):
        blob = "\n".join(text(p) for p in actor.ephemerals() if p)
        assert busy not in blob.lower()

    refused = await harness.dave.slash("play", game="tictactoe")
    blob = "\n".join(
        text(p)
        for p in (refused.message, *refused.followups, *harness.dave.ephemerals())
        if p
    )
    assert "not recognized" in blob.lower() or "not available" in blob.lower(), blob


async def test_reuninstall_wipes_leftover_history(harness: BotHarness) -> None:
    """A second uninstall of an already-removed plugin deletes leftover matches/stats."""
    first = await _owner_admin(
        harness,
        "strife/uninstall tictactoe confirm",
        contains="Uninstalled **tictactoe**",
        timeout=12.0,
    )
    assert "Deleted 0 match" in first or "0 match(es)" in first
    assert "tictactoe" in (_plugins_yaml(harness).get("removed") or [])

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

    wiped = await _owner_admin(
        harness,
        "strife/uninstall tictactoe confirm",
        contains="Wiped leftover history for `tictactoe`",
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

    choices = await _play_choices(harness)
    assert "test" not in choices
    assert "tictactoe" in choices

    result = await harness.alice.slash("play", game="test")
    blob = "\n".join(
        text(p)
        for p in (result.message, *result.followups, *harness.alice.ephemerals())
        if p
    )
    assert _DISABLED_UNAVAILABLE in blob, blob
    assert _DISABLED_HELP in blob, blob
    with pytest.raises(AssertionError, match="no message matched"):
        find_message(
            harness.discord.messages_in(harness.games_channel_id),
            button_label="Join",
        )


async def test_strife_sync_replies_when_sync_on_start_false(
    harness: BotHarness,
) -> None:
    """With sync_on_start=False, strife/sync still upserts commands and reports the count."""
    assert harness.bot.settings.sync_on_start is False
    reply = await _owner_admin(harness, "strife/sync", contains="Globally synced")
    assert "command" in reply.lower()
    count = int(reply.split("Globally synced", 1)[1].split("command", 1)[0].strip())
    assert count >= 2, reply
