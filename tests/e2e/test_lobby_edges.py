"""Lobby edge cases: start races, Discord/DB faults, stale controls, access."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import asyncpg
import discord
import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import (
    assert_released,
    create_lobby,
    join_lobby,
    open_settings,
    open_settings_tab,
    set_default_channel,
    wait_source,
)
from tests.harness.fake_discord import StoredChannel
from tests.harness.operator import owner_command
from tests.harness.render import (
    buttons,
    custom_id_for,
    decode_source,
    find_lobby,
    has_source,
    modal_fields,
    refresh_message,
    select_type,
    selects,
    shows_user,
    text,
    walk_components,
)
from tests.harness.users import FakeUser

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]


def _strip_bot_admin_role(harness: BotHarness) -> None:
    """Drop the bot's managed Administrator role so perms fall back to @everyone."""
    guild = harness.discord.guilds[harness.guild_id]
    for rid in list(guild.role_ids):
        role = harness.discord.roles.get(rid)
        if role is None or not role.managed or rid == guild.id:
            continue
        role.permissions = "0"
        harness.bot._connection.parse_guild_role_update(
            {"guild_id": str(guild.id), "role": role.payload()}
        )


def _add_forum_channel(harness: BotHarness, name: str = "forum") -> StoredChannel:
    fake = harness.discord
    channel = StoredChannel(
        id=fake.ids.next(),
        guild_id=harness.guild_id,
        name=name,
        type=15,
    )
    fake.channels[channel.id] = channel
    fake.guilds[harness.guild_id].channel_ids.append(channel.id)
    if harness.bot is not None:
        harness.bot._connection.parse_channel_create(channel.payload(fake))
    return channel


def _deny_view(harness: BotHarness, channel_id: int, *blocked: FakeUser) -> None:
    """Deny view_channel for *blocked* members via a CHANNEL_UPDATE overwrite."""
    fake = harness.discord
    guild = fake.guilds[harness.guild_id]
    view_bit = str(discord.Permissions(view_channel=True).value)
    overwrites: list[dict[str, Any]] = [
        {
            "id": str(guild.id),
            "type": 0,
            "allow": view_bit,
            "deny": "0",
        }
    ]
    for user in blocked:
        overwrites.append(
            {
                "id": str(user.id),
                "type": 1,
                "allow": "0",
                "deny": view_bit,
            }
        )
    payload = fake.channels[channel_id].payload(fake)
    payload["permission_overwrites"] = overwrites
    if harness.bot is not None:
        harness.bot._connection.parse_channel_update(payload)


async def _live_ttt_count(harness: BotHarness) -> int:
    return int(
        await harness.db.fetchval(
            "SELECT count(*) FROM matches "
            "WHERE game_key = 'tictactoe' AND status = 'live'"
        )
        or 0
    )


# --- create / channel / permissions -------------------------------------------------


async def test_play_in_forum_channel_is_rejected(harness: BotHarness) -> None:
    forum = _add_forum_channel(harness)
    result = await harness.alice.slash("play", game="tictactoe", channel=forum.id)
    assert harness.shows(result.text(), "errors.need_text_channel")
    assert not any(
        button.source == "join"
        for message in harness.discord.messages_in(forum.id)
        for button in buttons(message)
    )
    assert await _live_ttt_count(harness) == 0


async def test_play_missing_permissions_does_not_post_lobby(
    harness: BotHarness,
) -> None:
    _strip_bot_admin_role(harness)
    result = await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    blob = result.text()
    assert harness.shows(blob, "errors.bot_missing_permissions")
    assert harness.shows(blob, "lobby.permission_manage_threads")
    assert not any(
        button.source == "join"
        for message in harness.discord.messages_in(harness.games_channel_id)
        for button in buttons(message)
    )


async def test_play_default_channel_missing_permissions(harness: BotHarness) -> None:
    tables = harness.add_text_channel("tables")
    await set_default_channel(harness, tables.id)
    _strip_bot_admin_role(harness)
    result = await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    blob = result.text()
    assert harness.shows(blob, "errors.bot_missing_permissions_default")
    assert f"<#{tables.id}>" in blob
    assert not any(
        button.source == "join"
        for channel_id in (harness.games_channel_id, tables.id)
        for message in harness.discord.messages_in(channel_id)
        for button in buttons(message)
    )


async def test_play_default_channel_deleted_posts_in_current(
    harness: BotHarness,
) -> None:
    tables = harness.add_text_channel("tables")
    await set_default_channel(harness, tables.id)
    harness.discord.user_delete_channel(tables.id)
    await harness.settle()
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    lobby = find_lobby(harness, channel_id=harness.games_channel_id)
    assert shows_user(lobby, harness.alice)
    assert has_source(lobby, "join")


async def test_play_posts_elsewhere_when_default_channel_set(
    harness: BotHarness,
) -> None:
    tables = harness.add_text_channel("tables")
    await set_default_channel(harness, tables.id)
    result = await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    await harness.wait_for(
        lambda: any(
            button.source == "join"
            for message in harness.discord.messages_in(tables.id)
            for button in buttons(message)
        ),
        message="lobby was not posted in the default channel",
    )
    assert harness.shows(result.text(), "lobby.created_in_channel")
    assert f"<#{tables.id}>" in result.text()
    assert not any(
        button.source == "join"
        for message in harness.discord.messages_in(harness.games_channel_id)
        for button in buttons(message)
    )


