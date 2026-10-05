"""Owner ``strife/`` commands, plugin install/update/deps, and the plugins CLI."""

from __future__ import annotations

import base64
import runpy
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.harness.bot import BotHarness
from tests.harness.driver import start_match
from tests.harness.fake_discord import (
    StoredChannel,
    StoredEmoji,
    _ids_from_route,
)
from tests.harness.render import buttons, find_message, text
from tests.harness.users import FakeUser

pytestmark = pytest.mark.e2e

_REPO = Path(__file__).resolve().parents[2]
_TEMPLATE = _REPO / "templates" / "game-plugin"

# 1x1 PNG. Written into plugin emoji/ (and briefly into cwd assets/emoji) for
# ``strife/emoji`` uploads — FakeDiscord implements application-emoji REST.
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _git(cwd: Path, *args: str) -> str:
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
            f"git {args} failed in {cwd}: "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )
    return result.stdout.strip()


def _stamp_template(
    dest: Path,
    *,
    key: str,
    name: str,
    deps: list[str] | None = None,
) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(
        _TEMPLATE, dest, ignore=shutil.ignore_patterns(".git", "__pycache__")
    )
    toml = (dest / "plugin.toml").read_text(encoding="utf-8")
    toml = toml.replace('key = "my_game"', f'key = "{key}"')
    if deps is not None:
        rendered = ", ".join(f'"{item}"' for item in deps)
        toml = toml.replace("dependencies = []", f"dependencies = [{rendered}]")
    (dest / "plugin.toml").write_text(toml, encoding="utf-8")
    game = (dest / "game.py").read_text(encoding="utf-8")
    game = game.replace('key="my_game"', f'key="{key}"')
    game = game.replace('name="My Game"', f'name="{name}"')
    game = game.replace(
        "player_order=PlayerOrder.RANDOM",
        "player_order=PlayerOrder.CREATOR_FIRST",
    )
    (dest / "game.py").write_text(game, encoding="utf-8")


def _write_emoji_kit(dest: Path, *, valid: bool = True, invalid_n: int = 0) -> None:
    folder = dest / "emoji"
    folder.mkdir(parents=True, exist_ok=True)
    if valid:
        (folder / "game.png").write_bytes(_TINY_PNG)
        (folder / "game.gif").write_bytes(_TINY_PNG)
        (folder / "notes.txt").write_text("ignored suffix\n", encoding="utf-8")
    for i in range(invalid_n):
        (folder / f"x-{i}.png").write_bytes(_TINY_PNG)


def _git_plugin_repo(
    root: Path,
    *,
    key: str,
    name: str,
    deps: list[str] | None = None,
    broken: str | None = None,
    emoji: bool = False,
) -> Path:
    dest = root / key
    _stamp_template(dest, key=key, name=name, deps=deps)
    if emoji:
        _write_emoji_kit(dest, valid=True, invalid_n=16)
    if broken == "no_game":
        (dest / "__init__.py").write_text("GAME = None\n", encoding="utf-8")
    elif broken == "syntax":
        (dest / "__init__.py").write_text("def (\n", encoding="utf-8")
    _git(dest, "init", "-b", "main")
    _git(dest, "add", "-A")
    _git(dest, "commit", "-m", "initial plugin")
    return dest.resolve()


def _commit_break_init(repo: Path) -> None:
    (repo / "__init__.py").write_text("raise RuntimeError('update boom')\n")
    _bump_version(repo, "1.0.1")


