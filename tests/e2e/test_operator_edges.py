"""Operator / plugin / config edge branches through Discord-facing actions."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.harness.bot import BotHarness
from tests.harness.driver import start_match
from tests.harness.fake_discord import FakeDiscord, StoredEmoji
from tests.harness.render import buttons, find_message, refresh_message, text

pytestmark = pytest.mark.e2e


@pytest.fixture(autouse=True)
async def _close_leaked_aiohttp_sessions():
    """setup_hook crashes (xfail config tests) leak the session created in _boot_bot."""
    yield
    import gc

    import aiohttp

    for obj in gc.get_objects():
        if isinstance(obj, aiohttp.ClientSession) and not obj.closed:
            await obj.close()


_REPO = Path(__file__).resolve().parents[2]
_TEMPLATE = _REPO / "templates" / "game-plugin"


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


def _write_manifest(dest: Path, body: str) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "plugin.toml").write_text(body, encoding="utf-8")
    (dest / "__init__.py").write_text("GAME = None\n", encoding="utf-8")


def _git_plugin_repo(
    root: Path,
    *,
    key: str,
    name: str,
    deps: list[str] | None = None,
    changelog: str | None = None,
) -> Path:
    dest = root / key
    _stamp_template(dest, key=key, name=name, deps=deps)
    if changelog is not None:
        (dest / "changelog.toml").write_text(changelog, encoding="utf-8")
    _git(dest, "init", "-b", "main")
    _git(dest, "add", "-A")
    _git(dest, "commit", "-m", "initial plugin")
    return dest.resolve()


def _bump_and_commit(repo: Path, message: str) -> None:
    game = repo / "game.py"
    game.write_text(
        game.read_text(encoding="utf-8") + f"\n# {message}\n", encoding="utf-8"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)


def _plugins_yaml(harness: BotHarness) -> dict[str, Any]:
    path = harness.config_dir / "plugins.yaml"
    if not path.exists() or path.is_dir():
        return {"removed": [], "installed": {}}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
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


def _write_emoji_probe(dest: Path) -> None:
    """Plugin whose render exercises EmojiResolver miss / empty / bind-same-key paths."""
    _stamp_template(dest, key="opemj", name="Emoji Probe")
    game = dest / "game.py"
    src = game.read_text(encoding="utf-8")
    needle = "        view = LayoutView()\n"
    insert = (
        needle
        + "        _ = ctx.emoji.config\n"
        + "        _ = ctx.emoji.game_key\n"
        + "        ctx.emoji.bind_game(self.metadata.key)\n"
        + '        ctx.emoji.get("")\n'
        + '        ctx.emoji.get("missing_base", base=True)\n'
        + '        ctx.emoji.get("missing_plugin")\n'
        + '        ctx.emoji.game(self.metadata.key, "missing_game")\n'
    )
    if needle not in src:
        raise AssertionError("template game.py no longer constructs LayoutView()")
    game.write_text(src.replace(needle, insert, 1), encoding="utf-8")


def _write_weird_manifests(plugins: dict[str, Any]) -> None:
    plugins["opnodir"] = lambda dest: dest.mkdir(parents=True)
    plugins["opnonekey"] = lambda dest: _write_manifest(
        dest,
        'version = "1.0.0"\nplatform_version = "3.0.0"\n',
    )
    plugins["opintkey"] = lambda dest: _write_manifest(
        dest,
        'key = 1\nversion = "1.0.0"\nplatform_version = "3.0.0"\n',
    )
    plugins["opintver"] = lambda dest: _write_manifest(
        dest,
        'key = "opintver"\nversion = 1\nplatform_version = "3.0.0"\n',
    )
    plugins["opintplat"] = lambda dest: _write_manifest(
        dest,
        'key = "opintplat"\nversion = "1.0.0"\nplatform_version = 3\n',
    )
    plugins["opemptyplat"] = lambda dest: _write_manifest(
        dest,
        'key = "opemptyplat"\nversion = "1.0.0"\nplatform_version = ""\n',
    )
    plugins["opbadplat"] = lambda dest: _write_manifest(
        dest,
        'key = "opbadplat"\nversion = "1.0.0"\nplatform_version = "nope"\n',
    )
    plugins["opdepitem"] = lambda dest: _write_manifest(
        dest,
        'key = "opdepitem"\nversion = "1.0.0"\n'
        'platform_version = "3.0.0"\ndependencies = [1]\n',
    )
    plugins["opbadreq"] = lambda dest: _write_manifest(
        dest,
        'key = "opbadreq"\nversion = "1.0.0"\n'
        'platform_version = "3.0.0"\ndependencies = ["???@@@"]\n',
    )
    plugins["optable"] = lambda dest: _write_manifest(dest, "[]\n")
    plugins["opnodeps"] = lambda dest: _write_manifest(
        dest,
        'key = "opnodeps"\nversion = "1.0.0"\nplatform_version = "3.0.0"\n',
    )
    plugins["opunreadable"] = _write_unreadable_toml


def _write_unreadable_toml(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    path = dest / "plugin.toml"
    path.write_text(
        'key = "opunreadable"\nversion = "1.0.0"\nplatform_version = "3.0.0"\n',
        encoding="utf-8",
    )
    (dest / "__init__.py").write_text("GAME = None\n", encoding="utf-8")
    os.chmod(path, 0)


def _write_changelog_plugin(dest: Path) -> None:
    _stamp_template(dest, key="opchg", name="Changelog Edges")
    (dest / "changelog.toml").write_text(
        """\