async def test_play_delete_original_failure_still_posts_lobby(
    harness: BotHarness,
) -> None:
    harness.discord.fail_next(
        "DELETE",
        "/webhooks/{webhook_id}/{webhook_token}/messages/@original",
        status=404,
    )
    result = await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    lobby = find_lobby(harness)
    assert shows_user(lobby, harness.alice)
    assert has_source(lobby, "join")
    assert harness.shows(result.text(), "lobby.created_in_channel")


async def test_play_send_500_reports_failed_to_start(harness: BotHarness) -> None:
    harness.discord.fail_next("POST", "/channels/{channel_id}/messages", status=500)
    result = await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    assert harness.shows(result.text(), "errors.lobby_failed_to_start")
    assert not any(
        button.source == "join"
        for message in harness.discord.messages_in(harness.games_channel_id)
        for button in buttons(message)
    )
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    assert find_lobby(harness)


async def test_play_send_403_reports_missing_permissions(harness: BotHarness) -> None:
    harness.discord.fail_next("POST", "/channels/{channel_id}/messages", status=403)
    result = await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    blob = result.text()
    assert harness.shows(blob, "errors.bot_missing_permissions")
    assert not any(
        button.source == "join"
        for message in harness.discord.messages_in(harness.games_channel_id)
        for button in buttons(message)
    )


async def test_catalog_play_then_leave_on_mirror_closes_solo_lobby(
    harness: BotHarness,
) -> None:
    catalog = await harness.alice.slash("strife", subcommand="catalog")
    view = catalog.view()
    catalog_id = int(view["id"])
    await harness.alice.click(view, source="play")
    public = find_lobby(harness)
    assert int(public["id"]) != catalog_id
    mirror = harness.discord.get_message(catalog_id)
    assert mirror is not None
    closed = await harness.alice.click(mirror, source="leave")
    assert harness.shows(closed.text(), "lobby.closed")
    assert harness.discord.get_message(int(public["id"])) is None
    await harness.bob.slash(
        "play", game="connect_four", channel=harness.games_channel_id
    )
    assert find_lobby(harness)


# --- start races / faults -----------------------------------------------------------


async def test_thread_create_500_restores_ready_lobby(harness: BotHarness) -> None:
    lobby = await create_lobby(harness, harness.alice)
    lobby = await join_lobby(harness, lobby, harness.bob)
    await harness.alice.click(lobby, source="ready")
    harness.discord.fail_next(
        "POST",
        "/channels/{channel_id}/messages/{message_id}/threads",
        status=500,
    )
    result = await harness.bob.click(refresh_message(harness, lobby), source="ready")
    blob = result.text()
    assert harness.shows(blob, "common.error") or harness.shows(
        blob, "lobby.already_dead"
    )
    lobby = refresh_message(harness, lobby)
    assert has_source(lobby, "ready")
    assert shows_user(lobby, harness.alice)
    assert shows_user(lobby, harness.bob)
    assert await _live_ttt_count(harness) == 0


async def test_thread_create_403_and_starter_delete_failure(
    harness: BotHarness,
) -> None:
    lobby = await create_lobby(harness, harness.alice)
    lobby = await join_lobby(harness, lobby, harness.bob)
    await harness.alice.click(lobby, source="ready")
    harness.discord.fail_next(
        "POST",
        "/channels/{channel_id}/messages/{message_id}/threads",
        status=403,
    )
    harness.discord.fail_next(
        "DELETE",
        "/channels/{channel_id}/messages/{message_id}",
        status=404,
    )
    result = await harness.bob.click(refresh_message(harness, lobby), source="ready")
    blob = result.text()
    assert harness.shows(blob, "common.error") or harness.shows(
        blob, "errors.bot_missing_permissions_start"
    )
    lobby = refresh_message(harness, lobby)
    assert has_source(lobby, "ready")
    assert await _live_ttt_count(harness) == 0


async def test_start_missing_permissions_clears_ready(harness: BotHarness) -> None:
    lobby = await create_lobby(harness, harness.alice)
    lobby = await join_lobby(harness, lobby, harness.bob)
    await harness.alice.click(lobby, source="ready")
    _strip_bot_admin_role(harness)
    other = harness.add_text_channel("side")
    result = await harness.bob.slash(
        "strife", subcommand="lobby ready", channel=other.id
    )
    blob = result.text()
    assert harness.shows(blob, "errors.bot_missing_permissions_start")
    lobby = refresh_message(harness, lobby)
    assert has_source(lobby, "ready")
    assert harness.discord.newest_thread(harness.games_channel_id) is None
    assert await _live_ttt_count(harness) == 0