def _bump_version(repo: Path, version: str) -> None:
    toml_path = repo / "plugin.toml"
    lines = []
    for line in toml_path.read_text(encoding="utf-8").splitlines(keepends=True):
        if line.startswith("version "):
            lines.append(f'version = "{version}"\n')
        else:
            lines.append(line)
    toml_path.write_text("".join(lines), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", f"bump to {version}")


def _write_manifest(dest: Path, key: str, **extra: str) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    deps = extra.pop("dependencies", "[]")
    version = extra.pop("version", "1.0.0")
    platform = extra.pop("platform_version", "3.0.0")
    body = (
        f'key = "{key}"\n'
        f'version = "{version}"\n'
        f'platform_version = "{platform}"\n'
        f"dependencies = {deps}\n"
    )
    (dest / "plugin.toml").write_text(body, encoding="utf-8")


def _write_broken_import(dest: Path) -> None:
    _write_manifest(dest, "opboom")
    (dest / "__init__.py").write_text("raise RuntimeError('import boom')\n")


def _write_no_init(dest: Path) -> None:
    _write_manifest(dest, "opnoinit")


def _write_wrong_key(dest: Path) -> None:
    _stamp_template(dest, key="opwrong", name="Wrong Key")
    game = (dest / "game.py").read_text(encoding="utf-8")
    (dest / "game.py").write_text(
        game.replace('key="opwrong"', 'key="otherkey"'),
        encoding="utf-8",
    )


def _write_no_play(dest: Path) -> None:
    _write_manifest(dest, "opplay")
    (dest / "__init__.py").write_text("from .game import GAME\n", encoding="utf-8")
    (dest / "game.py").write_text(
        """\
from strife.engine.game import Game
from strife.engine.metadata import GameMetadata, PlayerCount
from strife.presentation.components import LayoutView

class NoPlay(Game):
    metadata = GameMetadata(
        key="opplay", name="No Play", player_count=PlayerCount(fixed=2)
    )
    def render(self, ctx, *, lead=None, prefix_emoji=None):
        return LayoutView()

GAME = NoPlay
""",
        encoding="utf-8",
    )


def _write_no_bot_move(dest: Path) -> None:
    _write_manifest(dest, "opbots")
    (dest / "__init__.py").write_text("from .game import GAME\n", encoding="utf-8")
    (dest / "game.py").write_text(
        """\
from strife.engine.game import Game
from strife.engine.metadata import BotSpec, PlayerCount, game_metadata_from
from strife.engine.players import GameOutcome, Result
from strife.presentation.components import LayoutView

@game_metadata_from(
    key="opbots",
    name="No Bot Move",
    bots=(BotSpec("easy", "x"),),
    player_count=PlayerCount(fixed=2),
)
class NoBot(Game):
    async def play(self, ctx):
        return GameOutcome(
            results={0: Result.WIN, 1: Result.LOSS},
            summary={},
            description="x",
            player_descriptions={0: "Won", 1: "Lost"},
        )
    def render(self, ctx, *, lead=None, prefix_emoji=None):
        return LayoutView()

GAME = NoBot
""",
        encoding="utf-8",
    )


def _write_no_remove(dest: Path) -> None:
    _write_manifest(dest, "oprm")
    (dest / "__init__.py").write_text("from .game import GAME\n", encoding="utf-8")
    (dest / "game.py").write_text(
        """\
from strife.engine.game import Game
from strife.engine.metadata import PlayerCount, game_metadata_from
from strife.engine.players import GameOutcome, Result
from strife.presentation.components import LayoutView

@game_metadata_from(
    key="oprm",
    name="No Remove",
    supports_player_removal=True,
    player_count=PlayerCount(fixed=2),
)
class NoRemove(Game):
    async def play(self, ctx):
        return GameOutcome(
            results={0: Result.WIN, 1: Result.LOSS},
            summary={},
            description="x",
            player_descriptions={0: "Won", 1: "Lost"},
        )
    def render(self, ctx, *, lead=None, prefix_emoji=None):
        return LayoutView()

GAME = NoRemove
""",
        encoding="utf-8",
    )


def _write_platform(dest: Path) -> None:
    _stamp_template(dest, key="opplat", name="Far Future")
    toml = (dest / "plugin.toml").read_text(encoding="utf-8")
    (dest / "plugin.toml").write_text(
        toml.replace('platform_version = "3.0.0"', 'platform_version = "99.0.0"'),
        encoding="utf-8",
    )


def _write_reserved(dest: Path) -> None:
    _write_manifest(dest, "play")
    (dest / "__init__.py").write_text("GAME = None\n", encoding="utf-8")


def _write_bad_toml_types(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "plugin.toml").write_text(
        'key = "optypes"\nversion = "1.0.0"\n'
        'platform_version = "3.0.0"\ndependencies = 5\n',
        encoding="utf-8",
    )
    (dest / "__init__.py").write_text("GAME = None\n", encoding="utf-8")


def _write_host_dep(dest: Path) -> None:
    _write_manifest(dest, "ophost", dependencies='["discord.py"]')
    (dest / "__init__.py").write_text("GAME = None\n", encoding="utf-8")


def _write_pytest_dep(dest: Path) -> None:
    _stamp_template(dest, key="opdep", name="Has Pytest", deps=["pytest>=8"])
    init = dest / "__init__.py"
    init.write_text(
        "from strife.plugins.deps import check_dependencies, distribution_name\n"
        "assert check_dependencies(['pytest>=8']) is True\n"
        "assert check_dependencies(['no-such-strife-pkg-zzzzz']) is False\n"
        "assert distribution_name('pytest>=8') == 'pytest'\n"
        + init.read_text(encoding="utf-8"),
        encoding="utf-8",
    )


def _write_string_dep(dest: Path) -> None:
    _stamp_template(dest, key="opstrd", name="String Dep", deps=None)
    toml = (dest / "plugin.toml").read_text(encoding="utf-8")
    toml = toml.replace("dependencies = []", 'dependencies = "pytest>=8"')
    (dest / "plugin.toml").write_text(toml, encoding="utf-8")


def _write_marker_dep(dest: Path) -> None:
    _stamp_template(
        dest,
        key="opmark",
        name="Marker Dep",
        deps=["no-such-strife-pkg; python_version < '0'"],
    )


def _write_missing_dep(dest: Path) -> None:
    _stamp_template(
        dest,
        key="opmiss",
        name="Missing Dep",
        deps=["not-a-real-strife-extra"],
    )


def _write_no_game_attr(dest: Path) -> None:
    _write_manifest(dest, "opnogame")
    (dest / "__init__.py").write_text("x = 1\n", encoding="utf-8")


def _write_no_metadata(dest: Path) -> None:
    _write_manifest(dest, "opmeta")
    (dest / "__init__.py").write_text("from .game import GAME\n", encoding="utf-8")
    (dest / "game.py").write_text(
        """\
from strife.engine.game import Game
from strife.engine.players import GameOutcome, Result
from strife.presentation.components import LayoutView

class Bare(Game):
    async def play(self, ctx):
        return GameOutcome(
            results={0: Result.WIN, 1: Result.LOSS},
            summary={},
            description="x",
            player_descriptions={0: "Won", 1: "Lost"},
        )
    def render(self, ctx, *, lead=None, prefix_emoji=None):
        return LayoutView()

GAME = Bare
""",
        encoding="utf-8",
    )


def _write_empty_version(dest: Path) -> None:
    _write_manifest(dest, "opver", version="")
    (dest / "__init__.py").write_text("GAME = None\n", encoding="utf-8")


def _write_bad_version(dest: Path) -> None:
    _write_manifest(dest, "opver2", version="not.a.version")
    (dest / "__init__.py").write_text("GAME = None\n", encoding="utf-8")


def _write_dash_req(dest: Path) -> None:
    _write_manifest(dest, "opdash", dependencies='["-r requirements.txt"]')
    (dest / "__init__.py").write_text("GAME = None\n", encoding="utf-8")


def _write_url_dep(dest: Path) -> None:
    _write_manifest(
        dest,
        "opurl",
        dependencies='["demo @ https://example.invalid/demo.whl"]',
    )
    (dest / "__init__.py").write_text("GAME = None\n", encoding="utf-8")


def _plugins_yaml(harness: BotHarness) -> dict[str, Any]:
    path = harness.config_dir / "plugins.yaml"
    if not path.exists():
        return {"removed": [], "installed": {}}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    assert isinstance(data, dict)
    return data


def _games_yaml(harness: BotHarness) -> dict[str, Any]:
    data = yaml.safe_load(
        (harness.config_dir / "games.yaml").read_text(encoding="utf-8")
    )
    assert isinstance(data, dict)
    return data


def _new_bot_text(harness: BotHarness, before_ids: set[int], channel: int) -> str:
    blobs = []
    for message in harness.discord.messages_in(channel):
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
    timeout: float = 15.0,
    channel: int | None = None,
) -> str:
    """Send ``strife/...`` and wait for a bot reply containing *contains*."""
    channel_id = harness.games_channel_id if channel is None else channel
    before = {int(m["id"]) for m in harness.discord.messages_in(channel_id)}
    await harness.owner.say(channel_id, command)

    def _found() -> bool:
        return contains in _new_bot_text(harness, before, channel_id)

    await harness.wait_for(
        _found,
        timeout=timeout,
        message=f"no owner-command reply containing {contains!r} after {command!r}",
    )
    return _new_bot_text(harness, before, channel_id)


