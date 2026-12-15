"""Offline About cards and signed What's New navigation."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from strife import __platform_version__, __version__
from strife.changelog import Changelog, ChangelogCatalog, Release
from strife.commands.about import AboutService
from strife.config import load_app_config
from strife.engine.metadata import GameMetadata
from strife.presentation.compiler import Compiler
from strife.presentation.emoji import EmojiResolver
from strife.routing import prefixes as P
from strife.routing.cache import InMemoryPayloadCache
from strife.routing.custom_id import CustomIdEncoder

USER_ID = 123456789012345678


@pytest.fixture
def about():
    config = load_app_config(Path(__file__).resolve().parents[1] / "config")
    emoji = EmojiResolver(config.emoji)
    encoder = CustomIdEncoder(InMemoryPayloadCache(), signing_key=b"offline-about")
    registry = Mock()
    registry.all.return_value = [
        GameMetadata(key=key, name=key.title())
        for key in ("undated", "older", "recent", "newest")
    ]
    return AboutService(
        Compiler(emoji, encoder),
        emoji,
        config.text,
        ChangelogCatalog(),
        registry,
        config,
    )


def _card(about, view):
    body = []
    controls = {}
    for item in view.walk_children():
        if isinstance(item, discord.ui.TextDisplay):
            body.append(item.content)
        elif isinstance(item, discord.ui.Button) and item.custom_id:
            route = about.compiler.encoder.decode(item.custom_id)
            controls[route.source] = (route, item)
    blob = "\n".join(body)
    assert blob.startswith(f"### {about.emoji.get('logo')} Strife")
    assert blob.count("### ") == 1
    assert len(blob) <= 4000
    return blob, controls


def _build(about, tab="changes", **kwargs):
    return about.compiler.compile(
        about.build(tab, **kwargs), resource_id=USER_ID, prefix=P.ABOUT_NAV
    )


async def _click(about, controls, source):
    route, button = controls[source]
    assert not button.disabled and route.prefix == P.ABOUT_NAV
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=USER_ID), response=AsyncMock()
    )
    await about.navigate(interaction, route)
    return _card(about, interaction.response.edit_message.await_args.kwargs["view"])


async def test_about_routes_and_project_links(about):
    view = _build(about, "main")
    body, controls = _card(about, view)
    assert __version__ in body and __platform_version__ in body
    assert "https://github.com/quantumbagel" in body
    rows = [
        item for item in view.walk_children() if isinstance(item, discord.ui.ActionRow)
    ]
    assert [[button.label for button in row.children] for row in rows] == [
        ["Browse Games", "What's New"],
        ["Background", "Credits", "GitHub"],
    ]
    assert all(button.emoji for row in rows for button in row.children)
    assert rows[1].children[-1].url == "https://github.com/quantumbagel/Strife"
    catalog, button = controls["catalog"]
    assert button.style == discord.ButtonStyle.primary
    assert catalog.prefix == P.CAT_NAV and catalog.payload == {
        "from_about": True,
        "page": 0,
    }

    background, nav = await _click(about, controls, "background")
    assert "lock in" in background and "750" in background and ":D" in background
    assert (await _click(about, nav, "back"))[0] == body
    credits, nav = await _click(about, controls, "attributions")
    assert (await _click(about, nav, "back"))[0] == body
    for link in ("github.com/Pixelz22/LoRiggioDev", "github.com/PlayCord/bot"):
        assert link in background and link in credits
    for link in (
        "Rapptz/discord.py",
        "MagicStack/asyncpg",
        "pydantic/pydantic",
        "msgpack/msgpack-python",
        "yaml/pyyaml",
        "icons8.com",
        "discordapp.com/users/659823188049657858",
    ):
        assert link in credits
    assert credits.count("MIT") == 3 and credits.count("Apache 2.0") == 2
    assert "GPLv3" in credits and "free for personal use" in credits


async def test_hub_ranks_game_summaries_by_date_not_registry_or_version(about):
    for key, date in (
        ("undated", ""),
        ("older", "2025-12-31"),
        ("recent", "2026-01-01"),
        ("newest", "2026-12-01"),
        ("unlisted", "2026-12-31"),
    ):
        release = Release(
            "1.0.0" if key == "newest" else "9.0.0",
            date,
            "" if key == "recent" else f"Updated {key}.",
            fixed=("First fix.",),
        )
        about.changelogs.games[key] = Changelog("game", key, (release,))
    _, main = _card(about, _build(about, "main"))
    hub, controls = await _click(about, main, "changes")
    assert (
        hub.index("Updated newest.")
        < hub.index("First fix.")
        < hub.index("Updated older.")
    )
    assert "undated" not in hub and "unlisted" not in hub
    assert "Game API" in hub and "developers" in hub
    assert controls["platform"][1].label == "Game API"
    assert (await _click(about, controls, "back"))[0] == _card(
        about, _build(about, "main")
    )[0]


async def test_grouped_notes_keep_code_and_skip_empty_groups(about):
    release = Release(
        "1.2.3",
        "2026-12-01",
        "Better clocks.",
        added=(
            "ctx.paused_seconds(start, end) counts pauses.",
            "Use `MockContext` in tests.",
            "BotRequest.form_fields lists the choices.",
        ),
        fixed=("STRIFE_SINGLE_INSTANCE now works.",),
    )
    about.changelogs.platform = Changelog("platform", None, (release,))
    body, controls = _card(about, _build(about, scope="platform"))
    assert body.count("**Added**") == 1 and body.count("**Fixed**") == 1
    assert "**Removed**" not in body and "**Changed**" not in body
    assert "`ctx.paused_seconds(start, end)`" in body
    assert "`STRIFE_SINGLE_INSTANCE`" in body
    assert "Use `MockContext` in tests." in body
    assert "`BotRequest.form_fields` lists the choices." in body
    assert body.count(about.emoji.get("bullet")) == 4
    assert controls["platform"][1].disabled and "jump" not in controls


async def test_every_note_survives_paging_and_back_restores_games_page(about):
    release = Release(
        "9.9.9",
        "2026-12-01",
        "Long release. " + "Q" * 4500,
        added=("Z" * 5200, "Final addition."),
        changed=tuple(f"Update {index}." for index in range(24)),
        fixed=("Last fix.",),
        removed=("Last removal.",),
    )
    about.changelogs.games["newest"] = Changelog("game", "newest", (release,))
    _card(about, _build(about))
    _, controls = _card(about, _build(about, scope="games"))
    assert controls["prev"][1].disabled and not controls["jump"][1].disabled
    origin, controls = await _click(about, controls, "next")
    assert "Newest" in origin and controls["next"][1].disabled
    body, controls = await _click(about, controls, "game")
    assert controls["prev"][1].disabled
    pages = []
    while True:
        assert "9.9.9" in body and len(body) < 1500
        assert "…" not in body and len(pages) < 40
        assert controls["jump"][0].payload["page"] == len(pages)
        assert controls["jump"][0].payload["games_page"] == 1
        assert controls["back"][0].payload == {
            "tab": "changes",
            "scope": "games",
            "page": 1,
        }
        pages.append(body)
        if controls["next"][1].disabled:
            break
        body, controls = await _click(about, controls, "next")
    combined = "\n".join(pages)
    assert combined.count("Q") == 4500
    assert combined.count("Z") == 5200
    for note in (
        *release.added[1:],
        *release.changed,
        *release.fixed,
        *release.removed,
    ):
        assert combined.count(note) == 1
    previous, controls = await _click(about, controls, "prev")
    assert previous == pages[-2]
    restored, _ = await _click(about, controls, "back")
    assert restored == origin


async def test_empty_and_stale_game_notes_still_have_a_return_path(about):
    about.registry.all.return_value = []
    stale, controls = _card(
        about, _build(about, scope="game", game_key="gone", games_page=7)
    )
    assert about.text.get("changes.empty") in stale
    listing, controls = await _click(about, controls, "back")
    assert about.text.get("changes.no_games") in listing
    assert "game" not in controls and "jump" not in controls
    assert (await _click(about, controls, "back"))[0] == _card(about, _build(about))[0]