async def test_start_add_user_403_still_opens_match(harness: BotHarness) -> None:
    lobby = await create_lobby(harness, harness.alice)
    lobby = await join_lobby(harness, lobby, harness.bob)
    await harness.alice.click(lobby, source="ready")
    harness.discord.fail_next(
        "PUT", "/channels/{channel_id}/thread-members/{user_id}", status=403
    )
    harness.discord.fail_next(
        "PUT", "/channels/{channel_id}/thread-members/{user_id}", status=403
    )
    await harness.bob.click(refresh_message(harness, lobby), source="ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="match did not start after thread-member 403s",
    )
    thread = harness.thread_for(
        harness.games_channel_id, name_contains=harness.game_name("tictactoe")
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    seats = await harness.player_seats(row["id"])
    assert harness.alice.id in seats and harness.bob.id in seats


async def test_start_lobby_card_404_still_opens_match(harness: BotHarness) -> None:
    lobby = await create_lobby(harness, harness.alice)
    lobby = await join_lobby(harness, lobby, harness.bob)
    await harness.alice.click(lobby, source="ready")
    harness.discord.fail_next(
        "PATCH",
        "/channels/{channel_id}/messages/{message_id}",
        status=404,
    )
    await harness.bob.click(refresh_message(harness, lobby), source="ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="match did not start after lobby-card 404",
    )
    thread = harness.thread_for(
        harness.games_channel_id, name_contains=harness.game_name("tictactoe")
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"


async def test_start_db_disconnect_restores_lobby_or_cleans_match(
    harness: BotHarness,
) -> None:
    lobby = await create_lobby(harness, harness.alice)
    lobby = await join_lobby(harness, lobby, harness.bob)
    await harness.alice.click(lobby, source="ready")
    killed = await harness.terminate_bot_backends()
    assert killed >= 1, "bot pool had no connections to terminate"
    result = await harness.bob.click(refresh_message(harness, lobby), source="ready")

    async def _settled() -> bool:
        live = await _live_ttt_count(harness)
        if live:
            return True
        current = harness.discord.get_message(int(lobby["id"]))
        return current is not None and has_source(current, "ready")

    await harness.wait_for(
        _settled,
        timeout=8.0,
        message="start after db drop neither restored the lobby nor stored a match",
    )
    live = await _live_ttt_count(harness)
    if live:
        thread = harness.discord.newest_thread(harness.games_channel_id)
        assert thread is not None
        row = await harness.match_row(thread_id=thread.id)
        assert row is not None and row["status"] == "live"
        return
    blob = result.text()
    assert harness.shows(blob, "common.error") or harness.shows(
        blob, "lobby.already_dead"
    )
    current = refresh_message(harness, lobby)
    assert shows_user(current, harness.alice)
    assert shows_user(current, harness.bob)


async def test_start_aborted_when_lobby_closed_during_insert(
    harness: BotHarness,
) -> None:
    lobby = await create_lobby(harness, harness.alice)
    lobby = await join_lobby(harness, lobby, harness.bob)
    lobby_id = int(lobby["id"])
    await harness.alice.click(lobby, source="ready")
    locker = await asyncpg.connect(harness.database_url)
    try:
        await locker.execute("BEGIN")
        await locker.execute("LOCK TABLE matches IN ACCESS EXCLUSIVE MODE")
        ready_task = asyncio.create_task(
            harness.bob.click(refresh_message(harness, lobby), source="ready")
        )
        await harness.wait_for(
            lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
            timeout=15.0,
            message="game thread was not created while matches was locked",
        )
        uninstall_task = asyncio.create_task(
            owner_command(
                harness,
                "strife/uninstall tictactoe confirm",
                contains="Uninstalled",
                timeout=20.0,
            )
        )
        await harness.wait_for(
            lambda: harness.discord.get_message(lobby_id) is None,
            timeout=8.0,
            message="uninstall never discarded the starting lobby card",
        )
        await locker.execute("COMMIT")
    finally:
        await locker.close()
    await asyncio.wait_for(ready_task, timeout=20.0)
    await asyncio.wait_for(uninstall_task, timeout=15.0)
    assert await _live_ttt_count(harness) == 0
    await harness.alice.slash(
        "play", game="connect_four", channel=harness.games_channel_id
    )
    assert find_lobby(harness)


async def test_frozen_lobby_rejects_leave_while_start_is_blocked(
    harness: BotHarness,
) -> None:
    lobby = await create_lobby(harness, harness.alice)
    lobby = await join_lobby(harness, lobby, harness.bob)
    leave_id = custom_id_for(lobby, "leave")
    settings_id = custom_id_for(lobby, "settings")
    await harness.alice.click(lobby, source="ready")
    locker = await asyncpg.connect(harness.database_url)
    try:
        await locker.execute("BEGIN")
        await locker.execute("LOCK TABLE matches IN ACCESS EXCLUSIVE MODE")
        ready_task = asyncio.create_task(
            harness.bob.click(refresh_message(harness, lobby), source="ready")
        )
        await harness.wait_for(
            lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
            timeout=8.0,
            message="thread never opened while matches was locked",
        )
        leave = await harness.alice.click_custom_id(lobby, leave_id)
        assert harness.shows(leave.text(), "errors.lobby_starting")
        settings = await harness.alice.click_custom_id(lobby, settings_id)
        assert harness.shows(settings.text(), "errors.lobby_starting")
        await locker.execute("COMMIT")
    finally:
        await locker.close()
    await asyncio.wait_for(ready_task, timeout=20.0)

    async def _live() -> bool:
        return await _live_ttt_count(harness) == 1

    await harness.wait_for(
        _live, timeout=8.0, message="match did not start after unblocking insert"
    )
    thread = harness.thread_for(
        harness.games_channel_id, name_contains=harness.game_name("tictactoe")
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    seats = await harness.player_seats(row["id"])
    assert harness.alice.id in seats and harness.bob.id in seats


async def test_concurrent_ready_clicks_start_exactly_one_match(
    harness: BotHarness,
) -> None:
    lobby = await create_lobby(harness, harness.alice)
    lobby = await join_lobby(harness, lobby, harness.bob)
    await asyncio.gather(
        harness.alice.click(lobby, source="ready"),
        harness.bob.click(refresh_message(harness, lobby), source="ready"),
    )
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="concurrent ready did not start a match",
    )
    assert await _live_ttt_count(harness) == 1
    thread = harness.thread_for(
        harness.games_channel_id, name_contains=harness.game_name("tictactoe")
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    seats = await harness.player_seats(row["id"])
    assert set(seats) == {harness.alice.id, harness.bob.id}


async def test_closed_card_edit_failure_on_restart_releases_members(
    harness: BotHarness,
) -> None:
    lobby = await create_lobby(harness, harness.alice)
    await harness.bob.click(lobby, source="join")
    lobby_id = int(lobby["id"])
    harness.discord.fail_next(
        "PATCH",
        "/channels/{channel_id}/messages/{message_id}",
        status=500,
    )
    await harness.restart()
    result = await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    assert not harness.shows(result.text(), "errors.already_in_session")
    new_lobby = find_lobby(harness)
    assert int(new_lobby["id"]) != lobby_id
    await harness.bob.click(new_lobby, source="join")
    assert shows_user(refresh_message(harness, new_lobby), harness.bob)


# --- request / blacklist / kick races ----------------------------------------------


async def test_approve_versus_join_elsewhere_seats_in_exactly_one_lobby(
    harness: BotHarness,
) -> None:
    private = await create_lobby(harness, harness.alice, private=True)
    await harness.carol.click(private, source="join")
    private = refresh_message(harness, private)
    approve_id = custom_id_for(private, "approve")
    public = await create_lobby(harness, harness.dave)
    approve, joined = await asyncio.gather(
        harness.alice.click_custom_id(
            private,
            approve_id,
            component_type=3,
            values=[str(harness.carol.id)],
        ),
        harness.carol.click(public, source="join"),
    )
    private = refresh_message(harness, private)
    public = refresh_message(harness, public)
    in_private = shows_user(private, harness.carol)
    in_public = shows_user(public, harness.carol)
    assert in_private != in_public, (
        text(private),
        text(public),
        approve.text(),
        joined.text(),
    )
    busy = approve.text() + "\n" + joined.text()
    if in_public:
        assert (
            harness.shows(busy, "errors.request_target_busy")
            or harness.shows(busy, "errors.already_in_session")
            or harness.shows(busy, "errors.no_pending_request")
        )


async def test_approve_versus_blacklist_never_leaves_target_seated(
    harness: BotHarness,
) -> None:
    private = await create_lobby(harness, harness.alice, "liars_dice", private=True)
    await harness.carol.click(private, source="join")
    private = refresh_message(harness, private)
    approve_id = custom_id_for(private, "approve")
    access = await open_settings(harness.alice, private)
    access = await open_settings_tab(harness.alice, access, "access")
    ban_id = custom_id_for(access, "add_blacklist")
    await asyncio.gather(
        harness.alice.click_custom_id(
            private,
            approve_id,
            component_type=3,
            values=[str(harness.carol.id)],
        ),
        harness.alice.click_custom_id(
            access,
            ban_id,
            component_type=select_type(access, "add_blacklist"),
            values=[str(harness.carol.id)],
        ),
    )
    private = refresh_message(harness, private)
    assert not shows_user(private, harness.carol)
    blocked = await harness.carol.click(private, source="join")
    blob = blocked.text()
    assert harness.shows(blob, "errors.blacklisted") or harness.shows(
        blob, "errors.request_denied"
    )


async def test_stale_approve_after_withdraw(harness: BotHarness) -> None:
    private = await create_lobby(harness, harness.alice, private=True)
    await harness.carol.click(private, source="join")
    private = refresh_message(harness, private)
    approve_id = custom_id_for(private, "approve")
    withdrawn = await harness.carol.click(private, source="leave")
    assert harness.shows(withdrawn.text(), "lobby.request_withdrawn")
    stale = await harness.alice.click_custom_id(
        refresh_message(harness, private),
        approve_id,
        component_type=3,
        values=[str(harness.carol.id)],
    )
    assert harness.shows(stale.text(), "errors.no_pending_request")
    private = refresh_message(harness, private)
    assert not shows_user(private, harness.carol)


async def test_stale_kick_after_target_left(harness: BotHarness) -> None:
    lobby = await create_lobby(harness, harness.alice)
    lobby = await join_lobby(harness, lobby, harness.bob)
    access = await open_settings(harness.alice, lobby)
    access = await open_settings_tab(harness.alice, access, "access")
    kick_id = custom_id_for(access, "kick")
    await harness.bob.click(refresh_message(harness, lobby), source="leave")
    stale = await harness.alice.click_custom_id(
        access,
        kick_id,
        component_type=3,
        values=[str(harness.bob.id)],
    )
    assert harness.shows(stale.text(), "errors.kick_target_not_seated")
    lobby = refresh_message(harness, lobby)
    assert not shows_user(lobby, harness.bob)
    assert has_source(lobby, "join")


async def test_kick_from_access_tab_syncs_card_and_settings(
    harness: BotHarness,
) -> None:
    lobby = await create_lobby(harness, harness.alice, "liars_dice")
    lobby = await join_lobby(harness, lobby, harness.bob, harness.carol)
    alice_view = await open_settings(harness.alice, lobby)
    alice_view = await open_settings_tab(harness.alice, alice_view, "access")
    bob_view = await open_settings(harness.bob, lobby)
    assert harness.shows(text(bob_view), "lobby.settings_readonly_hint")
    kicked = await harness.alice.select(
        alice_view, [str(harness.carol.id)], source="kick"
    )
    assert harness.shows(kicked.text(), "lobby.player_kicked")
    lobby = refresh_message(harness, lobby)
    assert not shows_user(lobby, harness.carol)
    assert shows_user(lobby, harness.bob)
    alice_view = refresh_message(harness, alice_view)
    kick_sel = next((sel for sel in selects(alice_view) if sel.source == "kick"), None)
    if kick_sel is not None:
        assert str(harness.carol.id) not in {value for _, value in kick_sel.options}
    bob_again = await open_settings(harness.bob, lobby)
    assert harness.shows(text(bob_again), "lobby.settings_readonly_hint")
    assert not shows_user(refresh_message(harness, lobby), harness.carol)


async def test_empty_select_values_are_noops(harness: BotHarness) -> None:
    lobby = await create_lobby(harness, harness.alice, "liars_dice")
    lobby = await join_lobby(harness, lobby, harness.bob)
    view = await open_settings(harness.alice, lobby)
    priv_id = custom_id_for(view, "priv")
    await harness.alice.click_custom_id(view, priv_id, component_type=3, values=[])
    lobby = refresh_message(harness, lobby)
    assert not harness.shows(text(lobby), "lobby.private_indicator")

    view = await open_settings(harness.alice, lobby)
    bot_id = custom_id_for(view, "bot_add")
    await harness.alice.click_custom_id(view, bot_id, component_type=3, values=[])
    lobby = refresh_message(harness, lobby)
    assert "Bot-" not in text(lobby)

    access = await open_settings_tab(
        harness.alice, await open_settings(harness.alice, lobby), "access"
    )
    kick_id = custom_id_for(access, "kick")
    await harness.alice.click_custom_id(access, kick_id, component_type=3, values=[])
    lobby = refresh_message(harness, lobby)
    assert shows_user(lobby, harness.bob)

    private = await create_lobby(harness, harness.dave, private=True)
    await harness.eve.click(private, source="join")
    private = refresh_message(harness, private)
    approve_id = custom_id_for(private, "approve")
    await harness.dave.click_custom_id(private, approve_id, component_type=3, values=[])
    private = refresh_message(harness, private)
    assert not shows_user(private, harness.eve)
    assert any(sel.source == "approve" for sel in selects(private))


async def test_invalid_bot_add_remove_values(harness: BotHarness) -> None:
    lobby = await create_lobby(harness, harness.alice)
    view = await open_settings(harness.alice, lobby)
    bot_id = custom_id_for(view, "bot_add")
    bad = await harness.alice.click_custom_id(
        view, bot_id, component_type=3, values=["legendary"]
    )
    assert harness.shows(bad.text(), "common.error")
    lobby = refresh_message(harness, lobby)
    assert "Bot-" not in text(lobby)

    await harness.alice.select(
        await open_settings(harness.alice, lobby), ["easy"], source="bot_add"
    )
    lobby = refresh_message(harness, lobby)
    assert "Bot-easy-1" in text(lobby)
    view = await open_settings(harness.alice, lobby)
    remove_id = custom_id_for(view, "bot_remove")
    missing = await harness.alice.click_custom_id(
        view, remove_id, component_type=3, values=["Bot-missing-1"]
    )
    assert harness.shows(missing.text(), "common.error")
    lobby = refresh_message(harness, lobby)
    assert "Bot-easy-1" in text(lobby)
    view = await open_settings(harness.alice, lobby)
    assert not any(sel.source == "bot_add" for sel in selects(view))
    stale = await harness.alice.click_custom_id(
        view, bot_id, component_type=3, values=["easy"]
    )
    assert harness.shows(stale.text(), "errors.lobby_full_creator")
    lobby = refresh_message(harness, lobby)
    assert text(lobby).count("Bot-easy") == 1


# --- stale / dead / access ----------------------------------------------------------


async def _scratch_view(user: FakeUser) -> dict[str, Any]:
    result = await user.slash("strife", subcommand="catalog")
    return result.view()


async def test_stale_join_after_end_reports_dead_and_disables(
    harness: BotHarness,
) -> None:
    lobby = await create_lobby(harness, harness.alice)
    join_id = custom_id_for(lobby, "join")
    ended = await harness.alice.slash(
        "strife", subcommand="lobby end", channel=harness.games_channel_id
    )
    assert harness.shows(ended.text(), "lobby.closed")
    scratch = await _scratch_view(harness.bob)
    stale = await harness.bob.click_custom_id(scratch, join_id)
    assert harness.shows(stale.text(), "lobby.already_dead")
    await harness.bob.slash("play", game="tictactoe", channel=harness.games_channel_id)
    assert find_lobby(harness)


async def test_int_modal_after_ownership_transfer_is_creator_only(
    harness: BotHarness,
) -> None:
    lobby = await create_lobby(harness, harness.alice, "chess")
    lobby = await join_lobby(harness, lobby, harness.bob)
    view = await open_settings(harness.alice, lobby)
    view = await open_settings_tab(harness.alice, view, "rules")
    modal_btn = next(b for b in buttons(view) if b.source == "opt_modal")
    opened = await harness.alice.click(view, custom_id=modal_btn.custom_id)
    assert opened.modal
    await harness.alice.click(refresh_message(harness, lobby), source="leave")
    lobby = refresh_message(harness, lobby)
    assert shows_user(lobby, harness.bob)
    assert not shows_user(lobby, harness.alice)
    result = await harness.alice.submit_modal(
        opened, **modal_fields(opened.modal, "8")
    )
    assert harness.shows(result.text(), "lobby.creator_only")
    lobby = refresh_message(harness, lobby)
    assert "Clock (minutes): 8" not in text(lobby)
    assert "Clock (minutes): 0" in text(lobby)


async def test_int_modal_rejected_while_match_is_starting(
    harness: BotHarness,
) -> None:
    lobby = await create_lobby(harness, harness.alice, "chess")
    lobby = await join_lobby(harness, lobby, harness.bob)
    view = await open_settings(harness.alice, lobby)
    view = await open_settings_tab(harness.alice, view, "rules")
    modal_btn = next(b for b in buttons(view) if b.source == "opt_modal")
    opened = await harness.alice.click(view, custom_id=modal_btn.custom_id)
    assert opened.modal
    await harness.alice.click(refresh_message(harness, lobby), source="ready")
    locker = await asyncpg.connect(harness.database_url)
    try:
        await locker.execute("BEGIN")
        await locker.execute("LOCK TABLE matches IN ACCESS EXCLUSIVE MODE")
        ready_task = asyncio.create_task(
            harness.bob.click(refresh_message(harness, lobby), source="ready")
        )
        await harness.wait_for(
            lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
            timeout=8.0,
            message="chess thread never opened while matches was locked",
        )
        modal = await harness.alice.submit_modal(
            opened, **modal_fields(opened.modal, "7")
        )
        assert harness.shows(modal.text(), "errors.lobby_starting")
        await locker.execute("COMMIT")
    finally:
        await locker.close()
    await asyncio.wait_for(ready_task, timeout=20.0)
    row = await harness.match_row(
        thread_id=harness.thread_for(
            harness.games_channel_id, name_contains=harness.game_name("chess")
        ).id
    )
    assert row is not None and row["status"] == "live"
    settings = row["settings"]
    if isinstance(settings, str):
        settings = json.loads(settings)
    assert int(settings.get("clock_minutes") or 0) != 7


async def test_settings_option_change_syncs_public_card_for_other_viewer(
    harness: BotHarness,
) -> None:
    lobby = await create_lobby(harness, harness.alice)
    lobby = await join_lobby(harness, lobby, harness.bob)
    bob_view = await open_settings(harness.bob, lobby)
    assert harness.shows(text(bob_view), "lobby.settings_readonly_hint")
    alice_view = await open_settings(harness.alice, lobby)
    alice_view = await open_settings_tab(harness.alice, alice_view, "rules")
    await harness.alice.select(alice_view, ["random"], source="opt")
    lobby = refresh_message(harness, lobby)
    assert "Random" in text(lobby)
    assert "First Move: Host" in text(bob_view)
    bob_again = await open_settings(harness.bob, lobby)
    assert harness.shows(text(bob_again), "lobby.settings_readonly_hint")
    assert "First Move: Random" in text(bob_again)
    assert "First Move: Host" not in text(bob_again)
    assert not buttons(bob_again) and not selects(bob_again)
    # Only the host has a select; its default must agree with the member summary.
    alice_view = refresh_message(harness, alice_view)
    default_value = None
    for component in walk_components(alice_view.get("components") or []):
        if decode_source(component.get("custom_id")) != "opt":
            continue
        for option in component.get("options") or []:
            if option.get("default"):
                default_value = str(option.get("value") or "")
                break
    assert default_value == "random"


async def test_leaving_the_guild_releases_the_lobby_seat(harness: BotHarness) -> None:
    lobby = await create_lobby(harness, harness.alice)
    lobby = await join_lobby(harness, lobby, harness.bob)
    other = await harness.add_guild("Elsewhere", users=[harness.alice])
    harness.discord.member_leave(harness.guild_id, harness.alice.id)
    await assert_released(harness, harness.alice)
    lobby = refresh_message(harness, lobby)
    assert not shows_user(lobby, harness.alice)
    assert shows_user(lobby, harness.bob)
    await harness.alice.slash(
        "play", game="connect_four", channel=other.games_channel_id
    )
    elsewhere = find_lobby(harness, channel_id=other.games_channel_id)
    assert shows_user(elsewhere, harness.alice)
    closed = await harness.bob.slash(
        "strife", subcommand="lobby end", channel=harness.games_channel_id
    )
    assert harness.shows(closed.text(), "lobby.closed")
    await assert_released(harness, harness.bob)


async def test_creator_leaving_the_guild_starts_a_ready_lobby_like_leave(
    harness: BotHarness,
) -> None:
    lobby = await create_lobby(harness, harness.alice, "liars_dice")
    lobby = await join_lobby(harness, lobby, harness.bob, harness.carol)
    await harness.bob.click(refresh_message(harness, lobby), source="ready")
    await harness.carol.click(refresh_message(harness, lobby), source="ready")
    harness.discord.member_leave(harness.guild_id, harness.alice.id)
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="the unready creator leaving the guild did not autostart",
    )
    thread = harness.thread_for(harness.games_channel_id, name_contains="Liar")
    # No click awaits this start: the gateway event's handler is still
    # launching after the thread opens, so wait for the board like a player.
    await wait_source(harness, thread.id, "bid")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    seats = await harness.player_seats(row["id"])
    assert harness.bob.id in seats and harness.carol.id in seats
    assert harness.alice.id not in seats
    await assert_released(harness, harness.alice)


async def test_member_left_guild_cannot_join(harness: BotHarness) -> None:
    lobby = await create_lobby(harness, harness.alice)
    join_id = custom_id_for(lobby, "join")
    other = await harness.add_guild("Elsewhere", users=[harness.carol])
    harness.discord.member_leave(harness.guild_id, harness.carol.id)
    await harness.settle()
    scratch = await harness.carol.slash(
        "strife", subcommand="catalog", channel=other.games_channel_id
    )
    result = await harness.carol.click_custom_id(
        scratch.view(), join_id, channel_id=other.games_channel_id
    )
    assert harness.shows(result.text(), "errors.lobby_no_server_access")
    lobby = refresh_message(harness, lobby)
    assert not shows_user(lobby, harness.carol)


async def test_no_channel_access_blocks_join_and_approve_target(
    harness: BotHarness,
) -> None:
    private = await create_lobby(harness, harness.alice, private=True)
    requested = await harness.carol.click(private, source="join")
    assert harness.shows(requested.text(), "lobby.request_sent")
    _deny_view(harness, harness.games_channel_id, harness.carol)
    await harness.settle()
    blocked_again = await harness.carol.click(
        refresh_message(harness, private), source="join"
    )
    blob = blocked_again.text()
    assert harness.shows(blob, "errors.lobby_no_channel_access")
    approve = await harness.alice.select(
        refresh_message(harness, private),
        [str(harness.carol.id)],
        source="approve",
    )
    approve_blob = approve.text()
    assert harness.shows(approve_blob, "errors.lobby_target_no_channel_access")
    private = refresh_message(harness, private)
    assert not shows_user(private, harness.carol)


async def test_preapprove_left_guild_user_uses_fallback_name(
    harness: BotHarness,
) -> None:
    lobby = await create_lobby(harness, harness.alice, private=True)
    harness.discord.member_leave(harness.guild_id, harness.eve.id)
    await harness.settle()
    result = await harness.alice.slash(
        "strife",
        subcommand="lobby preapprove",
        user=str(harness.eve.id),
        channel=harness.games_channel_id,
    )
    blob = result.text()
    assert harness.shows(blob, "lobby.player_preapproved")
    assert str(harness.eve.id) in blob or harness.eve.name in blob
    access = await open_settings(harness.alice, lobby)
    access = await open_settings_tab(harness.alice, access, "access")
    assert any(sel.source == "revoke_approval" for sel in selects(access)) or str(
        harness.eve.id
    ) in text(access)


async def test_pending_request_card_refresh_failure_still_prunes(
    harness: BotHarness,
) -> None:
    private = await create_lobby(harness, harness.alice, private=True)
    await harness.carol.click(private, source="join")
    private = refresh_message(harness, private)
    assert any(sel.source == "approve" for sel in selects(private))
    harness.discord.fail_next(
        "PATCH",
        "/channels/{channel_id}/messages/{message_id}",
        status=500,
    )
    await harness.carol.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    await harness.wait_for(
        lambda: any(
            shows_user(message, harness.carol)
            and any(button.source == "join" for button in buttons(message))
            for message in harness.discord.messages_in(harness.games_channel_id)
        ),
        message="carol never posted her own lobby after the pending request was pruned",
    )
    stale = await harness.alice.slash(
        "strife",
        subcommand="lobby approve",
        user=str(harness.carol.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(stale.text(), "errors.no_pending_request")
    carol_lobby = next(
        message
        for message in harness.discord.messages_in(harness.games_channel_id)
        if shows_user(message, harness.carol)
        and any(button.source == "join" for button in buttons(message))
    )
    assert shows_user(carol_lobby, harness.carol)


async def test_forged_int_option_non_integer_is_rejected(
    harness: BotHarness,
) -> None:
    lobby = await create_lobby(harness, harness.alice, "liars_dice")
    view = await open_settings(harness.alice, lobby)
    view = await open_settings_tab(harness.alice, view, "rules")
    int_sel = next(
        sel
        for sel in selects(view)
        if sel.source == "opt" and "3" in {value for _, value in sel.options}
    )
    assert int_sel.custom_id
    bad = await harness.alice.click_custom_id(
        view, int_sel.custom_id, component_type=3, values=["nope"]
    )
    assert harness.shows(bad.text(), "common.error")
    lobby = refresh_message(harness, lobby)
    assert "nope" not in text(lobby)


async def test_preapprove_empty_values_and_self_from_settings(
    harness: BotHarness,
) -> None:
    lobby = await create_lobby(harness, harness.alice, private=True)
    access = await open_settings(harness.alice, lobby)
    access = await open_settings_tab(harness.alice, access, "access")
    pre_id = custom_id_for(access, "preapprove")
    ctype = select_type(access, "preapprove")
    await harness.alice.click_custom_id(access, pre_id, component_type=ctype, values=[])
    access = refresh_message(harness, access)
    revoke = next(
        (sel for sel in selects(access) if sel.source == "revoke_approval"), None
    )
    if revoke is not None:
        assert not revoke.options
    # The empty submission redrew the panel with fresh signed controls.
    self_pre = await harness.alice.select(
        access, [str(harness.alice.id)], source="preapprove"
    )
    assert harness.shows(self_pre.text(), "common.error")
    banned = await harness.alice.slash(
        "strife",
        subcommand="lobby blacklist-add",
        user=harness.carol,
        channel=harness.games_channel_id,
    )
    assert harness.shows(banned.text(), "lobby.blacklist_added")
    access = await open_settings(harness.alice, refresh_message(harness, lobby))
    access = await open_settings_tab(harness.alice, access, "access")
    pre_id = custom_id_for(access, "preapprove")
    blocked = await harness.alice.click_custom_id(
        access,
        pre_id,
        component_type=select_type(access, "preapprove"),
        values=[str(harness.carol.id)],
    )
    assert harness.shows(blocked.text(), "errors.blacklisted")


async def test_invalid_yaml_overrides_fall_back_to_defaults(boot) -> None:
    harness = await boot(
        games={
            "tictactoe": {"settings_overrides": {"first_move": True}},
            "liars_dice": {
                "settings_overrides": {
                    "dice_count": True,
                    "wild_ones": "maybe",
                }
            },
            "chess": {"settings_overrides": {"clock_minutes": "nope"}},
        }
    )
    ttt = await create_lobby(harness, harness.alice)
    ttt_blob = text(ttt)
    assert "First Move: Random" in ttt_blob
    await harness.alice.slash(
        "strife", subcommand="lobby end", channel=harness.games_channel_id
    )
    dice = await create_lobby(harness, harness.dave, "liars_dice")
    blob = text(dice)
    assert "Dice Count: 5" in blob
    assert harness.t("lobby.on_label") in blob
    await harness.dave.slash(
        "strife", subcommand="lobby end", channel=harness.games_channel_id
    )
    chess = await create_lobby(harness, harness.carol, "chess")
    assert "Clock (minutes): 0" in text(chess)


async def test_message_deleted_while_starting_does_not_cancel_launch(
    harness: BotHarness,
) -> None:
    lobby = await create_lobby(harness, harness.alice)
    lobby = await join_lobby(harness, lobby, harness.bob)
    lobby_id = int(lobby["id"])
    await harness.alice.click(lobby, source="ready")
    locker = await asyncpg.connect(harness.database_url)
    try:
        await locker.execute("BEGIN")
        await locker.execute("LOCK TABLE matches IN ACCESS EXCLUSIVE MODE")
        ready_task = asyncio.create_task(
            harness.bob.click(refresh_message(harness, lobby), source="ready")
        )
        await harness.wait_for(
            lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
            timeout=8.0,
            message="thread never opened while matches was locked",
        )
        harness.discord.user_delete_message(lobby_id)
        await harness.settle()
        await locker.execute("COMMIT")
    finally:
        await locker.close()
    await asyncio.wait_for(ready_task, timeout=20.0)

    async def _live() -> bool:
        return await _live_ttt_count(harness) == 1

    await harness.wait_for(
        _live, timeout=8.0, message="start did not persist after card delete"
    )
    thread = harness.thread_for(
        harness.games_channel_id, name_contains=harness.game_name("tictactoe")
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    busy = await harness.alice.slash(
        "play", game="connect_four", channel=harness.games_channel_id
    )
    assert harness.shows(busy.text(), "errors.already_in_session")


def _extra_members(harness: BotHarness, names: list[str]) -> list[FakeUser]:
    users: list[FakeUser] = []
    for name in names:
        user_id = harness.discord.ids.next()
        harness.discord.add_user(user_id, name)
        harness.discord.add_member(harness.guild_id, user_id)
        users.append(FakeUser(harness, user_id, name, harness.guild_id))
    return users


@pytest.mark.timeout(120)
async def test_join_request_menus_list_every_requester(harness: BotHarness) -> None:
    requesters = _extra_members(
        harness, [f"rq{i:02d}" for i in range(25)] + ["ZzPendingTarget"]
    )
    lobby = await create_lobby(harness, harness.alice, private=True)
    for user in requesters:
        await user.click(refresh_message(harness, lobby), source="join")
    lobby = refresh_message(harness, lobby)
    assert harness.shows(text(lobby), "lobby.join_requests_title", count=26)
    approve_menus = [sel for sel in selects(lobby) if sel.source == "approve"]
    deny_menus = [sel for sel in selects(lobby) if sel.source == "deny"]
    assert approve_menus and deny_menus
    for menu in approve_menus + deny_menus:
        assert len(menu.options) <= 25
    wanted = {str(user.id) for user in requesters}
    assert {value for menu in approve_menus for _, value in menu.options} == wanted
    assert {value for menu in deny_menus for _, value in menu.options} == wanted
    assert any(
        value == str(requesters[-1].id) for _, value in approve_menus[0].options
    )

    oldest = requesters[0]
    page = next(
        menu
        for menu in approve_menus
        if any(value == str(oldest.id) for _, value in menu.options)
    )
    await harness.alice.select(lobby, [str(oldest.id)], custom_id=page.custom_id)
    lobby = refresh_message(harness, lobby)
    assert shows_user(lobby, oldest)