async def _play_choices(harness: BotHarness) -> set[str]:
    choices = await harness.alice.autocomplete("play", focused="game")
    return {str(c.get("value") or c.get("name") or "") for c in choices}


def _patch_command_fetch(harness: BotHarness) -> None:
    """HARNESS GAP: FakeDiscord implements PUT command sync but not GET fetch.

    Guild ``strife/sync`` / ``strife/treediff`` call ``tree.fetch_commands``.
    Persist PUTs and serve them on GET. Belongs on FakeDiscord itself.
    """
    fake = harness.discord
    orig = fake.handle_http
    store_global: list[Any] = []
    store_guild: dict[int, list[Any]] = {}

    async def handle_http(route, **kwargs: Any) -> Any:
        method = route.method.upper()
        path = route.path
        if method == "GET" and path == "/applications/{application_id}/commands":
            fake.rest_call_count += 1
            fake._consume_fail_next(method, path)
            return list(store_global)
        if (
            method == "GET"
            and path == "/applications/{application_id}/guilds/{guild_id}/commands"
        ):
            fake.rest_call_count += 1
            fake._consume_fail_next(method, path)
            gid = int(_ids_from_route(route)["guild_id"])
            return list(store_guild.get(gid, []))
        result = await orig(route, **kwargs)
        if method == "PUT" and path == "/applications/{application_id}/commands":
            store_global[:] = list(result or [])
        elif (
            method == "PUT"
            and path == "/applications/{application_id}/guilds/{guild_id}/commands"
        ):
            gid = int(_ids_from_route(route)["guild_id"])
            store_guild[gid] = list(result or [])
        return result

    fake.handle_http = handle_http  # type: ignore[method-assign]


def _ensure_dm_channel(harness: BotHarness, user: FakeUser) -> int:
    fake = harness.discord
    existing = fake.dms.get(user.id)
    if existing is not None:
        return existing
    channel = StoredChannel(
        id=fake.ids.next(),
        guild_id=None,
        name="",
        type=1,
        recipient_id=user.id,
    )
    fake.channels[channel.id] = channel
    fake.dms[user.id] = channel.id
    if fake.bot is not None:
        fake.bot._connection.parse_channel_create(channel.payload(fake))
    return channel.id


def _write_emoji_plugin(dest: Path) -> None:
    _stamp_template(dest, key="opem", name="Emoji Pack")
    _write_emoji_kit(dest, valid=True, invalid_n=16)


# ---------------------------------------------------------------------------
# Command parsing / usage
# ---------------------------------------------------------------------------


async def test_unknown_quoting_and_usage_errors(harness: BotHarness) -> None:
    channel = harness.games_channel_id
    before = {int(m["id"]) for m in harness.discord.messages_in(channel)}
    await harness.owner.say(channel, "strife/")
    await harness.owner.say(channel, "hello there")
    assert _new_bot_text(harness, before, channel) == ""

    quoted = await _owner_admin(
        harness, 'strife/install "unterminated', contains="quoting"
    )
    assert "Usage" in quoted or "quoting" in quoted.lower()

    unknown = await _owner_admin(harness, "strife/nope", contains="Unknown")
    assert "nope" in unknown

    install_usage = await _owner_admin(harness, "strife/install", contains="Usage")
    assert "install" in install_usage
    too_many = await _owner_admin(harness, "strife/install a b c", contains="Usage")
    assert "install" in too_many

    update_usage = await _owner_admin(harness, "strife/update", contains="Usage")
    assert "update" in update_usage
    uninstall_usage = await _owner_admin(harness, "strife/uninstall", contains="Usage")
    assert "uninstall" in uninstall_usage

    db_hint = await _owner_admin(harness, "strife/dbreset", contains="dbreset")
    assert "confirm" in db_hint

    nohost = await _owner_admin(
        harness, "strife/install owner/reponame", contains="host"
    )
    assert "github.com" in nohost or "host" in nohost.lower()


async def test_sync_clear_treediff_global_local_guild_and_dm(
    harness: BotHarness,
) -> None:
    _patch_command_fetch(harness)
    global_reply = await _owner_admin(
        harness, "strife/sync", contains="Globally synced"
    )
    assert "command" in global_reply.lower()

    local = await _owner_admin(harness, "strife/sync local", contains="Synced")
    assert "guild" in local.lower() or "this guild" in local.lower()
    assert "globally" in local.lower()
    assert "strife/clear local" in local

    gid = harness.guild_id
    by_id = await _owner_admin(harness, f"strife/sync {gid}", contains="Synced")
    assert str(gid) in by_id
    assert f"strife/clear {gid}" in by_id

    harness.discord.fail_next(
        "GET", "/applications/{application_id}/commands", status=500
    )
    fetch_fail = await _owner_admin(harness, "strife/sync local", contains="Synced")
    assert "clear" in fetch_fail.lower()
    assert "globally" in fetch_fail.lower()

    dm = _ensure_dm_channel(harness, harness.owner)
    dm_reply = await _owner_admin(
        harness, "strife/sync local", contains="DM", channel=dm
    )
    assert "local" in dm_reply.lower() or "server" in dm_reply.lower()

    bad_target = await _owner_admin(
        harness, "strife/sync not-a-guild", contains="Invalid target"
    )
    assert "not-a-guild" in bad_target
    extra = await _owner_admin(harness, "strife/sync local extra", contains="Usage")
    assert "sync" in extra.lower()

    diff = await _owner_admin(harness, "strife/treediff", contains="Remote:")
    assert "Local" in diff
    assert "only" in diff.lower() or "Remote:" in diff

    cleared_guild = await _owner_admin(
        harness, "strife/clear local", contains="Cleared"
    )
    assert "guild" in cleared_guild.lower()
    cleared_id = await _owner_admin(harness, f"strife/clear {gid}", contains="Cleared")
    assert str(gid) in cleared_id
    cleared_global = await _owner_admin(
        harness, "strife/clear", contains="Cleared global"
    )
    assert "sync" in cleared_global.lower()


