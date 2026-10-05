"""Owner ``strife/`` commands and local git plugin repos for operator tests."""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from tests.harness.bot import REPO_ROOT, BotHarness
from tests.harness.render import text

TEMPLATE = REPO_ROOT / "templates" / "game-plugin"


def new_bot_text(harness: BotHarness, before_ids: set[int], channel: int) -> str:
    """Text of every message in *channel* that isn't in *before_ids*."""
    blobs = []
    for message in harness.discord.messages_in(channel):
        if int(message["id"]) in before_ids:
            continue
        blob = text(message)
        if blob:
            blobs.append(blob)
    return "\n".join(blobs)


async def owner_command(
    harness: BotHarness,
    command: str,
    *,
    contains: str,
    timeout: float = 20.0,
    channel: int | None = None,
) -> str:
    """Send an owner ``strife/`` command and wait for a reply containing *contains*.

    The bot listens for content starting with ``strife/``
    (``strife/commands/admin.py``), not the mention prefix.
    """
    channel_id = harness.games_channel_id if channel is None else channel
    before = {int(m["id"]) for m in harness.discord.messages_in(channel_id)}
    await harness.owner.say(channel_id, command)

    def _found() -> bool:
        return contains in new_bot_text(harness, before, channel_id)

    await harness.wait_for(
        _found,
        timeout=timeout,
        message=f"no owner-command reply containing {contains!r} after {command!r}",
    )
    return new_bot_text(harness, before, channel_id)


def git(cwd: Path, *args: str) -> str:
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


def stamp_template(
    dest: Path,
    *,
    key: str,
    name: str,
    deps: list[str] | None = None,
) -> None:
    """Copy ``templates/game-plugin`` to *dest* with a unique key and fixed seating."""
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(
        TEMPLATE, dest, ignore=shutil.ignore_patterns(".git", "__pycache__")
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


def git_plugin_repo(
    root: Path,
    *,
    key: str,
    name: str,
    deps: list[str] | None = None,
    before_commit: Callable[[Path], None] | None = None,
) -> Path:
    """A one-commit git repo of the template plugin, ready for ``strife/install``."""
    dest = root / key
    stamp_template(dest, key=key, name=name, deps=deps)
    if before_commit is not None:
        before_commit(dest)
    git(dest, "init", "-b", "main")
    git(dest, "add", "-A")
    git(dest, "commit", "-m", "initial plugin")
    return dest.resolve()


def bump_and_commit(repo: Path, message: str) -> None:
    game = repo / "game.py"
    game.write_text(
        game.read_text(encoding="utf-8") + f"\n# {message}\n", encoding="utf-8"
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-m", message)


def plugins_yaml(harness: BotHarness) -> dict[str, Any]:
    path = harness.config_dir / "plugins.yaml"
    if not path.exists() or path.is_dir():
        return {"removed": [], "installed": {}}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    assert isinstance(data, dict)
    return data


async def play_choices(harness: BotHarness, user: Any = None) -> set[str]:
    """Game keys ``/play`` autocomplete offers *user* (Alice by default)."""
    actor = user or harness.alice
    choices = await actor.autocomplete("play", focused="game")
    return {str(c.get("value") or c.get("name") or "") for c in choices}


__all__ = [
    "TEMPLATE",
    "bump_and_commit",
    "git",
    "git_plugin_repo",
    "new_bot_text",
    "owner_command",
    "play_choices",
    "plugins_yaml",
    "stamp_template",
]
