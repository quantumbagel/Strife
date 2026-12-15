"""Offline lobby contracts: real metadata, builders, compiler and signed dispatch."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from strife.config import load_app_config
from strife.engine.registry import GameRegistry
from strife.matchmaking.lobby import Lobby, LobbyMember, QueuedBot
from strife.matchmaking.registries import SessionRegistries, UserLocation
from strife.matchmaking.service import LobbyService
from strife.matchmaking.settings_view import access_pages, build_settings_view
from strife.plugins.manager import PluginManager
from strife.presentation.compiler import Compiler
from strife.presentation.emoji import EmojiResolver
from strife.routing import prefixes as P
from strife.routing.cache import InMemoryPayloadCache
from strife.routing.custom_id import CustomIdEncoder


@pytest.fixture(scope="module")
def registry():
    registry = GameRegistry()
    root = Path(__file__).resolve().parents[1]
    PluginManager.from_paths(
        config_dir=root / "config", plugins_dir=root / "plugins"
    ).load(registry)
    return registry


@pytest.fixture
def service(registry):
    config = load_app_config(Path(__file__).resolve().parents[1] / "config")
    emoji = EmojiResolver(config.emoji)
    encoder = CustomIdEncoder(InMemoryPayloadCache(), signing_key=b"offline-lobby-test")
    service = LobbyService(
        SimpleNamespace(),
        SessionRegistries(),
        registry,
        Compiler(emoji, encoder),
        config,
        emoji,
        Mock(),
    )
    service._check_lobby_channel_access = AsyncMock(return_value=True)
    service._error = AsyncMock()
    service._success = AsyncMock()
    return service


@pytest.fixture
def lobby(service):
    lobby = Lobby(
        1234567890123456789,
        2,
        3,
        "tictactoe",
        1,
        True,
        members=[LobbyMember(1, "Host")],
        settings={"first_move": "creator"},
    )
    service.registries.add_lobby(lobby)
    return lobby


def _text(view):
    return "\n".join(
        item.content
        for item in view.walk_children()
        if isinstance(item, discord.ui.TextDisplay)
    )


def _controls(service, view):
    return [
        (service.compiler.encoder.decode(item.custom_id), item)
        for item in view.walk_children()
        if getattr(item, "custom_id", None)
    ]


def _control(service, view, source, **payload):
    return next(
        item
        for route, item in _controls(service, view)
        if route.source == source and payload.items() <= route.payload.items()
    )


def _compile(service, lobby, view):
    result = service.compiler.compile(
        view, resource_id=lobby.thread_id, prefix=P.LOBBY_JOIN
    )
    assert len(list(result.walk_children())) <= 40
    assert len(_text(result)) <= 4000
    assert sum(line.startswith("### ") for line in _text(result).splitlines()) == 1
    ids = [item.custom_id for _, item in _controls(service, result)]
    assert len(ids) == len(set(ids))
    return result


def _public(service, lobby):
    return _compile(
        service,
        lobby,
        service._build_lobby_view(lobby, service.registry.metadata(lobby.game_key)),
    )


def _settings(service, lobby, **kwargs):
    return _compile(
        service,
        lobby,
        build_settings_view(
            lobby,
            service.registry.metadata(lobby.game_key),
            service.emoji,
            service.text,
            **kwargs,
        ),
    )


async def _click(service, view, item, *, actor=1, message_id=42, values=None):
    message = SimpleNamespace(
        id=message_id,
        components=[discord.components.Container(view.to_components()[0], None)],
    )
    interaction = Mock(
        spec=discord.Interaction,
        message=message,
        user=SimpleNamespace(id=actor),
        extras={},
        data={"custom_id": item.custom_id, "values": values or []},
    )
    interaction.response = Mock(defer=AsyncMock())
    interaction.response.is_done.side_effect = lambda: (
        interaction.response.defer.await_count > 0
    )
    await service.handle(service.compiler.encoder.decode(item.custom_id), interaction)
    return interaction


def _edited(interaction):
    return interaction.edit_original_response.await_args.kwargs["view"]


async def test_lobby_prompts_follow_seats_requests_and_human_readiness(service, lobby):
    lobby.pending_requests = {i: f"Player {i}" for i in range(100, 163)}
    waiting = _public(service, lobby)
    assert _control(service, waiting, "join").label == "Request to Join"
    assert "Host approval" in _text(waiting) and "Visible" in _text(waiting)
    assert "First Move: Host" in _text(waiting)
    assert not any(route.source == "ready" for route, _ in _controls(service, waiting))
    assert [
        len(item.options)
        for route, item in _controls(service, waiting)
        if route.source == "approve"
    ] == [25, 25]
    lobby.bots.append(QueuedBot("Bot-easy-1", "easy"))
    full = _public(service, lobby)
    assert "Request to Join" not in _text(full)
    assert "Lobby full" in _text(full) and "0/1 ready" in _text(full)
    sources = {route.source for route, _ in _controls(service, full)}
    assert not sources.intersection({"join", "approve"})
    assert {"deny", "leave", "settings", "ready"} <= sources
    lobby.bots.clear()
    lobby.members.append(LobbyMember(2, "Guest"))
    lobby.ready.add(1)
    assert "1/2 ready" in _text(_public(service, lobby))
    lobby.reset_ready()
    assert service.text.get("lobby.ready_reset_notice") in _text(
        _public(service, lobby)
    )


async def test_all_installed_games_fit_and_host_tabs_come_first(service, lobby):
    for meta in service.registry.all():
        lobby.game_key = meta.key
        lobby.settings = service._default_settings(meta)
        _public(service, lobby)
        for tab in ("general", "access", "rules"):
            panel = _settings(service, lobby, tab=tab)
            first, _ = _controls(service, panel)[0]
            assert first.source == "tab" and first.payload == {"tab": "general"}
            summary = _settings(service, lobby, tab=tab, readonly=True)
            assert not _controls(service, summary)
            assert "View only" in _text(summary)
            assert "Access" not in _text(summary)


async def test_final_cards_have_distinct_titles_and_no_controls(service, lobby):
    meta = service.registry.metadata(lobby.game_key)
    for key, state in (
        ("lobby.started_title", "Started"),
        ("lobby.closed_title", "Closed"),
    ):
        card = _compile(
            service, lobby, service._build_notice_card(meta, "Details", title_key=key)
        )
        assert state in _text(card).splitlines()[0]
        assert not _controls(service, card)


async def test_access_pages_are_independent_bounded_and_private(
    service, lobby, monkeypatch
):
    lobby.game_key = "mafia"
    lobby.members.extend(LobbyMember(i, str(i)) for i in range(2, 13))
    lobby.approved.update(range(1, 1013))
    lobby.blacklist.update(range(2000, 3000))
    lobby.pending_requests[4000] = "Pending"
    names = {i: f"Name{i:04}" + "*" * 70 for i in lobby.approved | lobby.blacklist}
    lookup = AsyncMock(
        side_effect=lambda _, ids, *args, **kwargs: [(i, names[i]) for i in ids]
    )
    monkeypatch.setattr("strife.matchmaking.lobby_controls.user_name_pairs", lookup)
    first = _settings(service, lobby, tab="access", access_names=names)
    assert "Name0013" in _text(first) and "Name0023" not in _text(first)
    assert "Name0001" not in _text(first)
    page = _control(service, first, "tab", approved_page=1, blocked_page=0)
    click = await _click(service, first, page)
    click.response.defer.assert_awaited_once_with()
    second = _edited(click)
    assert "Name0023" in _text(second) and "Name0013" not in _text(second)
    page = _control(service, second, "tab", approved_page=1, blocked_page=1)
    both = _edited(await _click(service, second, page))
    assert len(list(both.walk_children())) <= 40 and len(_text(both)) < 4000
    assert "Name0023" in _text(both) and "Name2010" in _text(both)
    assert "Name2000" not in _text(both)
    for source in ("remove_blacklist", "revoke_approval"):
        options = _control(service, both, source).options
        assert len(options) == 10
        assert all(f"Name{int(o.value):04}" in _text(both) for o in options)
    unblock = _control(service, both, "remove_blacklist")
    copied = await _click(service, _public(service, lobby), unblock, values=["2010"])
    copied.edit_original_response.assert_not_awaited()
    forged = await _click(service, both, unblock, values=["2000"])
    forged.edit_original_response.assert_not_awaited()
    assert {2000, 2010} <= lobby.blacklist
    updated = _edited(await _click(service, both, unblock, values=["2010"]))
    assert 2010 not in lobby.blacklist and "Name2011" in _text(updated)
    assert "Name0023" in _text(updated) and "Name2000" not in _text(updated)
    assert all(len(call.args[1]) <= 20 for call in lookup.await_args_list)
    lookup.reset_mock()
    summary = _edited(await _click(service, second, page, actor=2))
    assert not _controls(service, summary)
    assert "Name" not in _text(summary) and "Pending" not in _text(summary)
    assert "Blocked" not in _text(summary) and "Preapproved" not in _text(summary)
    lookup.assert_not_awaited()
    replay = await _click(service, _public(service, lobby), page)
    replay.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)


def test_access_page_clamps_after_removal_or_invalid_cursor(lobby):
    lobby.approved.update(range(2, 13))
    lobby.blacklist.add(42)
    approved, blocked = access_pages(lobby, {"approved_page": 999, "blocked_page": -1})
    assert approved.ids == (12,) and blocked.ids == (42,)
    lobby.approved.remove(12)
    for cursor in (1, "1", None, [], True):
        assert access_pages(lobby, {"approved_page": cursor})[0].index == 0


@pytest.mark.parametrize("action", ["end", "reset_priv"])
async def test_signed_host_confirmation_cancel_replay_and_apply(service, lobby, action):
    lobby.members.append(LobbyMember(2, "Guest"))
    lobby.approved.add(3)
    lobby.pending_requests[4] = "Pending"
    lobby.blacklist.add(5)
    lobby.denied.add(6)
    panel = _settings(service, lobby)
    opener = _control(service, panel, action)
    prompt = _edited(await _click(service, panel, opener))
    confirm = _control(service, prompt, f"confirm_{action}")
    assert confirm.style == discord.ButtonStyle.danger
    assert service.registries.get_lobby(lobby.thread_id) is lobby and lobby.private
    back = _edited(await _click(service, prompt, _control(service, prompt, "tab")))
    assert _control(service, back, action)
    await _click(service, back, confirm)
    await _click(service, prompt, confirm, message_id=43)
    lobby.creator_id = 2
    await _click(service, prompt, confirm)
    await _click(service, prompt, confirm, actor=2)
    lobby.creator_id = 1
    lobby.starting = True
    await _click(service, prompt, confirm)
    assert service._error.await_count == 5
    assert service.registries.get_lobby(lobby.thread_id) is lobby
    assert (
        lobby.private
        and lobby.approved
        and lobby.pending_requests
        and lobby.blacklist
        and lobby.denied
    )
    lobby.starting = False
    prompt = _edited(await _click(service, back, _control(service, back, action)))
    applied = await _click(
        service, prompt, _control(service, prompt, f"confirm_{action}")
    )
    if action == "end":
        assert service.registries.get_lobby(lobby.thread_id) is None
        applied.delete_original_response.assert_awaited_once()
        service._success.assert_awaited_once_with(applied, "lobby.closed")
    else:
        assert service.registries.get_lobby(lobby.thread_id) is lobby
        assert not (
            lobby.private
            or lobby.approved
            or lobby.pending_requests
            or lobby.blacklist
            or lobby.denied
        )
        assert _control(service, _edited(applied), "priv").options[0].default


async def test_confirmation_rechecks_lobby_after_channel_check(service, lobby):
    panel = _settings(service, lobby)
    prompt = _edited(
        await _click(service, panel, _control(service, panel, "reset_priv"))
    )
    service._disable_and_report_closed = AsyncMock()

    async def close_while_waiting(*args):
        service.registries.remove_lobby(lobby.thread_id)
        return True

    service._check_lobby_channel_access.side_effect = close_while_waiting
    click = await _click(
        service, prompt, _control(service, prompt, "confirm_reset_priv")
    )
    service._disable_and_report_closed.assert_awaited_once_with(
        click, "lobby.already_dead"
    )
    assert lobby.private


async def test_slash_reset_and_end_still_apply_directly(service, lobby):
    await service.registries.reserve_user(
        lobby.creator_id, UserLocation("lobby", lobby.thread_id, lobby.guild_id)
    )
    interaction = Mock(
        spec=discord.Interaction,
        guild_id=lobby.guild_id,
        user=SimpleNamespace(id=lobby.creator_id),
    )
    interaction.response.is_done.return_value = True
    await service.reset_privacy(interaction)
    assert not lobby.private
    await service.end_lobby(interaction)
    assert service.registries.get_lobby(lobby.thread_id) is None
    assert service.registries.location_of(lobby.creator_id) is None
    interaction.edit_original_response.assert_not_awaited()
