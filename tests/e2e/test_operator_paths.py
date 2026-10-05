"""Operator / plugin / config paths not covered by the other operator test files."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from strife.config import ConfigError
from strife.settings import Settings, get_settings
from tests.harness.bot import BotHarness
from tests.harness.driver import start_match
from tests.harness.render import text

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

_REPO = Path(__file__).resolve().parents[2]
_TEMPLATE = _REPO / "templates" / "game-plugin"


@pytest.fixture(autouse=True)
async def _close_leaked_aiohttp_sessions():
    """setup_hook crashes (corrupt-config tests) leak the session created in _boot_bot."""
    yield
    import gc

    import aiohttp

    for obj in gc.get_objects():
        if isinstance(obj, aiohttp.ClientSession) and not obj.closed:
            await obj.close()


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


def _git_plugin_repo(
    root: Path,
    *,
    key: str,
    name: str,
    deps: list[str] | None = None,
) -> Path:
    dest = root / key
    _stamp_template(dest, key=key, name=name, deps=deps)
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


def _say_without_settle(harness: BotHarness, content: str) -> None:
    """MESSAGE_CREATE without waiting — for overlapping owner commands.

    Harness helper candidate: FakeUser.say(..., settle=False).
    """
    user = harness.discord.users[harness.owner.id]
    stored_channel = harness.discord.channels[harness.games_channel_id]
    payload = {
        "id": str(harness.discord.ids.next()),
        "type": 0,
        "channel_id": str(harness.games_channel_id),
        "guild_id": str(stored_channel.guild_id),
        "author": user.payload(),
        "content": content,
        "timestamp": "2020-01-01T00:00:00.000+00:00",
        "edited_timestamp": None,
        "tts": False,
        "mention_everyone": False,
        "mentions": [harness.discord.bot_user_payload()],
        "mention_roles": [],
        "attachments": [],
        "embeds": [],
        "pinned": False,
        "flags": 0,
        "components": [],
    }
    harness.bot._connection.parse_message_create(payload)


def _fail_nth(
    harness: BotHarness,
    method: str,
    path: str,
    n: int,
    *,
    status: int = 500,
) -> None:
    """Fail the n-th matching REST call. Harness helper candidate: fail_nth."""
    real = harness.discord._consume_fail_next
    seen = {"n": 0}

    def _wrapped(got_method: str, got_path: str) -> None:
        if got_method == method and got_path == path:
            seen["n"] += 1
            if seen["n"] == n:
                harness.discord.fail_next(method, path, status=status)
        return real(got_method, got_path)

    harness.discord._consume_fail_next = _wrapped  # type: ignore[method-assign]


def _restore_logging() -> None:
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(logging.WARNING)


# ---------------------------------------------------------------------------
# Settings / __main__ owner_ids forms
# ---------------------------------------------------------------------------


def test_owner_ids_env_forms_via_main(monkeypatch) -> None:
    import strife.__main__ as strife_main

    captured: list[tuple[int, ...]] = []

    async def _run() -> None:
        captured.append(get_settings().owner_ids)

    monkeypatch.setattr(strife_main, "_run", _run)
    monkeypatch.setenv("STRIFE_DISCORD_TOKEN", "test-token")
    monkeypatch.setenv(
        "STRIFE_DATABASE_URL", "postgresql://unused:unused@127.0.0.1:1/unused"
    )
    monkeypatch.setenv("STRIFE_LOG_LEVEL", "WARNING")
    monkeypatch.setenv("STRIFE_SYNC_ON_START", "false")
    monkeypatch.setenv("STRIFE_SYNC_PLUGIN_DEPS", "false")

    get_settings.cache_clear()
    monkeypatch.setenv("STRIFE_OWNER_IDS", "")
    try:
        strife_main.main()
        assert captured[-1] == ()

        get_settings.cache_clear()
        monkeypatch.setenv("STRIFE_OWNER_IDS", "[11, 22]")
        strife_main.main()
        assert captured[-1] == (11, 22)

        get_settings.cache_clear()
        monkeypatch.setenv("STRIFE_OWNER_IDS", '["33", "44"]')
        strife_main.main()
        assert captured[-1] == (33, 44)

        get_settings.cache_clear()
        monkeypatch.setenv("STRIFE_OWNER_IDS", "7, 8, 9")
        strife_main.main()
        assert captured[-1] == (7, 8, 9)

        get_settings.cache_clear()
        monkeypatch.setenv("STRIFE_OWNER_IDS", "[1, 2,]")
        with pytest.raises(ValidationError):
            strife_main.main()
    finally:
        get_settings.cache_clear()
        _restore_logging()

    direct = Settings(
        _env_file=None,
        discord_token="t",
        database_url="postgresql://unused:unused@127.0.0.1:1/unused",
        owner_ids=42,
    )
    assert direct.owner_ids == (42,)

    listed = Settings(
        _env_file=None,
        discord_token="t",
        database_url="postgresql://unused:unused@127.0.0.1:1/unused",
        owner_ids=[100, 101],
    )
    assert listed.owner_ids == (100, 101)


# ---------------------------------------------------------------------------
# Config files at boot
# ---------------------------------------------------------------------------


async def test_emoji_yaml_unreadable_at_boot(boot) -> None:
    def _unreadable(_db: str, config_dir: Path, _plugins: Path) -> None:
        os.chmod(config_dir / "emoji.yaml", 0)

    with pytest.raises(ConfigError) as err:
        await boot(before_boot=_unreadable)
    assert "emoji.yaml" in str(err.value)
    assert (
        "cannot read" in str(err.value).lower()
        or "permission" in str(err.value).lower()
    )


async def test_emoji_yaml_invalid_yaml_at_boot(boot) -> None:
    def _bad_yaml(_db: str, config_dir: Path, _plugins: Path) -> None:
        (config_dir / "emoji.yaml").write_text("{\n", encoding="utf-8")

    with pytest.raises(ConfigError) as err:
        await boot(before_boot=_bad_yaml)
    assert "emoji.yaml" in str(err.value)
    assert "invalid YAML" in str(err.value) or "YAML" in str(err.value)


async def test_emoji_yaml_list_root_at_boot(boot) -> None:
    def _list_root(_db: str, config_dir: Path, _plugins: Path) -> None:
        (config_dir / "emoji.yaml").write_text("[1]\n", encoding="utf-8")

    with pytest.raises(ConfigError) as err:
        await boot(before_boot=_list_root)
    assert "emoji.yaml" in str(err.value)
    assert "mapping" in str(err.value)


async def test_emoji_yaml_non_string_name_at_boot(boot) -> None:
    def _int_name(_db: str, config_dir: Path, _plugins: Path) -> None:
        (config_dir / "emoji.yaml").write_text(
            "1:\n  fallback: x\n  id: null\n  animated: false\n",
            encoding="utf-8",
        )

    with pytest.raises(ConfigError) as err:
        await boot(before_boot=_int_name)
    assert "emoji.yaml" in str(err.value)
    assert "string" in str(err.value).lower()


async def test_emoji_yaml_invalid_id_type_at_boot(boot) -> None:
    def _bad_id(_db: str, config_dir: Path, _plugins: Path) -> None:
        (config_dir / "emoji.yaml").write_text(
            "logo:\n  fallback: x\n  id: not-an-int\n  animated: false\n",
            encoding="utf-8",
        )

    with pytest.raises(ConfigError) as err:
        await boot(before_boot=_bad_id)
    assert "emoji.yaml" in str(err.value)
    assert "invalid field" in str(err.value).lower() or "logo" in str(err.value)


async def test_games_yaml_unreadable_at_boot(boot) -> None:
    def _unreadable(_db: str, config_dir: Path, _plugins: Path) -> None:
        os.chmod(config_dir / "games.yaml", 0)

    with pytest.raises(ConfigError) as err:
        await boot(before_boot=_unreadable)
    assert "games.yaml" in str(err.value)


async def test_games_yaml_empty_at_boot(boot) -> None:
    def _empty(_db: str, config_dir: Path, _plugins: Path) -> None:
        (config_dir / "games.yaml").write_text("", encoding="utf-8")

    with pytest.raises(ConfigError) as err:
        await boot(before_boot=_empty)
    assert "games.yaml" in str(err.value)


async def test_games_yaml_invalid_timeout_type_at_boot(boot) -> None:
    def _no_games(_db: str, config_dir: Path, _plugins: Path) -> None:
        (config_dir / "games.yaml").write_text(
            "defaults:\n  turn_timeout_seconds: nope\n",
            encoding="utf-8",
        )

    with pytest.raises(ConfigError) as err:
        await boot(before_boot=_no_games)
    assert "games.yaml" in str(err.value)


async def test_games_yaml_null_and_skip_consequence(boot) -> None:
    def _patch(_db: str, config_dir: Path, _plugins: Path) -> None:
        path = config_dir / "games.yaml"
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        data.setdefault("games", {}).setdefault("tictactoe", {})[
            "turn_timeout_consequence"
        ] = None
        data.setdefault("defaults", {})["turn_timeout_consequence"] = "skip"
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    harness = await boot(before_boot=_patch)
    assert harness.bot.config.games.defaults.turn_timeout_consequence.value == "skip"
    ttt = harness.bot.config.games.for_game("tictactoe")
    assert ttt.turn_timeout_consequence.value == "skip"
    assert "tictactoe" in await _play_choices(harness)


async def test_plugins_yaml_unreadable_at_boot(boot) -> None:
    def _unreadable(_db: str, config_dir: Path, _plugins: Path) -> None:
        path = config_dir / "plugins.yaml"
        path.write_text("removed: []\ninstalled: {}\n", encoding="utf-8")
        os.chmod(path, 0)

    with pytest.raises(ConfigError) as err:
        await boot(before_boot=_unreadable)
    assert "plugins.yaml" in str(err.value)


async def test_plugins_yaml_removed_not_list_at_boot(boot) -> None:
    def _removed_not_list(_db: str, config_dir: Path, _plugins: Path) -> None:
        (config_dir / "plugins.yaml").write_text(
            "removed: 1\ninstalled: {}\n", encoding="utf-8"
        )

    with pytest.raises(ConfigError) as err:
        await boot(before_boot=_removed_not_list)
    assert "removed" in str(err.value)


async def test_plugins_yaml_installed_scalar_at_boot(boot) -> None:
    def _installed_scalar(_db: str, config_dir: Path, _plugins: Path) -> None:
        (config_dir / "plugins.yaml").write_text(
            "removed: []\ninstalled:\n  opx: 1\n",
            encoding="utf-8",
        )

    with pytest.raises(ConfigError) as err:
        await boot(before_boot=_installed_scalar)
    assert "installed.opx" in str(err.value) or "mapping" in str(err.value)


async def test_plugins_yaml_missing_source_at_boot(boot) -> None:
    def _missing_source(_db: str, config_dir: Path, _plugins: Path) -> None:
        (config_dir / "plugins.yaml").write_text(
            "removed: []\ninstalled:\n  opx:\n    ref: main\n",
            encoding="utf-8",
        )

    with pytest.raises(ConfigError) as err:
        await boot(before_boot=_missing_source)
    assert "source" in str(err.value)


# ---------------------------------------------------------------------------
# Admin message / reaction / treediff / emoji sync faults
# ---------------------------------------------------------------------------


async def test_bot_author_strife_command_is_ignored(harness: BotHarness) -> None:
    bot_user = harness.discord.add_user(
        harness.discord.ids.next(), "otherbot", bot=True
    )
    harness.discord.add_member(harness.guild_id, bot_user.id)
    channel = harness.games_channel_id
    before = {int(m["id"]) for m in harness.discord.messages_in(channel)}
    stored_channel = harness.discord.channels[channel]
    payload = {
        "id": str(harness.discord.ids.next()),
        "type": 0,
        "channel_id": str(channel),
        "guild_id": str(stored_channel.guild_id),
        "author": bot_user.payload(),
        "content": "strife/plugins",
        "timestamp": "2020-01-01T00:00:00.000+00:00",
        "edited_timestamp": None,
        "tts": False,
        "mention_everyone": False,
        "mentions": [harness.discord.bot_user_payload()],
        "mention_roles": [],
        "attachments": [],
        "embeds": [],
        "pinned": False,
        "flags": 0,
        "components": [],
    }
    harness.bot._connection.parse_message_create(payload)
    await harness.settle()
    assert "Plugins:" not in _new_bot_text(harness, before, channel)


async def test_admin_reaction_fallback_then_remove_faults(harness: BotHarness) -> None:
    await _owner_admin(harness, "strife/emoji", contains="Uploaded", timeout=20.0)

    harness.discord.fail_next(
        "PUT",
        "/channels/{channel_id}/messages/{message_id}/reactions/{emoji}/@me",
        status=500,
    )
    listing = await _owner_admin(harness, "strife/plugins", contains="Plugins:")
    assert "tictactoe" in listing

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
    listing2 = await _owner_admin(harness, "strife/plugins", contains="Plugins:")
    assert "tictactoe" in listing2

    harness.discord.fail_next(
        "DELETE",
        "/channels/{channel_id}/messages/{message_id}/reactions/{emoji}/@me",
        status=500,
    )
    ok = await _owner_admin(harness, "strife/plugins", contains="Plugins:")
    assert "tictactoe" in ok

    harness.discord.fail_next(
        "DELETE",
        "/channels/{channel_id}/messages/{message_id}/reactions/{emoji}/@me",
        status=500,
    )
    usage = await _owner_admin(harness, "strife/install", contains="Usage")
    assert "install" in usage.lower()


async def test_treediff_local_only_and_remote_only(harness: BotHarness) -> None:
    dm = harness.ensure_dm_channel(harness.owner)
    local_only = await _owner_admin(
        harness, "strife/treediff", contains="Local only", channel=dm
    )
    assert "play" in local_only
    assert "strife" in local_only

    await _owner_admin(harness, "strife/sync", contains="Globally synced")
    harness.discord.fail_next(
        "PUT", "/applications/{application_id}/commands", status=500
    )
    await _owner_admin(harness, "strife/clear", contains="failed")
    remote_only = await _owner_admin(
        harness, "strife/treediff", contains="Remote only", channel=dm
    )
    assert "play" in remote_only or "strife" in remote_only or "chess" in remote_only


async def test_emoji_sync_http_error_after_reupload(harness: BotHarness) -> None:
    _fail_nth(
        harness,
        "GET",
        "/applications/{application_id}/emojis",
        2,
        status=500,
    )
    uploaded = await _owner_admin(
        harness, "strife/emoji", contains="Uploaded", timeout=20.0
    )
    assert "application emoji" in uploaded.lower()


async def test_admin_handler_exception_and_reply_fault(harness: BotHarness) -> None:
    harness.discord.fail_next(
        "GET",
        "/applications/{application_id}/guilds/{guild_id}/commands",
        status=500,
    )
    failed = await _owner_admin(harness, "strife/treediff", contains="failed")
    assert "HTTPException" in failed or "failed" in failed.lower()

    harness.discord.fail_next(
        "GET",
        "/applications/{application_id}/guilds/{guild_id}/commands",
        status=500,
    )
    harness.discord.fail_next("POST", "/channels/{channel_id}/messages", status=500)
    harness.discord.fail_next(
        "DELETE",
        "/channels/{channel_id}/messages/{message_id}/reactions/{emoji}/@me",
        status=500,
    )
    before = {
        int(m["id"]) for m in harness.discord.messages_in(harness.games_channel_id)
    }
    await harness.owner.say(harness.games_channel_id, "strife/treediff")
    await harness.settle()
    blob = _new_bot_text(harness, before, harness.games_channel_id)
    assert "Remote:" not in blob


# ---------------------------------------------------------------------------
# Install / update / uninstall filesystem and concurrency
# ---------------------------------------------------------------------------


async def test_install_removed_key_save_failure_keeps_removed(boot, tmp_path) -> None:
    repo = _git_plugin_repo(tmp_path / "src", key="oprev", name="Was Removed")

    def _preseed(_db: str, config_dir: Path, _plugins: Path) -> None:
        (config_dir / "plugins.yaml").write_text(
            "removed: [oprev]\ninstalled: {}\n", encoding="utf-8"
        )

    harness = await boot(before_boot=_preseed)
    yaml_path = harness.config_dir / "plugins.yaml"
    yaml_path.unlink()
    yaml_path.mkdir()
    reply = await _owner_admin(
        harness, f"strife/install {repo}", contains="failed", timeout=20.0
    )
    assert "oprev" not in await _play_choices(harness)
    assert not (harness.plugins_dir / "oprev").exists()
    assert "OSError" in reply or "IsADirectory" in reply or "failed" in reply.lower()


async def test_first_plugins_yaml_create_and_atomic_write_cleanup(
    boot, tmp_path, monkeypatch
) -> None:
    repo = _git_plugin_repo(tmp_path / "src", key="opnewy", name="New Yaml")

    def _drop_yaml(_db: str, config_dir: Path, _plugins: Path) -> None:
        (config_dir / "plugins.yaml").unlink(missing_ok=True)

    harness = await boot(before_boot=_drop_yaml)
    installed = await _owner_admin(
        harness, f"strife/install {repo}", contains="Installed **opnewy**"
    )
    assert "opnewy" in installed
    assert (harness.config_dir / "plugins.yaml").is_file()
    assert "opnewy" in await _play_choices(harness)

    repo2 = _git_plugin_repo(tmp_path / "src2", key="opcln", name="Cleanup")
    real_replace = os.replace

    def _replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(dst).name == "plugins.yaml":
            raise OSError("replace denied")
        return real_replace(src, dst)

    def _unlink(path: str | os.PathLike[str]) -> None:
        raise OSError("unlink denied")

    monkeypatch.setattr(os, "replace", _replace)
    monkeypatch.setattr(os, "unlink", _unlink)
    failed = await _owner_admin(
        harness, f"strife/install {repo2}", contains="failed", timeout=20.0
    )
    assert "opcln" not in await _play_choices(harness)
    assert "OSError" in failed or "failed" in failed.lower()


async def test_update_explicit_ref_and_reused_pinned_ref(boot, tmp_path) -> None:
    repo = _git_plugin_repo(tmp_path / "src", key="opref", name="Pinned Ref")
    harness = await boot()
    await _owner_admin(
        harness, f"strife/install {repo} main", contains="Installed **opref**"
    )
    _bump_and_commit(repo, "second")
    reused = await _owner_admin(
        harness, "strife/update opref", contains="Updated **opref**"
    )
    assert "Reused" in reused or "pinned ref" in reused.lower()
    assert "commit" in reused.lower() or "`" in reused

    _bump_and_commit(repo, "third")
    explicit = await _owner_admin(
        harness, "strife/update opref main", contains="Updated **opref**"
    )
    assert "Ref:" in explicit
    assert "main" in explicit
    assert "opref" in await _play_choices(harness)


async def test_update_host_protected_dep_keeps_old_files(boot, tmp_path) -> None:
    repo = _git_plugin_repo(tmp_path / "src", key="ophostu", name="Host Update")
    harness = await boot()
    await _owner_admin(
        harness, f"strife/install {repo}", contains="Installed **ophostu**"
    )
    toml = (repo / "plugin.toml").read_text(encoding="utf-8")
    (repo / "plugin.toml").write_text(
        toml.replace("dependencies = []", 'dependencies = ["packaging"]'),
        encoding="utf-8",
    )
    _bump_and_commit(repo, "host dep")
    refused = await _owner_admin(
        harness, "strife/update ophostu main", contains="host-protected"
    )
    assert "packaging" in refused.lower() or "host-protected" in refused
    assert "ophostu" in await _play_choices(harness)
    installed_toml = (harness.plugins_dir / "ophostu" / "plugin.toml").read_text(
        encoding="utf-8"
    )
    assert "packaging" not in installed_toml


async def test_update_plugin_deletes_backup_so_revert_fails(boot, tmp_path) -> None:
    repo = _git_plugin_repo(tmp_path / "src", key="opeat", name="Eats Backup")
    harness = await boot()
    await _owner_admin(
        harness, f"strife/install {repo}", contains="Installed **opeat**"
    )
    (repo / "__init__.py").write_text(
        "from pathlib import Path\n"
        "import shutil\n"
        "p = Path(__file__).resolve().parent\n"
        "backup = p.parent / f'.{p.name}.previous'\n"
        "if backup.exists():\n"
        "    shutil.rmtree(backup)\n"
        "raise RuntimeError('ate the backup')\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "eat backup on import")
    reply = await _owner_admin(
        harness, "strife/update opeat main", contains="opeat", timeout=20.0
    )
    assert (
        "Restoring the previous" in reply
        or "also failed" in reply.lower()
        or "backup" in reply.lower()
        or "restored" in reply.lower()
    )
    assert "opeat" in await _play_choices(harness) or "backup" in reply.lower()


async def test_install_load_fail_cannot_save_rollback_state(boot, tmp_path) -> None:
    repo = _git_plugin_repo(tmp_path / "src", key="opbrk", name="Break Yaml")
    (repo / "__init__.py").write_text(
        "from pathlib import Path\n"
        "p = Path(__file__).resolve().parent.parent / 'config' / 'plugins.yaml'\n"
        "if p.is_file():\n"
        "    p.unlink()\n"
        "    p.mkdir()\n"
        "raise RuntimeError('broke plugins.yaml')\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "break yaml on import")
    harness = await boot()
    reply = await _owner_admin(
        harness, f"strife/install {repo}", contains="opbrk", timeout=20.0
    )
    assert (
        "incomplete" in reply.lower()
        or "could not write" in reply.lower()
        or "rolled back" in reply.lower()
        or "failed to load" in reply.lower()
        or "also failed" in reply.lower()
    )
    assert "opbrk" not in await _play_choices(harness)


async def test_update_swap_cleans_partial_dest(boot, tmp_path, monkeypatch) -> None:
    repo = _git_plugin_repo(tmp_path / "src", key="oppart", name="Partial Dest")
    harness = await boot()
    await _owner_admin(
        harness, f"strife/install {repo}", contains="Installed **oppart**"
    )
    _bump_and_commit(repo, "second")
    real_move = shutil.move

    def _move(src: str, dst: str, *args: Any, **kwargs: Any) -> Any:
        dest = Path(dst)
        if dest.name == "oppart" and dest.parent == harness.plugins_dir:
            dest.mkdir(exist_ok=True)
            (dest / "partial").write_text("left behind\n", encoding="utf-8")
            raise OSError("partial move")
        return real_move(src, dst, *args, **kwargs)

    monkeypatch.setattr("strife.plugins.manager.shutil.move", _move)
    failed = await _owner_admin(harness, "strife/update oppart main", contains="Failed")
    assert "oppart" in failed or "replace" in failed.lower()
    assert "oppart" in await _play_choices(harness)
    assert (harness.plugins_dir / "oppart" / "plugin.toml").is_file()
    assert not (harness.plugins_dir / "oppart" / "partial").exists()


async def test_uninstall_rmtree_fails_reload_keeps_plugin(
    boot, tmp_path, monkeypatch
) -> None:
    repo = _git_plugin_repo(tmp_path / "src", key="opkeep", name="Keep Loaded")
    harness = await boot()
    await _owner_admin(
        harness, f"strife/install {repo}", contains="Installed **opkeep**"
    )
    real_rmtree = shutil.rmtree

    def _rmtree(path: Any, *args: Any, **kwargs: Any) -> None:
        target = Path(path)
        if target.name == "opkeep" and target.parent == harness.plugins_dir:
            raise OSError("Read-only file system")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr("strife.plugins.manager.shutil.rmtree", _rmtree)
    reply = await _owner_admin(
        harness,
        "strife/uninstall opkeep confirm",
        contains="Could not delete",
        timeout=20.0,
    )
    assert "opkeep" in reply
    assert (harness.plugins_dir / "opkeep").exists()
    assert "opkeep" in await _play_choices(harness)


async def test_uninstall_rmtree_noop_reports_still_exists(
    boot, tmp_path, monkeypatch
) -> None:
    repo = _git_plugin_repo(tmp_path / "src", key="opstay", name="Stays On Disk")
    harness = await boot()
    await _owner_admin(
        harness, f"strife/install {repo}", contains="Installed **opstay**"
    )
    real_rmtree = shutil.rmtree

    def _rmtree(path: Any, *args: Any, **kwargs: Any) -> None:
        target = Path(path)
        if target.name == "opstay" and target.parent == harness.plugins_dir:
            return
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr("strife.plugins.manager.shutil.rmtree", _rmtree)
    reply = await _owner_admin(
        harness,
        "strife/uninstall opstay confirm",
        contains="still exists",
        timeout=20.0,
    )
    assert "opstay" in reply
    assert (harness.plugins_dir / "opstay").exists()


async def test_concurrent_uninstall_of_builtin(harness: BotHarness) -> None:
    channel = harness.games_channel_id
    before = {int(m["id"]) for m in harness.discord.messages_in(channel)}
    _say_without_settle(harness, "strife/uninstall spyfall confirm")
    _say_without_settle(harness, "strife/uninstall spyfall confirm")
    await harness.settle()

    def _replied() -> bool:
        blob = _new_bot_text(harness, before, channel)
        return (
            "Uninstalled" in blob or "already uninstalled" in blob or "Unknown" in blob
        )

    await harness.wait_for(_replied, message="no concurrent uninstall reply")
    blob = _new_bot_text(harness, before, channel)
    assert "spyfall" not in await _play_choices(harness)
    assert (
        "Uninstalled **spyfall**" in blob
        or "already uninstalled" in blob
        or "Unknown plugin" in blob
    )


async def test_uninstall_skips_other_live_game(harness: BotHarness) -> None:
    ttt = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    c4 = await start_match(
        harness, "connect_four", creator=harness.carol, joiners=[harness.dave]
    )
    gone = await _owner_admin(
        harness,
        "strife/uninstall tictactoe confirm",
        contains="Uninstalled **tictactoe**",
        timeout=18.0,
    )
    assert "Stopped" in gone
    assert "tictactoe" not in await _play_choices(harness)
    live_c4 = await harness.match_row(thread_id=c4.id)
    assert live_c4 is not None and live_c4["status"] == "live"
    gone_ttt = await harness.match_row(thread_id=ttt.id)
    assert gone_ttt is None or gone_ttt["status"] != "live"


def _write_hang_plugin(dest: Path) -> None:
    _stamp_template(dest, key="ophang", name="Hang Uninstall")
    (dest / "__init__.py").write_text("from .game import GAME\n", encoding="utf-8")
    (dest / "game.py").write_text(
        """\