release = [
  "not-a-table",
  { version = "nope", date = "2026-01-01", summary = "bad version" },
  { version = "1.0.0", date = "13/01/2026", summary = "bad date" },
  { version = "1.0.1", date = "short", summary = "too short" },
  { version = "1.0.2" },
  { version = "1.2.0", date = "2026-01-02", summary = "ok", added = "one note", changed = 1, fixed = ["", "  ", "a fix"], removed = ["gone"] },
]
""",
        encoding="utf-8",
    )


def _write_bad_changelog_toml(dest: Path) -> None:
    _stamp_template(dest, key="opchgb", name="Bad Changelog Toml")
    (dest / "changelog.toml").write_text("[[[not valid\n", encoding="utf-8")


def _write_release_must_be_array(dest: Path) -> None:
    _stamp_template(dest, key="opchgs", name="Scalar Release")
    (dest / "changelog.toml").write_text(
        'release = "nope"\n',
        encoding="utf-8",
    )


def _write_single_release_table(dest: Path) -> None:
    _stamp_template(dest, key="opchgt", name="Table Release")
    (dest / "changelog.toml").write_text(
        """\
[release]
version = "1.0.0"
date = "2026-01-01"
summary = "single table form"
""",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# Config copies at boot
# ---------------------------------------------------------------------------


async def test_empty_emoji_yaml_uses_unicode_fallbacks(boot) -> None:
    def _empty(_db: str, config_dir: Path, _plugins: Path) -> None:
        (config_dir / "emoji.yaml").write_text("", encoding="utf-8")

    harness = await boot(before_boot=_empty)
    listing = await _owner_admin(harness, "strife/plugins", contains="Plugins:")
    assert "tictactoe" in listing
    assert "tictactoe" in await _play_choices(harness)
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    find_message(
        harness.discord.messages_in(harness.games_channel_id),
        source="join",
    )


async def test_text_toml_format_error_still_opens_lobby(boot) -> None:
    def _break_title(_db: str, config_dir: Path, _plugins: Path) -> None:
        path = config_dir / "text.toml"
        body = path.read_text(encoding="utf-8")
        target = 'title = "Queueing for {game_name}..."'
        if target not in body:
            raise AssertionError("lobby.title missing from copied text.toml")
        # Extra placeholder is not passed by the lobby renderer → KeyError,
        # TextConfig.get returns the raw template (strife/config/text.py:25-27).
        path.write_text(
            body.replace(
                target,
                'title = "Queueing for {game_name} {undefined}..."',
                1,
            ),
            encoding="utf-8",
        )

    harness = await boot(before_boot=_break_title)
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    lobby = find_message(
        harness.discord.messages_in(harness.games_channel_id),
        source="join",
    )
    blob = text(lobby)
    assert "{undefined}" in blob
    assert any(b.source == "join" and not b.disabled for b in buttons(lobby))
    await harness.settle()


async def test_games_yaml_non_string_consequence_falls_back(boot) -> None:
    def _patch(_db: str, config_dir: Path, _plugins: Path) -> None:
        path = config_dir / "games.yaml"
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        data.setdefault("defaults", {})["turn_timeout_consequence"] = 1
        games = data.setdefault("games", {})
        games.setdefault("tictactoe", {})["turn_timeout_consequence"] = True
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    harness = await boot(before_boot=_patch)
    assert harness.bot.config.games.defaults.turn_timeout_consequence.value == "abandon"
    ttt = harness.bot.config.games.for_game("tictactoe")
    assert ttt.turn_timeout_consequence.value == "abandon"
    assert "tictactoe" in await _play_choices(harness)


async def test_emoji_fetch_failure_at_boot_keeps_fallbacks(boot) -> None:
    fake = FakeDiscord()
    fake.fail_next("GET", "/applications/{application_id}/emojis", status=500)
    harness = await boot(discord=fake)
    assert "tictactoe" in await _play_choices(harness)
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    find_message(
        harness.discord.messages_in(harness.games_channel_id),
        source="join",
    )


# ---------------------------------------------------------------------------
# Manifest / scan / changelog at boot
# ---------------------------------------------------------------------------


async def test_plugins_dir_replaced_with_file_skips_installed(boot) -> None:
    def _as_file(_db: str, _config: Path, plugins_dir: Path) -> None:
        shutil.rmtree(plugins_dir)
        plugins_dir.write_text("not a directory\n", encoding="utf-8")

    harness = await boot(before_boot=_as_file)
    listing = await _owner_admin(harness, "strife/plugins", contains="Plugins:")
    assert "tictactoe" in listing
    assert "tictactoe" in await _play_choices(harness)
    assert "oppass" not in listing


async def test_malformed_manifests_and_dotfolder_are_skipped(boot) -> None:
    def _extra(_db: str, _config: Path, plugins_dir: Path) -> None:
        hidden = plugins_dir / ".hidden" / "ghost"
        _stamp_template(hidden, key="ghost", name="Ghost")
        # Backup-style folder that scan_plugin_toml must skip.
        backup = plugins_dir / ".oppass.previous"
        _stamp_template(backup, key="oppass", name="Backup Copy")

    plugins: dict[str, Any] = {
        "oppass": lambda dest: _stamp_template(
            dest, key="oppass", name="Good Neighbor"
        ),
        "opemj": _write_emoji_probe,
        "opchg": _write_changelog_plugin,
        "opchgb": _write_bad_changelog_toml,
        "opchgs": _write_release_must_be_array,
        "opchgt": _write_single_release_table,
    }
    _write_weird_manifests(plugins)
    harness = await boot(plugins=plugins, before_boot=_extra)
    choices = await _play_choices(harness)
    assert "oppass" in choices
    assert "opemj" in choices
    assert "opchg" in choices
    assert "opchgb" in choices
    assert "opchgs" in choices
    assert "opchgt" in choices
    assert "ghost" not in choices
    for bad in (
        "opnonekey",
        "opintkey",
        "opintver",
        "opintplat",
        "opemptyplat",
        "opbadplat",
        "opdepitem",
        "opbadreq",
        "optable",
        "opunreadable",
    ):
        assert bad not in choices

    listing = await _owner_admin(harness, "strife/plugins", contains="oppass")
    assert "ghost" not in listing
    assert "opnodeps" in listing or "NOT loaded" in listing

    opened = await harness.alice.slash("strife", subcommand="about")
    view = opened.view()
    await harness.alice.click(view, source="changes")
    view = refresh_message(harness, view)
    await harness.alice.click(view, source="games")
    view = refresh_message(harness, view)
    blob = text(view)
    for _ in range(12):
        if "Changelog Edges" in blob or "Table Release" in blob:
            break
        nxt = next(
            (b for b in buttons(view) if b.source == "next" and not b.disabled),
            None,
        )
        if nxt is None:
            break
        await harness.alice.click(view, source="next")
        view = refresh_message(harness, view)
        blob = text(view)
    assert "Changelog Edges" in blob or "Table Release" in blob, blob

    thread = await start_match(
        harness, "opemj", creator=harness.alice, joiners=[harness.bob]
    )
    assert harness.thread_messages(thread.id)


def _game_button_id(harness: BotHarness, view: dict, key: str) -> str | None:
    decode = getattr(getattr(harness.bot.router, "encoder", None), "decode", None)
    if not callable(decode):
        return None
    for button in buttons(view):
        if button.source != "game" or not button.custom_id:
            continue
        route = decode(button.custom_id)
        payload = getattr(route, "payload", None) or {}
        if payload.get("game") == key:
            return button.custom_id
    return None


async def test_stale_changes_button_after_uninstall(boot) -> None:
    def _only_opchg(_db: str, config_dir: Path, _plugins: Path) -> None:
        path = config_dir / "games.yaml"
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        games = data.setdefault("games", {})
        for key, entry in list(games.items()):
            if isinstance(entry, dict):
                entry["enabled"] = False
        games["opchg"] = {"enabled": True}
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    harness = await boot(
        plugins={"opchg": _write_changelog_plugin},
        before_boot=_only_opchg,
    )
    opened = await harness.alice.slash("strife", subcommand="about")
    view = opened.view()
    await harness.alice.click(view, source="changes")
    view = refresh_message(harness, view)
    await harness.alice.click(view, source="games")
    view = refresh_message(harness, view)
    stale_id = _game_button_id(harness, view, "opchg")
    if stale_id is None:
        game_btns = [b for b in buttons(view) if b.source == "game" and b.custom_id]
        assert game_btns, text(view)
        stale_id = game_btns[0].custom_id
    for _ in range(12):
        if _game_button_id(harness, view, "opchg") or "Changelog Edges" in text(view):
            stale_id = _game_button_id(harness, view, "opchg") or stale_id
            break
        nxt = next(
            (b for b in buttons(view) if b.source == "next" and not b.disabled),
            None,
        )
        if nxt is None:
            break
        await harness.alice.click(view, source="next")
        view = refresh_message(harness, view)
    assert stale_id, text(view)
    await _owner_admin(
        harness,
        "strife/uninstall opchg confirm",
        contains="Uninstalled **opchg**",
    )
    assert "opchg" not in await _play_choices(harness)
    clicked = await harness.alice.click_custom_id(view, stale_id)
    blob = clicked.text()
    assert harness.shows(blob, "changes.empty") or "opchg" in blob


# ---------------------------------------------------------------------------
# Git refs, disk undo, update failures
# ---------------------------------------------------------------------------


async def test_short_sha_install_and_unknown_full_sha(boot, tmp_path) -> None:
    repo = _git_plugin_repo(tmp_path / "src", key="opsha", name="Short Sha")
    full = _git(repo, "rev-parse", "HEAD")
    short = full[:8]
    harness = await boot()
    installed = await _owner_admin(
        harness,
        f"strife/install {repo} {short}",
        contains="Installed **opsha**",
    )
    assert "v1.0.0" in installed
    state = _plugins_yaml(harness)
    recorded = (state.get("installed") or {}).get("opsha") or {}
    assert recorded.get("ref") == full
    assert "opsha" in await _play_choices(harness)

    missing = await _owner_admin(
        harness,
        f"strife/install {repo} {'ab' * 20}",
        contains="not found",
    )
    assert "ab" in missing.lower() or "Commit" in missing or "not found" in missing


async def test_update_missing_toml_and_key_mismatch(boot, tmp_path) -> None:
    repo = _git_plugin_repo(tmp_path / "src", key="opmut", name="Mutates")
    harness = await boot()
    await _owner_admin(
        harness, f"strife/install {repo}", contains="Installed **opmut**"
    )

    (repo / "plugin.toml").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "drop toml")
    no_toml = await _owner_admin(
        harness, "strife/update opmut main", contains="plugin.toml"
    )
    assert "plugin.toml" in no_toml
    assert "opmut" in await _play_choices(harness)

    shutil.copy(
        harness.plugins_dir / "opmut" / "plugin.toml",
        repo / "plugin.toml",
    )
    toml_path = repo / "plugin.toml"
    toml_path.write_text(
        toml_path.read_text(encoding="utf-8").replace(
            'key = "opmut"', 'key = "otherkey"'
        ),
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "wrong key")
    mismatch = await _owner_admin(
        harness, "strife/update opmut main", contains="expected"
    )
    assert "otherkey" in mismatch
    assert "opmut" in await _play_choices(harness)


async def test_install_save_failure_removes_cloned_folder(boot, tmp_path) -> None:
    repo = _git_plugin_repo(tmp_path / "src", key="opsave", name="Save Fail")
    harness = await boot()
    yaml_path = harness.config_dir / "plugins.yaml"
    yaml_path.unlink()
    yaml_path.mkdir()
    reply = await _owner_admin(
        harness, f"strife/install {repo}", contains="failed", timeout=20.0
    )
    assert "opsave" not in await _play_choices(harness)
    assert not (harness.plugins_dir / "opsave").exists()
    assert "OSError" in reply or "IsADirectory" in reply or "failed" in reply.lower()


async def test_games_yaml_write_and_rollback_write_errors(
    boot, tmp_path, monkeypatch
) -> None:
    # Fake atomic_write_text at the games.yaml boundary: first write (ensure)
    # succeeds, second (rollback remove) fails — a disk-full during rollback.
    real = None
    from strife.plugins.state import atomic_write_text as _real

    real = _real
    n = {"c": 0}

    def _flaky(path: Path, text: str) -> None:
        n["c"] += 1
        # 1: ensure on the good install; 2: ensure on the broken install;
        # 3: remove_game_entry during rollback.
        if path.name == "games.yaml" and n["c"] >= 3:
            raise OSError("disk full")
        return real(path, text)

    monkeypatch.setattr("strife.plugins.games_yaml.atomic_write_text", _flaky)
    good = _git_plugin_repo(tmp_path / "src", key="opyw", name="Yaml Write")
    bad = _git_plugin_repo(
        tmp_path / "bad", key="opyb", name="Yaml Rollback", deps=None
    )
    (bad / "__init__.py").write_text("raise RuntimeError('load boom')\n")
    _git(bad, "add", "-A")
    _git(bad, "commit", "-m", "break")

    harness = await boot()
    ok = await _owner_admin(
        harness, f"strife/install {good}", contains="Installed **opyw**"
    )
    assert "opyw" in ok
    assert "opyw" in await _play_choices(harness)

    rolled = await _owner_admin(harness, f"strife/install {bad}", contains="opyb")
    assert "failed" in rolled.lower() or "incomplete" in rolled.lower()
    assert not (harness.plugins_dir / "opyb").exists() or "incomplete" in rolled.lower()


async def test_update_swap_backup_and_move_failure(boot, tmp_path, monkeypatch) -> None:
    repo = _git_plugin_repo(tmp_path / "src", key="opswap", name="Swap")
    harness = await boot()
    await _owner_admin(
        harness, f"strife/install {repo}", contains="Installed **opswap**"
    )
    _bump_and_commit(repo, "second")

    backup = harness.plugins_dir / ".opswap.previous"
    backup.mkdir()
    (backup / "stale").write_text("old\n", encoding="utf-8")

    real_move = shutil.move

    def _move(src: str, dst: str, *args: Any, **kwargs: Any) -> Any:
        dest = Path(dst)
        if dest.name == "opswap" and dest.parent == harness.plugins_dir:
            raise OSError("cross-device link")
        return real_move(src, dst, *args, **kwargs)

    monkeypatch.setattr("strife.plugins.manager.shutil.move", _move)
    failed = await _owner_admin(harness, "strife/update opswap main", contains="Failed")
    assert "opswap" in failed or "replace" in failed.lower() or "Failed" in failed
    assert "opswap" in await _play_choices(harness)
    assert (harness.plugins_dir / "opswap" / "plugin.toml").is_file()


async def test_install_rollback_cannot_delete_folder(
    boot, tmp_path, monkeypatch
) -> None:
    repo = _git_plugin_repo(tmp_path / "src", key="opstuck", name="Stuck")
    (repo / "__init__.py").write_text("raise RuntimeError('nope')\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "break load")

    real_rmtree = shutil.rmtree

    def _rmtree(path: Any, *args: Any, **kwargs: Any) -> None:
        target = Path(path)
        if target.name == "opstuck" and "plugins" in target.parts:
            return
        return real_rmtree(path, *args, **kwargs)

    # Filesystem busy: rmtree is a no-op so rollback reports an incomplete delete.
    monkeypatch.setattr("strife.plugins.manager.shutil.rmtree", _rmtree)
    harness = await boot()
    reply = await _owner_admin(
        harness, f"strife/install {repo}", contains="opstuck", timeout=20.0
    )
    assert (
        "incomplete" in reply.lower()
        or "could not delete" in reply.lower()
        or "rolled back" in reply.lower()
        or "failed to load" in reply.lower()
    )
    assert "opstuck" not in await _play_choices(harness)


async def test_never_loaded_plugin_update_and_restore_paths(boot, tmp_path) -> None:
    repo = _git_plugin_repo(
        tmp_path / "src",
        key="opneed2",
        name="Needs Extra Two",
        deps=["not-a-real-strife-extra"],
    )
    harness = await boot()
    kept = await _owner_admin(harness, f"strife/install {repo}", contains="Restart")
    assert "opneed2" in kept
    assert "opneed2" not in await _play_choices(harness)

    _bump_and_commit(repo, "still missing extra")
    updated = await _owner_admin(
        harness, "strife/update opneed2 main", contains="not-a-real-strife-extra"
    )
    assert "opneed2" in updated
    assert "opneed2" not in await _play_choices(harness)

    as_builtin = await _owner_admin(
        harness, "strife/install opneed2", contains="not a builtin"
    )
    assert "opneed2" in as_builtin


async def test_restore_blocked_when_installed_copy_collides(boot) -> None:
    harness = await boot(
        plugins={
            "tictactoe": lambda dest: _stamp_template(
                dest, key="tictactoe", name="Colliding Disk Copy"
            )
        }
    )
    await _owner_admin(
        harness,
        "strife/uninstall tictactoe confirm",
        contains="Uninstalled **tictactoe**",
    )
    blocked = await _owner_admin(
        harness, "strife/install tictactoe", contains="installed from git"
    )
    assert "tictactoe" in blocked
    assert "tictactoe" not in await _play_choices(harness)


async def test_install_uppercase_is_invalid_builtin_restore(
    harness: BotHarness,
) -> None:
    reply = await _owner_admin(
        harness, "strife/install NOTVALID", contains="neither a builtin"
    )
    assert "NOTVALID" in reply or "git URL" in reply
    dotted = await _owner_admin(
        harness, "strife/install not-a-repo.git", contains="git"
    )
    assert "failed" in dotted.lower() or "clone" in dotted.lower()


# ---------------------------------------------------------------------------
# Uninstall faults, treediff, sync, reactions
# ---------------------------------------------------------------------------


async def test_uninstall_delete_error_reload_also_fails(
    boot, tmp_path, monkeypatch
) -> None:
    repo = _git_plugin_repo(tmp_path / "src", key="opro", name="Read Only")
    harness = await boot()
    await _owner_admin(harness, f"strife/install {repo}", contains="Installed **opro**")
    folder = harness.plugins_dir / "opro"
    (folder / "__init__.py").write_text("raise RuntimeError('reload boom')\n")
    real_rmtree = shutil.rmtree

    def _rmtree(path: Any, *args: Any, **kwargs: Any) -> None:
        target = Path(path)
        if target.name == "opro" and target.parent == harness.plugins_dir:
            raise OSError("Read-only file system")
        return real_rmtree(path, *args, **kwargs)

    # Filesystem refuses the delete (busy/read-only plugin dir); reload of the
    # now-corrupt copy also fails so the operator sees the original OSError.
    monkeypatch.setattr("strife.plugins.manager.shutil.rmtree", _rmtree)
    reply = await _owner_admin(
        harness,
        "strife/uninstall opro confirm",
        contains="Could not delete",
        timeout=20.0,
    )
    assert "opro" in reply
    assert folder.exists()
    assert "opro" not in await _play_choices(harness)


async def test_leftover_wipe_fails_when_bot_backends_die(harness: BotHarness) -> None:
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
        """
        INSERT INTO matches (code, game_key, guild_id, seed, settings, status)
        VALUES ('OPE001', 'spyfall', $1, 1, '{}'::jsonb, 'completed')
        """,
        harness.guild_id,
    )
    killed = await harness.terminate_bot_backends()
    assert killed >= 1
    reply = await _owner_admin(
        harness,
        "strife/uninstall spyfall confirm",
        contains="Could not delete match history",
        timeout=20.0,
    )
    assert "spyfall" in reply
    leftover = await harness.db.fetchval(
        "SELECT count(*) FROM matches WHERE game_key = 'spyfall'"
    )
    assert leftover == 1


async def test_treediff_after_guild_sync(harness: BotHarness) -> None:
    synced = await _owner_admin(harness, "strife/sync local", contains="Synced")
    assert "guild" in synced.lower() or "this guild" in synced.lower()
    diff = await _owner_admin(harness, "strife/treediff", contains="Remote:")
    assert "Local" in diff
    remote_n = int(diff.split("Remote:", 1)[1].split("command", 1)[0].strip())
    assert remote_n >= 2, diff


async def test_sync_on_start_install_reports_synced_count(boot, tmp_path) -> None:
    repo = _git_plugin_repo(tmp_path / "src", key="opsync", name="Sync On Start")
    harness = await boot(sync_on_start=True)
    installed = await _owner_admin(
        harness, f"strife/install {repo}", contains="Installed **opsync**"
    )
    assert "Synced" in installed
    assert "command" in installed.lower()
    assert "opsync" in await _play_choices(harness)

    harness.discord.fail_next(
        "PUT", "/applications/{application_id}/commands", status=500
    )
    repo2 = _git_plugin_repo(tmp_path / "src2", key="opsync2", name="Sync Fail")
    failed_sync = await _owner_admin(
        harness, f"strife/install {repo2}", contains="Installed **opsync2**"
    )
    assert "strife/sync" in failed_sync or "Synced" in failed_sync


async def test_admin_reaction_faults_and_reply_fault(harness: BotHarness) -> None:
    harness.discord.fail_next(
        "PUT",
        "/channels/{channel_id}/messages/{message_id}/reactions/{emoji}/@me",
        status=500,
    )
    harness.discord.fail_next(
        "PUT",
        "/channels/{channel_id}/messages/{message_id}/reactions/{emoji}/@me",
        status=500,
    )
    harness.discord.fail_next(
        "DELETE",
        "/channels/{channel_id}/messages/{message_id}/reactions/{emoji}/@me",
        status=500,
    )
    listing = await _owner_admin(harness, "strife/plugins", contains="Plugins:")
    assert "tictactoe" in listing

    harness.discord.fail_next("POST", "/channels/{channel_id}/messages", status=500)
    before = {
        int(m["id"]) for m in harness.discord.messages_in(harness.games_channel_id)
    }
    await harness.owner.say(harness.games_channel_id, "strife/no-such-command")
    await harness.settle()
    blob = _new_bot_text(harness, before, harness.games_channel_id)
    assert "Unknown" not in blob or blob == ""


async def test_sync_plugin_deps_fakes_pip(boot, tmp_path, monkeypatch) -> None:
    # Fake subprocess.run at strife.plugins.deps — never talk to a real pip index.
    recorded: list[list[str]] = []

    def _run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    import strife.plugins.deps as deps_mod

    class _Subprocess:
        run = staticmethod(_run)

    # Replace the module object so the harness's "still real subprocess.run"
    # identity check passes (patching .run in-place also patches stdlib).
    monkeypatch.setattr(deps_mod, "subprocess", _Subprocess)
    harness = await boot(
        plugins={
            "oppip1": lambda dest: _stamp_template(
                dest, key="oppip1", name="Pip One", deps=["not-a-real-strife-extra"]
            ),
            "oppip2": lambda dest: _stamp_template(
                dest, key="oppip2", name="Pip Two", deps=["not-a-real-strife-extra"]
            ),
        },
        sync_plugin_deps=True,
    )
    assert recorded, "expected pip install of the missing extra"
    joined = " ".join(recorded[0])
    assert "pip" in joined and "install" in joined
    assert "not-a-real-strife-extra" in joined
    listing = await _owner_admin(harness, "strife/plugins", contains="oppip1")
    assert "NOT loaded" in listing
    assert "oppip1" not in await _play_choices(harness)
    assert "oppip2" not in await _play_choices(harness)


async def test_dotgit_and_relative_source_normalize(harness: BotHarness) -> None:
    relative = await _owner_admin(
        harness, "strife/install ./no-such-plugin-repo", contains="git"
    )
    assert "failed" in relative.lower() or "clone" in relative.lower()
    abs_path = await _owner_admin(
        harness, "strife/install /tmp/no-such-strife-plugin", contains="git"
    )
    assert "failed" in abs_path.lower() or "clone" in abs_path.lower()


async def test_scheme_less_github_url_and_bare_owner_repo(
    harness: BotHarness, monkeypatch
) -> None:
    # Fake git at the manager subprocess boundary so we never hit the network.
    recorded: list[list[str]] = []
    real = subprocess.run

    def _run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded.append(list(cmd))
        if "clone" in cmd:
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="fatal: repository not found"
            )
        return real(cmd, **kwargs)

    monkeypatch.setattr("strife.plugins.manager.subprocess.run", _run)
    httpsish = await _owner_admin(
        harness, "strife/install github.com/you/strife-e2e-nope", contains="git"
    )
    joined = " ".join(" ".join(c) for c in recorded)
    assert "https://github.com/you/strife-e2e-nope" in joined
    assert "failed" in httpsish.lower() or "clone" in httpsish.lower()

    recorded.clear()
    ssh = await _owner_admin(
        harness, "strife/install github.com:you/strife-e2e-nope.git", contains="git"
    )
    ssh_joined = " ".join(" ".join(c) for c in recorded)
    assert "github.com:you/strife-e2e-nope.git" in ssh_joined
    assert "failed" in ssh.lower() or "clone" in ssh.lower()

    bare = await _owner_admin(
        harness, "strife/install you/strife-e2e-nope", contains="no host"
    )
    assert "you/strife-e2e-nope" in bare


async def test_invalid_installed_version_counts_as_missing(boot, monkeypatch) -> None:
    # Packaging boundary: a present dist with a non-semver version is "missing".
    import importlib.metadata as md

    real = md.distribution

    class _Bad:
        version = "not-a-version!!!"
        name = "pytest"

    def _distribution(name: str) -> Any:
        if name.replace("_", "-").lower() == "pytest":
            return _Bad()
        return real(name)

    monkeypatch.setattr(
        "strife.plugins.deps.importlib.metadata.distribution", _distribution
    )
    harness = await boot(
        plugins={
            "opiv": lambda dest: _stamp_template(
                dest, key="opiv", name="Invalid Dist Ver", deps=["pytest>=8"]
            )
        }
    )
    listing = await _owner_admin(harness, "strife/plugins", contains="opiv")
    assert "NOT loaded" in listing
    assert "opiv" not in await _play_choices(harness)


def _write_game_is_base(dest: Path) -> None:
    _stamp_template(dest, key="opbase", name="Base Class Export")
    (dest / "__init__.py").write_text(
        "from strife.engine.game import Game\nGAME = Game\n",
        encoding="utf-8",
    )


async def test_game_export_that_is_the_base_class_is_skipped(boot) -> None:
    harness = await boot(plugins={"opbase": _write_game_is_base})
    listing = await _owner_admin(harness, "strife/plugins", contains="opbase")
    assert "NOT loaded" in listing
    assert "opbase" not in await _play_choices(harness)


async def test_stale_emoji_ids_dropped_and_unknown_app_emoji_imported(boot) -> None:
    fake = FakeDiscord()
    extra_id = fake.ids.next()
    fake.emojis[extra_id] = StoredEmoji(
        id=extra_id, name="only_on_discord", animated=True
    )

    def _stale(_db: str, config_dir: Path, _plugins: Path) -> None:
        path = config_dir / "emoji.yaml"
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        data["success"]["id"] = 999_999_999_999
        data["success"]["fallback"] = None
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    harness = await boot(discord=fake, before_boot=_stale)
    resolver = harness.bot.emoji
    success = resolver.get("success", base=True)
    assert success == "❓"
    imported = resolver.config.entries.get("only_on_discord")
    assert imported is not None
    assert imported.id == extra_id
    assert imported.animated is True
    rendered = resolver.get("only_on_discord")
    assert str(extra_id) in rendered
    assert "tictactoe" in await _play_choices(harness)


async def test_missing_text_key_renders_the_key_name(boot) -> None:
    def _drop_title(_db: str, config_dir: Path, _plugins: Path) -> None:
        path = config_dir / "text.toml"
        body = path.read_text(encoding="utf-8")
        target = 'title = "Queueing for {game_name}..."'
        if target not in body:
            raise AssertionError("lobby.title missing from copied text.toml")
        # Drop the key so TextConfig.get logs and returns the dotted key.
        path.write_text(body.replace(target + "\n", "", 1), encoding="utf-8")

    harness = await boot(before_boot=_drop_title)
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    lobby = find_message(
        harness.discord.messages_in(harness.games_channel_id),
        source="join",
    )
    blob = text(lobby)
    assert "lobby.title" in blob
    assert any(b.source == "join" and not b.disabled for b in buttons(lobby))


async def test_update_builtin_is_not_a_git_plugin(harness: BotHarness) -> None:
    reply = await _owner_admin(
        harness, "strife/update tictactoe", contains="not a git-installed"
    )
    assert "tictactoe" in reply
    assert "tictactoe" in await _play_choices(harness)


async def test_truthy_non_mapping_games_yaml_does_not_block_install(
    boot, tmp_path
) -> None:
    repo = _git_plugin_repo(tmp_path / "src", key="oplist3", name="List Root")
    harness = await boot()
    yaml_path = harness.config_dir / "games.yaml"
    yaml_path.write_text("[1]\n", encoding="utf-8")
    installed = await _owner_admin(
        harness, f"strife/install {repo}", contains="Installed **oplist3**"
    )
    assert "oplist3" in installed
    assert (harness.plugins_dir / "oplist3").is_dir()
    assert "oplist3" in await _play_choices(harness)


@pytest.mark.xfail(
    strict=True,
    reason="BUG: plugins.yaml installed: [1] raises PluginError out of setup_hook "
    "(strife/plugins/state.py:55 via strife/bot.py:131)",
)
async def test_plugins_yaml_installed_list_at_boot_still_serves_builtins(boot) -> None:
    def _corrupt(_db: str, config_dir: Path, _plugins: Path) -> None:
        (config_dir / "plugins.yaml").write_text(
            "removed: []\ninstalled: [1]\n", encoding="utf-8"
        )

    harness = await boot(before_boot=_corrupt)
    choices = await _play_choices(harness)
    assert "tictactoe" in choices


@pytest.mark.xfail(
    strict=True,
    reason="BUG: corrupt plugins.yaml raises PluginError out of setup_hook "
    "(strife/plugins/state.py:44 via strife/bot.py:131)",
)
async def test_corrupt_plugins_yaml_at_boot_still_serves_builtins(boot) -> None:
    def _corrupt(_db: str, config_dir: Path, _plugins: Path) -> None:
        (config_dir / "plugins.yaml").write_text(":[ not yaml\n", encoding="utf-8")

    harness = await boot(before_boot=_corrupt)
    choices = await _play_choices(harness)
    assert "tictactoe" in choices


@pytest.mark.xfail(
    strict=True,
    reason="BUG: corrupt games.yaml crashes load_app_config "
    "(strife/config/games.py:140 via strife/bot.py:104)",
)
async def test_corrupt_games_yaml_at_boot_still_serves_builtins(boot) -> None:
    def _corrupt(_db: str, config_dir: Path, _plugins: Path) -> None:
        (config_dir / "games.yaml").write_text(":[ not yaml\n", encoding="utf-8")

    harness = await boot(before_boot=_corrupt)
    choices = await _play_choices(harness)
    assert "tictactoe" in choices


@pytest.mark.xfail(
    strict=True,
    reason="BUG: corrupt text.toml crashes load_text_config "
    "(strife/config/text.py:32 via strife/bot.py:104)",
)
async def test_corrupt_text_toml_at_boot_still_serves_builtins(boot) -> None:
    def _corrupt(_db: str, config_dir: Path, _plugins: Path) -> None:
        (config_dir / "text.toml").write_text("[[[not toml\n", encoding="utf-8")

    harness = await boot(before_boot=_corrupt)
    choices = await _play_choices(harness)
    assert "tictactoe" in choices


@pytest.mark.xfail(
    strict=True,
    reason="BUG: non-mapping emoji.yaml entry crashes load_emoji_config "
    "(strife/config/emoji.py:29 via strife/bot.py:104)",
)
async def test_non_mapping_emoji_yaml_at_boot_still_serves_builtins(boot) -> None:
    def _corrupt(_db: str, config_dir: Path, _plugins: Path) -> None:
        (config_dir / "emoji.yaml").write_text(
            "logo: not-a-mapping\n", encoding="utf-8"
        )

    harness = await boot(before_boot=_corrupt)
    choices = await _play_choices(harness)
    assert "tictactoe" in choices