# ---------------------------------------------------------------------------
# dbreset / emoji
# ---------------------------------------------------------------------------


async def test_dbreset_refused_while_live_then_wipes_and_remigrates(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    live = await harness.match_row(thread_id=thread.id)
    assert live is not None and live["status"] == "live"

    await harness.carol.slash(
        "play", game="connect_four", channel=harness.games_channel_id
    )
    lobby = find_message(
        harness.discord.messages_in(harness.games_channel_id),
        button_label="Join",
    )
    assert any(
        (b.source or "") == "join" or (b.label or "") == "Join" for b in buttons(lobby)
    )

    refused = await _owner_admin(
        harness, "strife/dbreset confirm", contains="Not resetting"
    )
    assert "live" in refused.lower()
    assert "lobby" in refused.lower()
    still = await harness.match_row(thread_id=thread.id)
    assert still is not None and still["status"] == "live"

    await harness.alice.slash("strife", subcommand="forfeit", channel=thread.id)

    async def _match_done() -> bool:
        row = await harness.match_row(thread_id=thread.id)
        return row is not None and row["status"] != "live"

    await harness.wait_for(_match_done, message="forfeit never ended the live match")
    lobby = harness.discord.get_message(int(lobby["id"]))
    assert lobby is not None
    await harness.carol.click(lobby, source="leave")
    await harness.settle()

    n_before = await harness.db.fetchval("SELECT count(*) FROM matches")
    assert n_before >= 1
    wiped = await _owner_admin(
        harness, "strife/dbreset confirm", contains="Database reset"
    )
    assert "migration" in wiped.lower()
    assert await harness.db.fetchval("SELECT count(*) FROM matches") == 0
    assert await harness.db.fetchval("SELECT count(*) FROM users") == 0
    migrated = await harness.db.fetchval("SELECT count(*) FROM schema_migrations")
    assert migrated >= 1
    # Tables still exist (reset + re-apply), so a new lobby can persist.
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    find_message(
        harness.discord.messages_in(harness.games_channel_id),
        button_label="Join",
    )


async def test_uninstall_stops_live_match_and_lobby(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    live = await harness.match_row(thread_id=thread.id)
    assert live is not None and live["status"] == "live"
    await harness.carol.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    find_message(
        harness.discord.messages_in(harness.games_channel_id),
        button_label="Join",
    )
    gone = await _owner_admin(
        harness,
        "strife/uninstall tictactoe confirm",
        contains="Uninstalled **tictactoe**",
        timeout=18.0,
    )
    assert "Stopped" in gone
    assert "tictactoe" in (_plugins_yaml(harness).get("removed") or [])
    assert "tictactoe" not in await _play_choices(harness)
    assert (
        await harness.db.fetchval(
            "SELECT count(*) FROM matches WHERE game_key = 'tictactoe'"
        )
        == 0
    )


async def test_emoji_upload_plugin_art_failures_and_stale_delete(boot) -> None:
    assets = Path.cwd() / "assets" / "emoji"
    added: list[Path] = []
    try:
        if assets.is_dir():
            skip = assets / "not_in_base_set.png"
            skip.write_bytes(_TINY_PNG)
            added.append(skip)
            for stem in ("success", "loading"):
                path = assets / f"{stem}.png"
                path.write_bytes(_TINY_PNG)
                added.append(path)

        harness = await boot(plugins={"opem": _write_emoji_plugin})
        stale = StoredEmoji(id=harness.discord.ids.next(), name="stale_from_old_plugin")
        harness.discord.emojis[stale.id] = stale
        harness.discord.fail_next(
            "DELETE",
            "/applications/{application_id}/emojis/{emoji_id}",
            status=500,
        )
        first = await _owner_admin(
            harness, "strife/emoji", contains="Uploaded", timeout=20.0
        )
        assert "application emoji" in first.lower()
        assert "failed" in first.lower()
        assert "x-0" in first or "opem_x" in first
        assert "more" in first.lower()
        names = {e.name for e in harness.discord.emojis.values()}
        assert "opem_game" in names

        harness.discord.fail_next(
            "PUT",
            "/channels/{channel_id}/messages/{message_id}/reactions/{emoji}/@me",
            status=500,
        )
        listing = await _owner_admin(harness, "strife/plugins", contains="opem")
        assert "opem" in listing

        harness.discord.fail_next(
            "POST",
            "/applications/{application_id}/emojis",
            status=500,
            message="upload exploded",
        )
        failed = await _owner_admin(
            harness, "strife/emoji", contains="failed", timeout=20.0
        )
        assert "retry" in failed.lower()

        harness.discord.fail_next(
            "GET", "/applications/{application_id}/emojis", status=500
        )
        harness.discord.fail_next("POST", "/channels/{channel_id}/messages", status=500)
        before = {
            int(m["id"]) for m in harness.discord.messages_in(harness.games_channel_id)
        }
        await harness.owner.say(harness.games_channel_id, "strife/emoji")
        await harness.settle()
        # GET fails the command; POST reply also fails so there may be no body.
        blob = _new_bot_text(harness, before, harness.games_channel_id)
        assert "Uploaded" not in blob
    finally:
        for path in added:
            path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# plugins listing / install / update / uninstall
# ---------------------------------------------------------------------------


async def test_plugins_listing_loaded_hidden_and_not_loaded(boot) -> None:
    harness = await boot(
        plugins={
            "opboom": _write_broken_import,
            "opdep": _write_pytest_dep,
            "opstrd": _write_string_dep,
            "opmark": _write_marker_dep,
        }
    )
    listing = await _owner_admin(harness, "strife/plugins", contains="Plugins:")
    assert "tictactoe" in listing
    assert "builtin" in listing
    assert "loaded" in listing
    assert "test" in listing
    assert "hidden" in listing
    assert "opboom" in listing
    assert "NOT loaded" in listing
    assert "opdep" in listing
    assert "pytest" in listing
    choices = await _play_choices(harness)
    assert "tictactoe" in choices
    assert "test" not in choices
    assert "opdep" in choices
    assert "opstrd" in choices
    assert "opmark" in choices
    assert "opboom" not in choices


async def test_install_local_git_adds_overlay_and_is_playable(boot, tmp_path) -> None:
    repo = _git_plugin_repo(tmp_path / "src", key="oppass", name="Op Pass")
    sha = _git(repo, "rev-parse", "HEAD")
    harness = await boot()
    assert "oppass" not in await _play_choices(harness)

    installed = await _owner_admin(
        harness,
        f"strife/install {repo} {sha}",
        contains="Installed **oppass**",
    )
    assert "v1.0.0" in installed
    assert "sync" in installed.lower()
    state = _plugins_yaml(harness)
    assert "oppass" in (state.get("installed") or {})
    games = _games_yaml(harness)
    assert games["games"]["oppass"]["enabled"] is True
    assert (harness.plugins_dir / "oppass" / "plugin.toml").is_file()
    assert "oppass" in await _play_choices(harness)

    thread = await start_match(
        harness, "oppass", creator=harness.alice, joiners=[harness.bob]
    )
    board = find_message(harness.thread_messages(thread.id), button_label="Pass")
    await harness.alice.click(board, source="pass")

    async def _done() -> bool:
        row = await harness.match_row(thread_id=thread.id)
        return row is not None and row["status"] == "completed"

    await harness.wait_for(_done, message="oppass never completed after Pass")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    assert row["game_key"] == "oppass"


async def test_install_file_url_and_disabled_overlay_kept(boot, tmp_path) -> None:
    repo = _git_plugin_repo(tmp_path / "src", key="ophide", name="Hidden Install")

    def _preseed_disabled(_db: str, config_dir: Path, _plugins: Path) -> None:
        path = config_dir / "games.yaml"
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        data.setdefault("games", {})["ophide"] = {
            "enabled": False,
            "turn_timeout_seconds": 9,
        }
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    harness = await boot(before_boot=_preseed_disabled)
    reply = await _owner_admin(
        harness,
        f"strife/install file://{repo}",
        contains="Installed **ophide**",
    )
    assert "Disabled" in reply or "enabled" in reply.lower()
    games = _games_yaml(harness)
    assert games["games"]["ophide"]["enabled"] is False
    assert games["games"]["ophide"]["turn_timeout_seconds"] == 9
    assert "ophide" not in await _play_choices(harness)
    listing = await _owner_admin(harness, "strife/plugins", contains="ophide")
    assert "hidden" in listing or "ophide" in listing


async def test_install_rollback_when_plugin_fails_to_load(boot, tmp_path) -> None:
    repo = _git_plugin_repo(
        tmp_path / "src", key="opbad", name="Bad Load", broken="no_game"
    )
    harness = await boot()
    reply = await _owner_admin(
        harness, f"strife/install {repo}", contains="rolled back"
    )
    assert "opbad" in reply
    assert not (harness.plugins_dir / "opbad").exists()
    state = _plugins_yaml(harness)
    assert "opbad" not in (state.get("installed") or {})
    games = _games_yaml(harness)
    assert "opbad" not in (games.get("games") or {})
    assert "opbad" not in await _play_choices(harness)


async def test_install_missing_dep_keeps_files_and_advises_restart(
    boot, tmp_path
) -> None:
    repo = _git_plugin_repo(
        tmp_path / "src",
        key="opneed",
        name="Needs Extra",
        deps=["not-a-real-strife-extra"],
    )
    harness = await boot()
    reply = await _owner_admin(harness, f"strife/install {repo}", contains="Restart")
    assert "opneed" in reply
    assert "not-a-real-strife-extra" in reply
    assert (harness.plugins_dir / "opneed" / "plugin.toml").is_file()
    assert "opneed" not in await _play_choices(harness)
    listing = await _owner_admin(harness, "strife/plugins", contains="opneed")
    assert "NOT loaded" in listing or "opneed" in listing


async def test_restore_uninstalled_builtin(harness: BotHarness) -> None:
    gone = await _owner_admin(
        harness,
        "strife/uninstall tictactoe confirm",
        contains="Uninstalled **tictactoe**",
    )
    assert "builtin" in gone.lower() or "tictactoe" in gone
    state = _plugins_yaml(harness)
    assert "tictactoe" in (state.get("removed") or [])
    assert "tictactoe" not in await _play_choices(harness)

    with_ref = await _owner_admin(
        harness, "strife/install tictactoe main", contains="git ref"
    )
    assert "Builtin" in with_ref or "ref" in with_ref.lower()

    already = await _owner_admin(
        harness, "strife/install connect_four", contains="already"
    )
    assert "connect_four" in already or "already" in already.lower()

    restored = await _owner_admin(
        harness, "strife/install tictactoe", contains="Installed **tictactoe**"
    )
    assert "tictactoe" in restored
    assert "tictactoe" not in (_plugins_yaml(harness).get("removed") or [])
    assert "tictactoe" in await _play_choices(harness)
    listing = await _owner_admin(harness, "strife/plugins", contains="tictactoe")
    assert "uninstalled" not in listing.split("tictactoe", 1)[1][:80]


async def test_update_refused_while_live_and_rolls_back_bad_code(
    boot, tmp_path
) -> None:
    repo = _git_plugin_repo(tmp_path / "src", key="opup", name="Updatable")
    harness = await boot()
    await _owner_admin(harness, f"strife/install {repo}", contains="Installed **opup**")
    thread = await start_match(
        harness, "opup", creator=harness.alice, joiners=[harness.bob]
    )
    live_refused = await _owner_admin(
        harness, "strife/update opup", contains="Cannot update"
    )
    assert "opup" in live_refused
    assert "live" in live_refused.lower() or "match" in live_refused.lower()
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"

    board = find_message(harness.thread_messages(thread.id), button_label="Pass")
    await harness.alice.click(board, source="pass")

    async def _done() -> bool:
        live = await harness.match_row(thread_id=thread.id)
        return live is not None and live["status"] != "live"

    await harness.wait_for(_done, message="opup never finished so update could run")

    _bump_version(repo, "1.0.1")
    reused = await _owner_admin(
        harness, "strife/update opup", contains="Updated **opup**"
    )
    assert "1.0.1" in reused
    assert "default branch" in reused or "Reused" in reused or "Ref:" in reused

    _commit_break_init(repo)
    rolled = await _owner_admin(harness, "strife/update opup main", contains="restored")
    assert "opup" in rolled
    assert "1.0.1" in rolled
    assert (
        (harness.plugins_dir / "opup" / "__init__.py")
        .read_text(encoding="utf-8")
        .startswith("from .game")
    )
    assert "opup" in await _play_choices(harness)

    reused = await _owner_admin(
        harness, "strife/update tictactoe", contains="not a git"
    )
    assert "tictactoe" in reused
    bad_key = await _owner_admin(harness, "strife/update NOTVALID", contains="Invalid")
    assert "NOTVALID" in bad_key or "Invalid" in bad_key


async def test_update_missing_dep_restores_and_mentions_sync_deps(
    boot, tmp_path
) -> None:
    repo = _git_plugin_repo(tmp_path / "src", key="opud", name="Update Deps")
    harness = await boot()
    await _owner_admin(harness, f"strife/install {repo}", contains="Installed **opud**")
    toml = (repo / "plugin.toml").read_text(encoding="utf-8")
    toml = toml.replace(
        "dependencies = []", 'dependencies = ["not-a-real-strife-extra"]'
    )
    (repo / "plugin.toml").write_text(toml, encoding="utf-8")
    _bump_version(repo, "1.0.2")
    reply = await _owner_admin(
        harness, "strife/update opud", contains="not-a-real-strife-extra"
    )
    assert "sync-deps" in reply or "STRIFE_SYNC_PLUGIN_DEPS" in reply
    assert "opud" in await _play_choices(harness)
    installed_toml = (harness.plugins_dir / "opud" / "plugin.toml").read_text(
        encoding="utf-8"
    )
    assert "not-a-real-strife-extra" not in installed_toml


async def test_update_plugin_without_recorded_source(boot) -> None:
    harness = await boot(
        plugins={
            "oporph": lambda dest: _stamp_template(
                dest, key="oporph", name="Orphan Install"
            )
        }
    )
    assert "oporph" in await _play_choices(harness)
    reply = await _owner_admin(
        harness, "strife/update oporph", contains="no recorded git"
    )
    assert "oporph" in reply
    assert "oporph" in await _play_choices(harness)


async def test_uninstall_unknown_leftover_and_no_confirm(
    harness: BotHarness,
) -> None:
    warn = await _owner_admin(harness, "strife/uninstall chess", contains="deletes")
    assert "chess" in warn
    assert "confirm" in warn
    assert "chess" in await _play_choices(harness)

    unknown = await _owner_admin(
        harness, "strife/uninstall nosuchgame confirm", contains="Unknown"
    )
    assert "nosuchgame" in unknown
    # Invalid KEY_RE never reaches manager.uninstall: unknown keys take this
    # branch first (present-check in admin.py before uninstall).
    bang = await _owner_admin(
        harness, "strife/uninstall !!! confirm", contains="Unknown"
    )
    assert "!!!" in bang

    await _owner_admin(
        harness,
        "strife/uninstall spyfall confirm",
        contains="Uninstalled **spyfall**",
    )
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
    # Leftover rows cannot be created through Discord after a successful wipe;
    # the operator command still offers a second confirm to drop orphans.
    match_id = await harness.db.fetchval(
        """
        INSERT INTO matches (code, game_key, guild_id, seed, settings, status)
        VALUES ('OPLEFT', 'spyfall', $1, 1, '{}'::jsonb, 'completed')
        RETURNING id
        """,
        harness.guild_id,
    )
    await harness.db.execute(
        """
        INSERT INTO user_game_stats (user_id, game_key, wins, losses, draws, played)
        VALUES ($1, 'spyfall', 1, 0, 0, 1)
        """,
        harness.alice.id,
    )
    wiped = await _owner_admin(
        harness,
        "strife/uninstall spyfall confirm",
        contains="Wiped leftover",
    )
    assert "spyfall" in wiped
    assert (
        await harness.db.fetchval(
            "SELECT count(*) FROM matches WHERE game_key = 'spyfall'"
        )
        == 0
    )
    assert match_id is not None


async def test_install_rejects_builtin_key_existing_dir_and_host_dep(
    boot, tmp_path, monkeypatch
) -> None:
    repo = _git_plugin_repo(tmp_path / "src", key="tictactoe", name="Fake TTT")
    missing_toml = tmp_path / "emptygit"
    missing_toml.mkdir()
    _git(missing_toml, "init", "-b", "main")
    (missing_toml / "README").write_text("no plugin.toml\n", encoding="utf-8")
    _git(missing_toml, "add", "-A")
    _git(missing_toml, "commit", "-m", "empty")

    def _existing_dir(_db: str, _cfg: Path, plugins_dir: Path) -> None:
        (plugins_dir / "opdest").mkdir()

    host_repo = _git_plugin_repo(
        tmp_path / "hostsrc",
        key="ophostg",
        name="Host Dep Git",
        deps=["packaging"],
    )
    url_repo = _git_plugin_repo(
        tmp_path / "urlsrc",
        key="opurlg",
        name="Url Dep",
        deps=["demo @ https://example.invalid/demo.whl"],
    )

    harness = await boot(before_boot=_existing_dir)
    collide = await _owner_admin(harness, f"strife/install {repo}", contains="builtin")
    assert "tictactoe" in collide

    no_toml = await _owner_admin(
        harness, f"strife/install {missing_toml}", contains="plugin.toml"
    )
    assert "plugin.toml" in no_toml

    dest_exists = tmp_path / "src" / "opdest"
    _stamp_template(dest_exists, key="opdest", name="Dest Exists")
    _git(dest_exists, "init", "-b", "main")
    _git(dest_exists, "add", "-A")
    _git(dest_exists, "commit", "-m", "dest")
    exists = await _owner_admin(
        harness, f"strife/install {dest_exists}", contains="already exists"
    )
    assert "opdest" in exists or "exists" in exists.lower()

    host = await _owner_admin(
        harness, f"strife/install {host_repo}", contains="host-protected"
    )
    assert "packaging" in host.lower() or "host-protected" in host
    url_dep = await _owner_admin(harness, f"strife/install {url_repo}", contains="URL")
    assert "URL" in url_dep or "VCS" in url_dep

    missing_git = await _owner_admin(
        harness, "strife/install /no/such/strife-plugin-repo", contains="git"
    )
    assert "failed" in missing_git.lower() or "clone" in missing_git.lower()

    def _git_timeout(cmd: list[str], **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd, 120)

    monkeypatch.setattr("strife.plugins.manager.subprocess.run", _git_timeout)
    timed = await _owner_admin(
        harness, f"strife/install {host_repo}", contains="timed out"
    )
    assert "git" in timed.lower()

    def _no_git(cmd: list[str], **kwargs: Any) -> Any:
        raise FileNotFoundError("git")

    monkeypatch.setattr("strife.plugins.manager.subprocess.run", _no_git)
    nogit = await _owner_admin(
        harness, f"strife/install {host_repo}", contains="git is not installed"
    )
    assert "PATH" in nogit or "git" in nogit.lower()


async def test_games_yaml_errors_do_not_block_install(boot, tmp_path) -> None:
    repo = _git_plugin_repo(tmp_path / "src", key="opyaml", name="Yaml Overlay")
    harness = await boot()
    yaml_path = harness.config_dir / "games.yaml"
    yaml_path.write_text("this is: [not: valid: yaml\n", encoding="utf-8")
    broken = await _owner_admin(
        harness, f"strife/install {repo}", contains="Installed **opyaml**"
    )
    assert "opyaml" in broken
    assert (harness.plugins_dir / "opyaml").is_dir()

    repo2 = _git_plugin_repo(tmp_path / "src2", key="opnone", name="No Games Key")
    yaml_path.write_text("defaults: {}\n", encoding="utf-8")
    none_games = await _owner_admin(
        harness, f"strife/install {repo2}", contains="Installed **opnone**"
    )
    assert "opnone" in none_games
    data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    assert isinstance(data.get("games"), dict)
    assert "opnone" in data["games"]

    yaml_path.unlink()
    repo3 = _git_plugin_repo(tmp_path / "src3", key="opabs", name="Absent Yaml")
    absent = await _owner_admin(
        harness, f"strife/install {repo3}", contains="Installed **opabs**"
    )
    assert "opabs" in absent

    # Restore a mapping so a later install can hit 'games' as a non-mapping.
    yaml_path.write_text("defaults: {}\ngames: []\n", encoding="utf-8")
    repo4 = _git_plugin_repo(tmp_path / "src4", key="oplist", name="List Games")
    listed = await _owner_admin(
        harness, f"strife/install {repo4}", contains="Installed **oplist**"
    )
    assert "oplist" in listed
    again = await _owner_admin(harness, f"strife/install {repo4}", contains="already")
    assert "oplist" in again or "already" in again.lower()

    yaml_path.write_text("[]\n", encoding="utf-8")
    repo5 = _git_plugin_repo(tmp_path / "src5", key="oplist2", name="Root List")
    listed2 = await _owner_admin(
        harness, f"strife/install {repo5}", contains="Installed **oplist2**"
    )
    assert "oplist2" in listed2


async def test_boot_malformed_plugins_are_skipped_and_builtins_remain(
    boot,
) -> None:
    harness = await boot(
        plugins={
            "oppass": lambda dest: _stamp_template(
                dest, key="oppass", name="Good Neighbor"
            ),
            "opboom": _write_broken_import,
            "opnoinit": _write_no_init,
            "opwrong": _write_wrong_key,
            "opplay": _write_no_play,
            "opbots": _write_no_bot_move,
            "oprm": _write_no_remove,
            "opplat": _write_platform,
            "play": _write_reserved,
            "optypes": _write_bad_toml_types,
            "ophost": _write_host_dep,
            "opurl": _write_url_dep,
            "opmiss": _write_missing_dep,
            "opnogame": _write_no_game_attr,
            "opmeta": _write_no_metadata,
            "opver": _write_empty_version,
            "opver2": _write_bad_version,
            "opdash": _write_dash_req,
            "opdup1": lambda dest: _stamp_template(dest, key="opdup", name="Dup One"),
            "opdup2": lambda dest: _stamp_template(dest, key="opdup", name="Dup Two"),
            "tictactoe": lambda dest: _stamp_template(
                dest, key="tictactoe", name="Colliding Install"
            ),
        },
        defaults={"turn_timeout_consequence": "not-a-real-consequence"},
        games={"chess": {"turn_timeout_consequence": 1}},
    )
    choices = await _play_choices(harness)
    assert "oppass" in choices
    assert "tictactoe" in choices
    assert "opdup" in choices
    for bad in (
        "opboom",
        "opnoinit",
        "opwrong",
        "opplay",
        "opbots",
        "oprm",
        "opplat",
        "play",
        "optypes",
        "ophost",
        "opurl",
        "opmiss",
        "opnogame",
        "opmeta",
        "opver",
        "opver2",
        "opdash",
    ):
        assert bad not in choices
    listing = await _owner_admin(harness, "strife/plugins", contains="oppass")
    assert "loaded" in listing
    assert "NOT loaded" in listing
    assert harness.bot.config.games.defaults.turn_timeout_consequence.value == (
        "abandon"
    )
    chess = harness.bot.config.games.for_game("chess")
    assert chess.turn_timeout_consequence.value == "abandon"


async def test_state_string_source_roundtrip(boot) -> None:
    def _string_source(_db: str, config_dir: Path, _plugins: Path) -> None:
        (config_dir / "plugins.yaml").write_text(
            "removed: []\n"
            "installed:\n"
            "  opstr:\n"
            "    source: /local/opstr.git\n"
            "    ref: main\n"
            "  opbare: /local/opbare.git\n",
            encoding="utf-8",
        )

    harness = await boot(
        plugins={
            "opstr": lambda dest: _stamp_template(
                dest, key="opstr", name="String State"
            )
        },
        before_boot=_string_source,
    )
    listing = await _owner_admin(harness, "strife/plugins", contains="opstr")
    assert "/local/opstr.git" in listing
    assert "main" in listing
    assert "opstr" in await _play_choices(harness)


# ---------------------------------------------------------------------------
# CLI: python -m strife.plugins (in-process so coverage applies)
# ---------------------------------------------------------------------------


def _cli_plugin(root: Path, key: str, deps: list[str]) -> None:
    dest = root / key
    dest.mkdir(parents=True)
    rendered = ", ".join(f'"{d}"' for d in deps)
    (dest / "plugin.toml").write_text(
        f'key = "{key}"\nversion = "1.0.0"\n'
        f'platform_version = "3.0.0"\ndependencies = [{rendered}]\n',
        encoding="utf-8",
    )


def _fake_pip(behavior: str) -> tuple[Any, dict[str, Any]]:
    recorded: dict[str, Any] = {}

    def run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded["cmd"] = list(cmd)
        recorded["kwargs"] = kwargs
        if "-c" in cmd:
            path = Path(cmd[cmd.index("-c") + 1])
            recorded["constraints"] = path.read_text(encoding="utf-8")
        if behavior == "timeout":
            raise subprocess.TimeoutExpired(
                cmd, 1, output=b"", stderr=b"still downloading"
            )
        if behavior == "conflict":
            return subprocess.CompletedProcess(
                cmd,
                1,
                stdout="",
                stderr="ResolutionImpossible: conflicting dependencies",
            )
        if behavior == "fail":
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="Could not find a version"
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    return run, recorded


def test_cli_sync_deps_pins_constraints_and_pip_errors(tmp_path, monkeypatch) -> None:
    # Fake subprocess.run at the strife.plugins.deps boundary — never talk to
    # a real index. Host pins are written to a temp constraints file that we
    # read inside the fake before pip_install unlinks it.
    plugins = tmp_path / "plugins"
    _cli_plugin(plugins, "oppip", ["not-a-real-strife-extra"])
    config = tmp_path / "config"
    config.mkdir()
    from strife.plugins.__main__ import main

    run_ok, rec_ok = _fake_pip("ok")
    monkeypatch.setattr("strife.plugins.deps.subprocess.run", run_ok)
    rc = main(
        [
            "sync-deps",
            "--config-dir",
            str(config),
            "--plugins-dir",
            str(plugins),
        ]
    )
    assert rc == 0
    cmd = rec_ok["cmd"]
    assert "-m" in cmd and "pip" in cmd and "install" in cmd
    assert "not-a-real-strife-extra" in cmd
    constraints = rec_ok["constraints"]
    assert "packaging==" in constraints or "pyyaml==" in constraints
    assert "discord-py==" in constraints or "asyncpg==" in constraints
    assert "strife==" not in constraints

    run_conflict, _ = _fake_pip("conflict")
    monkeypatch.setattr("strife.plugins.deps.subprocess.run", run_conflict)
    rc = main(
        [
            "sync-deps",
            "--config-dir",
            str(config),
            "--plugins-dir",
            str(plugins),
        ]
    )
    assert rc == 1

    run_fail, _ = _fake_pip("fail")
    monkeypatch.setattr("strife.plugins.deps.subprocess.run", run_fail)
    rc = main(
        [
            "sync-deps",
            "--config-dir",
            str(config),
            "--plugins-dir",
            str(plugins),
        ]
    )
    assert rc == 1

    run_to, _ = _fake_pip("timeout")
    monkeypatch.setattr("strife.plugins.deps.subprocess.run", run_to)
    rc = main(
        [
            "sync-deps",
            "--config-dir",
            str(config),
            "--plugins-dir",
            str(plugins),
        ]
    )
    assert rc == 1

    run_ok2, rec_builtin = _fake_pip("ok")
    monkeypatch.setattr("strife.plugins.deps.subprocess.run", run_ok2)
    rc = main(["sync-deps", "--builtins-only"])
    assert rc == 0
    if rec_builtin.get("cmd"):
        joined = " ".join(rec_builtin["cmd"])
        assert "chess>=" in joined or "resvg-py" in joined


def test_cli_main_guard_and_missing_subcommand(monkeypatch) -> None:
    monkeypatch.setattr("strife.plugins.deps.pip_install", lambda reqs: None)
    monkeypatch.setattr(
        sys,
        "argv",
        ["strife.plugins", "sync-deps", "--builtins-only"],
    )
    with pytest.raises(SystemExit) as exited:
        runpy.run_module("strife.plugins", run_name="__main__")
    assert exited.value.code == 0

    from strife.plugins.__main__ import main

    with pytest.raises(SystemExit):
        main([])