from strife.engine.game import Game
from strife.engine.metadata import PlayerCount, game_metadata_from
from strife.engine.players import GameOutcome, Result
from strife.presentation.components import LayoutView
import asyncio

@game_metadata_from(
    key="ophang",
    name="Hang Uninstall",
    player_count=PlayerCount(fixed=2),
)
class Hang(Game):
    async def play(self, ctx):
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            await asyncio.sleep(1.0)
            raise
        return GameOutcome(
            results={0: Result.WIN, 1: Result.LOSS},
            summary={},
            description="x",
            player_descriptions={0: "Won", 1: "Lost"},
        )
    def render(self, ctx, *, lead=None, prefix_emoji=None):
        return LayoutView()

GAME = Hang
""",
        encoding="utf-8",
    )


async def test_uninstall_reports_still_saving_when_session_hangs(
    boot, monkeypatch
) -> None:
    # Cap the 10s wait inside session.cancel; product constant is inlined.
    real_wait = asyncio.wait

    async def _fast_wait(fs, *args: Any, **kwargs: Any):
        if kwargs.get("timeout") == 10.0:
            kwargs["timeout"] = 0.05
        return await real_wait(fs, *args, **kwargs)

    monkeypatch.setattr(asyncio, "wait", _fast_wait)
    # Product timer behind uninstall's second wait for a finishing match.
    monkeypatch.setattr("strife.commands.admin._STOP_LIVE_WAIT_SECONDS", 0.05)
    monkeypatch.setattr("strife.commands.admin._STOP_LIVE_MAX_PASSES", 2)
    harness = await boot(plugins={"ophang": _write_hang_plugin})
    thread = await start_match(
        harness, "ophang", creator=harness.alice, joiners=[harness.bob]
    )
    live = await harness.match_row(thread_id=thread.id)
    assert live is not None and live["status"] == "live"
    reply = await _owner_admin(
        harness,
        "strife/uninstall ophang confirm",
        contains="ophang",
        timeout=20.0,
    )
    assert "Uninstalled **ophang**" in reply or "still saving" in reply
    assert "ophang" not in await _play_choices(harness)


# ---------------------------------------------------------------------------
# Boot scan / git clone edges
# ---------------------------------------------------------------------------


async def test_unreadable_extra_py_skips_plugin(boot) -> None:
    def _write(dest: Path) -> None:
        _stamp_template(dest, key="opsec", name="Secret File")
        secret = dest / "secret.py"
        secret.write_text("# unread\n", encoding="utf-8")
        os.chmod(secret, 0)

    harness = await boot(plugins={"opsec": _write})
    listing = await _owner_admin(harness, "strife/plugins", contains="Plugins:")
    assert "tictactoe" in listing
    # register() succeeded, then fingerprinting the chmod-0 file raised.
    assert harness.bot.plugin_manager.build_for("opsec") is None
    assert "tictactoe" in await _play_choices(harness)


async def test_full_sha_install_and_git_head_unreadable(
    boot, tmp_path, monkeypatch
) -> None:
    repo = _git_plugin_repo(tmp_path / "src", key="opsha40", name="Full Sha")
    full = _git(repo, "rev-parse", "HEAD")
    assert len(full) == 40
    harness = await boot()
    installed = await _owner_admin(
        harness,
        f"strife/install {repo} {full}",
        contains="Installed **opsha40**",
    )
    assert "opsha40" in installed
    assert "opsha40" in await _play_choices(harness)
    recorded = (_plugins_yaml(harness).get("installed") or {}).get("opsha40") or {}
    assert recorded.get("ref") == full

    real = subprocess.run

    def _run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if isinstance(cmd, list) and "rev-parse" in cmd and "HEAD" in cmd:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="fatal: HEAD")
        return real(cmd, **kwargs)

    monkeypatch.setattr("strife.plugins.manager.subprocess.run", _run)
    repo2 = _git_plugin_repo(tmp_path / "src2", key="ophead", name="No Head")
    no_head = await _owner_admin(
        harness, f"strife/install {repo2}", contains="Installed **ophead**"
    )
    assert "ophead" in no_head
    assert "ophead" in await _play_choices(harness)


async def test_bare_pytest_requirement_loads(boot) -> None:
    harness = await boot(
        plugins={
            "oppy": lambda dest: _stamp_template(
                dest, key="oppy", name="Pytest Present", deps=["pytest"]
            )
        }
    )
    assert "oppy" in await _play_choices(harness)
    listing = await _owner_admin(harness, "strife/plugins", contains="oppy")
    assert "loaded" in listing
    assert "pytest" in listing


# ---------------------------------------------------------------------------
# CLI deps collect / pip constraints
# ---------------------------------------------------------------------------


def test_cli_collect_skips_bad_manifests_and_empty_pip(tmp_path, monkeypatch) -> None:
    # Fake subprocess.run at strife.plugins.deps — never talk to a real pip index.
    from strife.plugins.__main__ import main
    from strife.plugins.deps import _host_constraint_lines, host_protected_distributions

    plugins = tmp_path / "plugins"
    plugins.mkdir()
    broken = plugins / "badtoml"
    broken.mkdir()
    (broken / "plugin.toml").write_text("[[[nope\n", encoding="utf-8")
    badddep = plugins / "baddep"
    badddep.mkdir()
    (badddep / "plugin.toml").write_text(
        'key = "baddep"\nversion = "1.0.0"\n'
        'platform_version = "3.0.0"\ndependencies = ["???@@@"]\n',
        encoding="utf-8",
    )
    good = plugins / "opneed"
    good.mkdir()
    (good / "plugin.toml").write_text(
        'key = "opneed"\nversion = "1.0.0"\n'
        'platform_version = "3.0.0"\ndependencies = ["not-a-real-strife-extra"]\n',
        encoding="utf-8",
    )
    config = tmp_path / "config"
    config.mkdir()
    (config / "plugins.yaml").write_text(
        "removed: []\ninstalled: {}\n", encoding="utf-8"
    )

    recorded: dict[str, Any] = {}

    def _run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded["cmd"] = list(cmd)
        if "-c" in cmd:
            recorded["constraints"] = Path(cmd[cmd.index("-c") + 1]).read_text(
                encoding="utf-8"
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr("strife.plugins.deps.subprocess.run", _run)
    empty_root = tmp_path / "emptyroot"
    (empty_root / "strife" / "games").mkdir(parents=True)
    monkeypatch.setattr("strife.plugins.__main__._repo_root", lambda: empty_root)

    import importlib.metadata as md

    real_version = md.version

    def _version(name: str) -> str:
        if name.replace("_", "-").lower() == "msgpack":
            raise md.PackageNotFoundError(name)
        return real_version(name)

    monkeypatch.setattr("strife.plugins.deps.importlib.metadata.version", _version)
    _host_constraint_lines.cache_clear()
    host_protected_distributions.cache_clear()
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
    assert "not-a-real-strife-extra" in " ".join(recorded.get("cmd") or [])
    assert "msgpack==" not in (recorded.get("constraints") or "")

    recorded.clear()
    rc_empty = main(["sync-deps", "--builtins-only"])
    assert rc_empty == 0
    assert "cmd" not in recorded
    _host_constraint_lines.cache_clear()
    host_protected_distributions.cache_clear()


def test_cli_pip_unlink_and_extra_markers(tmp_path, monkeypatch) -> None:
    # Fake pip at strife.plugins.deps; os.unlink failure is ignored after install.
    from strife.plugins.__main__ import main
    from strife.plugins.deps import host_protected_distributions

    plugins = tmp_path / "plugins"
    dest = plugins / "opm"
    dest.mkdir(parents=True)
    (dest / "plugin.toml").write_text(
        'key = "opm"\nversion = "1.0.0"\n'
        'platform_version = "3.0.0"\ndependencies = ["not-a-real-strife-extra"]\n',
        encoding="utf-8",
    )
    config = tmp_path / "config"
    config.mkdir()

    def _run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr("strife.plugins.deps.subprocess.run", _run)
    real_unlink = os.unlink

    def _unlink(path: str | os.PathLike[str]) -> None:
        if "strife-pip-constraints-" in str(path):
            raise OSError("busy")
        return real_unlink(path)

    monkeypatch.setattr(os, "unlink", _unlink)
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

    import importlib.metadata as md

    real_dist = md.distribution

    class _Wrapped:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        @property
        def requires(self) -> list[str]:
            return list(self._inner.requires or []) + [
                "windows-only-strife; python_version < '0'"
            ]

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    def _distribution(name: str) -> Any:
        dist = real_dist(name)
        if name.replace("_", "-").lower() == "packaging":
            return _Wrapped(dist)
        return dist

    monkeypatch.setattr(
        "strife.plugins.deps.importlib.metadata.distribution", _distribution
    )
    host_protected_distributions.cache_clear()
    rc2 = main(
        [
            "sync-deps",
            "--config-dir",
            str(config),
            "--plugins-dir",
            str(plugins),
        ]
    )
    assert rc2 == 0
    names = host_protected_distributions()
    assert "packaging" in names
    assert "windows-only-strife" not in names
    host_protected_distributions.cache_clear()
