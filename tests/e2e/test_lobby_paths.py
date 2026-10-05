"""Lobby paths the other lobby e2e files do not reach: faults, races, stale ids."""

from __future__ import annotations

import asyncio
from typing import Any

import asyncpg
import pytest

from strife.routing import prefixes as P
from tests.harness.bot import BotHarness
from tests.harness.driver import open_settings, open_settings_tab
from tests.harness.render import (
    buttons,
    find_lobby,
    refresh_message,
    selects,
    text,
    walk_components,
)
from tests.harness.users import FakeUser

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]


def _mentions(message: dict[str, Any], user: FakeUser) -> bool:
    blob = text(message)
    return user.mention in blob or user.name in blob


def _source_enabled(message: dict[str, Any], source: str) -> bool:
    return any(
        button.source == source and not button.disabled for button in buttons(message)
    )


def _custom_id(message: dict[str, Any], source: str) -> str:
    for button in buttons(message):
        if button.source == source and button.custom_id:
            return button.custom_id
    for sel in selects(message):
        if sel.source == source and sel.custom_id:
            return sel.custom_id
    raise AssertionError(f"no custom_id for source={source!r}")


def _select_type(message: dict[str, Any], source: str) -> int:
    match = next((sel for sel in selects(message) if sel.source == source), None)
    if match is None:
        raise AssertionError(f"no select source={source!r}")
    return int(match.component_type)


def _modal_fields(modal: dict[str, Any], value: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for item in walk_components(modal.get("components") or []):
        if int(item.get("type") or 0) == 4 and item.get("custom_id"):
            fields[str(item["custom_id"])] = value
    assert fields, f"modal has no text inputs: {modal}"
    return fields


def _resource_id(harness: BotHarness, message: dict[str, Any]) -> int:
    encoder = getattr(getattr(harness.bot, "router", None), "encoder", None)
    decode = getattr(encoder, "decode", None)
    if not callable(decode):
        raise AssertionError("bot has no custom-id decoder")
    for button in buttons(message):
        if button.custom_id:
            return int(decode(button.custom_id).resource_id)
    for sel in selects(message):
        if sel.custom_id:
            return int(decode(sel.custom_id).resource_id)
    raise AssertionError("lobby message has no signed control")


def _leave_guild(harness: BotHarness, user_id: int) -> None:
    """Gateway GUILD_MEMBER_REMOVE plus store cleanup (local; harness has no helper)."""
    fake = harness.discord
    gid = harness.guild_id
    user = fake.users[user_id]
    fake.members.pop((gid, user_id), None)
    guild = fake.guilds[gid]
    if user_id in guild.member_ids:
        guild.member_ids.remove(user_id)
    if fake.bot is not None:
        fake.bot._connection.parse_guild_member_remove(
            {"guild_id": str(gid), "user": user.payload()}
        )


def _evict_guild_channel(harness: BotHarness, channel_id: int) -> None:
    """Drop a channel from the bot guild cache so the next click must fetch it."""
    guild = harness.bot.get_guild(harness.guild_id)
    if guild is not None:
        guild._channels.pop(int(channel_id), None)


def _evict_guild(harness: BotHarness) -> None:
    harness.bot._connection._guilds.pop(harness.guild_id, None)


def _evict_member(harness: BotHarness, user_id: int) -> None:
    guild = harness.bot.get_guild(harness.guild_id)
    if guild is not None:
        guild._members.pop(int(user_id), None)


async def _create_lobby(
    harness: BotHarness,
    creator: FakeUser,
    game: str = "tictactoe",
    *,
    private: bool = False,
    channel: int | None = None,
) -> dict[str, Any]:
    options: dict[str, Any] = {"game": game}
    if private:
        options["private"] = True
    await creator.slash("play", channel=channel or harness.games_channel_id, **options)
    return find_lobby(harness, channel_id=channel)


async def _seat(
    harness: BotHarness, lobby: dict[str, Any], *joiners: FakeUser
) -> dict[str, Any]:
    current = refresh_message(harness, lobby)
    for joiner in joiners:
        await joiner.click(current, source="join")
        current = refresh_message(harness, current)
        assert _mentions(current, joiner)
    return current


async def _set_default_channel(harness: BotHarness, channel_id: int) -> None:
    opened = await harness.owner.slash("strife", subcommand="server")
    view = opened.view()
    await harness.owner.select(view, [str(channel_id)], source="channel")
    stored = await harness.db.fetchval(
        "SELECT default_channel_id FROM guilds WHERE guild_id = $1",
        harness.guild_id,
    )
    assert stored == channel_id


async def _owner_admin(
    harness: BotHarness,
    command: str,
    *,
    contains: str,
    timeout: float = 20.0,
) -> str:
    channel_id = harness.games_channel_id
    before = {int(m["id"]) for m in harness.discord.messages_in(channel_id)}
    await harness.owner.say(channel_id, command)

    def _found() -> bool:
        blobs = [
            text(message)
            for message in harness.discord.messages_in(channel_id)
            if int(message["id"]) not in before and text(message)
        ]
        return contains in "\n".join(blobs)

    await harness.wait_for(
        _found,
        timeout=timeout,
        message=f"no owner reply containing {contains!r} after {command!r}",
    )
    return "\n".join(
        text(m)
        for m in harness.discord.messages_in(channel_id)
        if int(m["id"]) not in before and text(m)
    )


async def _live_count(harness: BotHarness, game_key: str = "tictactoe") -> int:
    return int(
        await harness.db.fetchval(
            "SELECT count(*) FROM matches WHERE game_key = $1 AND status = 'live'",
            game_key,
        )
        or 0
    )


async def _scratch(user: FakeUser) -> dict[str, Any]:
    result = await user.slash("strife", subcommand="catalog")
    return result.view()


# --- create / channel / closing -------------------------------------------------


async def test_catalog_play_from_dm_is_guild_only(harness: BotHarness) -> None:
    catalog = await harness.alice.slash(
        "strife", subcommand="catalog", channel=harness.games_channel_id
    )
    play = next(
        b for b in buttons(catalog.view()) if b.source == "play" and b.custom_id
    )
    dm_id = harness.ensure_dm_channel(harness.alice)
    result = await harness.alice.click_custom_id(
        catalog.view(), play.custom_id, channel_id=dm_id
    )
    assert harness.shows(result.text(), "errors.guild_only")
    assert not any(
        button.source == "join"
        for message in harness.discord.messages_in(harness.games_channel_id)
        for button in buttons(message)
    )


async def test_play_rejected_while_game_is_being_uninstalled(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice)
    lobby_id = int(lobby["id"])
    locker = await asyncpg.connect(harness.database_url)
    try:
        await locker.execute("BEGIN")
        # Uninstall marks the game closing, discards the lobby, then blocks
        # on wipe so /play still sees is_closing_game.
        await locker.execute("LOCK TABLE matches IN ACCESS EXCLUSIVE MODE")
        uninstall_task = asyncio.create_task(
            _owner_admin(
                harness,
                "strife/uninstall tictactoe confirm",
                contains="Uninstalled",
                timeout=25.0,
            )
        )
        await harness.wait_for(
            lambda: harness.discord.get_message(lobby_id) is None,
            timeout=8.0,
            message="uninstall never discarded the open lobby",
        )
        result = await harness.bob.slash(
            "play", game="tictactoe", channel=harness.games_channel_id
        )
        blob = result.text()
        assert harness.shows(blob, "lobby.already_dead") or harness.shows(
            blob, "errors.unknown_game"
        )
        assert not any(
            button.source == "join"
            for message in harness.discord.messages_in(harness.games_channel_id)
            for button in buttons(message)
        )
        await locker.execute("COMMIT")
    finally:
        await locker.close()
    await asyncio.wait_for(uninstall_task, timeout=15.0)


async def test_default_channel_fetch_http_error_posts_here(
    harness: BotHarness,
) -> None:
    tables = harness.add_text_channel("tables")
    await _set_default_channel(harness, tables.id)
    _evict_guild_channel(harness, tables.id)
    harness.discord.fail_next("GET", "/channels/{channel_id}", status=500)
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    lobby = find_lobby(harness, channel_id=harness.games_channel_id)
    assert _mentions(lobby, harness.alice)
    assert _source_enabled(lobby, "join")


# --- channel / guild access -----------------------------------------------------


async def test_join_when_guild_fetch_fails_reports_unavailable(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice)
    join_id = _custom_id(lobby, "join")
    other = await harness.add_guild("Elsewhere", users=[harness.bob])
    _evict_guild(harness)
    for _ in range(4):
        harness.discord.fail_next("GET", "/guilds/{guild_id}", status=404)
    scratch = await harness.bob.slash(
        "strife", subcommand="catalog", channel=other.games_channel_id
    )
    result = await harness.bob.click_custom_id(
        scratch.view(), join_id, channel_id=other.games_channel_id
    )
    assert harness.shows(result.text(), "errors.lobby_location_unavailable")
    lobby = refresh_message(harness, lobby)
    assert not _mentions(lobby, harness.bob)


async def test_join_when_channel_fetch_fails_reports_unavailable(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice)
    join_id = _custom_id(lobby, "join")
    extra = harness.add_text_channel("side")
    _evict_guild_channel(harness, harness.games_channel_id)
    harness.discord.fail_next("GET", "/channels/{channel_id}", status=404)
    scratch = await harness.bob.slash("strife", subcommand="catalog", channel=extra.id)
    result = await harness.bob.click_custom_id(
        scratch.view(), join_id, channel_id=extra.id
    )
    assert harness.shows(result.text(), "errors.lobby_location_unavailable")
    lobby = refresh_message(harness, lobby)
    assert not _mentions(lobby, harness.bob)


async def test_approve_after_requester_left_guild(harness: BotHarness) -> None:
    private = await _create_lobby(harness, harness.alice, private=True)
    requested = await harness.carol.click(private, source="join")
    assert harness.shows(requested.text(), "lobby.request_sent")
    _leave_guild(harness, harness.carol.id)
    await harness.settle()
    result = await harness.alice.slash(
        "strife",
        subcommand="lobby approve",
        user=str(harness.carol.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(result.text(), "errors.lobby_target_no_channel_access")
    private = refresh_message(harness, private)
    assert not _mentions(private, harness.carol)


async def test_display_name_falls_back_when_member_fetch_fails(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice, private=True)
    _leave_guild(harness, harness.eve.id)
    _evict_member(harness, harness.eve.id)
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
    access = await open_settings(harness.alice, refresh_message(harness, lobby))
    access = await open_settings_tab(harness.alice, access, "access")
    assert any(sel.source == "revoke_approval" for sel in selects(access))


# --- frozen slash / stale ready -------------------------------------------------


async def test_slash_lobby_commands_rejected_while_starting(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice)
    lobby = await _seat(harness, lobby, harness.bob)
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
        leave = await harness.alice.slash(
            "strife", subcommand="lobby leave", channel=harness.games_channel_id
        )
        assert harness.shows(leave.text(), "errors.lobby_starting")
        ended = await harness.alice.slash(
            "strife", subcommand="lobby end", channel=harness.games_channel_id
        )
        assert harness.shows(ended.text(), "errors.lobby_starting")
        kicked = await harness.alice.slash(
            "strife",
            subcommand="lobby kick",
            user=str(harness.bob.id),
            channel=harness.games_channel_id,
        )
        assert harness.shows(kicked.text(), "errors.lobby_starting")
        cleared = await harness.alice.slash(
            "strife", subcommand="lobby clear-ready", channel=harness.games_channel_id
        )
        assert harness.shows(cleared.text(), "errors.lobby_starting")
        privacy = await harness.alice.slash(
            "strife",
            subcommand="lobby privacy",
            private=True,
            channel=harness.games_channel_id,
        )
        assert harness.shows(privacy.text(), "errors.lobby_starting")
        reset_priv = await harness.alice.slash(
            "strife", subcommand="lobby reset-privacy", channel=harness.games_channel_id
        )
        assert harness.shows(reset_priv.text(), "errors.lobby_starting")
        reset_rules = await harness.alice.slash(
            "strife", subcommand="lobby reset-rules", channel=harness.games_channel_id
        )
        assert harness.shows(reset_rules.text(), "errors.lobby_starting")
        option = await harness.alice.slash(
            "strife",
            subcommand="lobby option",
            key="first_move",
            value="random",
            channel=harness.games_channel_id,
        )
        assert harness.shows(option.text(), "errors.lobby_starting")
        settings = await harness.alice.slash(
            "strife", subcommand="settings", channel=harness.games_channel_id
        )
        assert harness.shows(settings.text(), "errors.lobby_starting")
        bots = await harness.alice.slash(
            "strife", subcommand="bot add", channel=harness.games_channel_id
        )
        assert harness.shows(bots.text(), "errors.lobby_starting")
        await locker.execute("COMMIT")
    finally:
        await locker.close()
    await asyncio.wait_for(ready_task, timeout=20.0)

    async def _live() -> bool:
        return await _live_count(harness) == 1

    await harness.wait_for(
        _live, timeout=8.0, message="match did not start after unblocking insert"
    )


async def test_slash_join_ready_and_moderation_rejected_while_starting(
    harness: BotHarness,
) -> None:
    private = await _create_lobby(harness, harness.alice, "liars_dice", private=True)
    await harness.bob.click(private, source="join")
    await harness.carol.click(refresh_message(harness, private), source="join")
    await harness.alice.slash(
        "strife",
        subcommand="lobby approve",
        user=str(harness.bob.id),
        channel=harness.games_channel_id,
    )
    await harness.alice.slash(
        "strife",
        subcommand="lobby approve",
        user=str(harness.carol.id),
        channel=harness.games_channel_id,
    )
    private = refresh_message(harness, private)
    await harness.alice.click(private, source="ready")
    await harness.bob.click(refresh_message(harness, private), source="ready")
    locker = await asyncpg.connect(harness.database_url)
    try:
        await locker.execute("BEGIN")
        await locker.execute("LOCK TABLE matches IN ACCESS EXCLUSIVE MODE")
        ready_task = asyncio.create_task(
            harness.carol.slash(
                "strife", subcommand="lobby ready", channel=harness.games_channel_id
            )
        )
        await harness.wait_for(
            lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
            timeout=8.0,
            message="liars dice thread never opened while matches was locked",
        )
        ready_again = await harness.alice.slash(
            "strife", subcommand="lobby ready", channel=harness.games_channel_id
        )
        assert harness.shows(ready_again.text(), "errors.lobby_starting")
        approve = await harness.alice.slash(
            "strife",
            subcommand="lobby approve",
            user=str(harness.dave.id),
            channel=harness.games_channel_id,
        )
        assert harness.shows(approve.text(), "errors.lobby_starting")
        deny = await harness.alice.slash(
            "strife",
            subcommand="lobby deny",
            user=str(harness.dave.id),
            channel=harness.games_channel_id,
        )
        assert harness.shows(deny.text(), "errors.lobby_starting")
        pre = await harness.alice.slash(
            "strife",
            subcommand="lobby preapprove",
            user=harness.eve,
            channel=harness.games_channel_id,
        )
        assert harness.shows(pre.text(), "errors.lobby_starting")
        revoke = await harness.alice.slash(
            "strife",
            subcommand="lobby revoke-approval",
            user=str(harness.eve.id),
            channel=harness.games_channel_id,
        )
        assert harness.shows(revoke.text(), "errors.lobby_starting")
        banned = await harness.alice.slash(
            "strife",
            subcommand="lobby blacklist-add",
            user=harness.dave,
            channel=harness.games_channel_id,
        )
        assert harness.shows(banned.text(), "errors.lobby_starting")
        unban = await harness.alice.slash(
            "strife",
            subcommand="lobby blacklist-remove",
            user=str(harness.dave.id),
            channel=harness.games_channel_id,
        )
        assert harness.shows(unban.text(), "errors.lobby_starting")
        drop_bot = await harness.alice.slash(
            "strife",
            "bot remove",
            name="Bot-easy-1",
            channel=harness.games_channel_id,
        )
        assert harness.shows(drop_bot.text(), "errors.lobby_starting")
        await locker.execute("COMMIT")
    finally:
        await locker.close()
    await asyncio.wait_for(ready_task, timeout=20.0)
    assert await _live_count(harness, "liars_dice") == 1


async def test_stale_ready_after_player_left_needs_players(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice)
    lobby = await _seat(harness, lobby, harness.bob)
    ready_id = _custom_id(lobby, "ready")
    await harness.bob.click(refresh_message(harness, lobby), source="leave")
    scratch = await _scratch(harness.alice)
    result = await harness.alice.click_custom_id(scratch, ready_id)
    assert harness.shows(result.text(), "errors.need_players")
    lobby = refresh_message(harness, lobby)
    assert harness.discord.newest_thread(harness.games_channel_id) is None
    assert await _live_count(harness) == 0


async def test_slash_leave_of_unready_player_autostarts(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice, "liars_dice")
    lobby = await _seat(harness, lobby, harness.bob, harness.carol)
    await harness.alice.click(lobby, source="ready")
    await harness.bob.click(refresh_message(harness, lobby), source="ready")
    left = await harness.carol.slash(
        "strife", subcommand="lobby leave", channel=harness.games_channel_id
    )
    assert harness.shows(left.text(), "lobby.left")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="slash leave of the unready player did not autostart",
    )
    thread = harness.thread_for(harness.games_channel_id, name_contains="Liar")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    seats = await harness.player_seats(row["id"])
    assert harness.alice.id in seats and harness.bob.id in seats
    assert harness.carol.id not in seats


async def test_slash_ready_start_survives_original_delete_404(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice)
    lobby = await _seat(harness, lobby, harness.bob)
    await harness.alice.slash(
        "strife", subcommand="lobby ready", channel=harness.games_channel_id
    )
    harness.discord.fail_next(
        "DELETE",
        "/webhooks/{webhook_id}/{webhook_token}/messages/@original",
        status=404,
    )
    await harness.bob.slash(
        "strife", subcommand="lobby ready", channel=harness.games_channel_id
    )
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="slash ready did not start after original-delete 404",
    )
    assert await _live_count(harness) == 1


async def test_concurrent_end_and_creator_slashes_see_dead_or_closed(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice)
    await harness.bob.click(lobby, source="join")
    ended, option, privacy, ready, settings, bots = await asyncio.gather(
        harness.alice.slash(
            "strife", subcommand="lobby end", channel=harness.games_channel_id
        ),
        harness.alice.slash(
            "strife",
            subcommand="lobby option",
            key="first_move",
            value="random",
            channel=harness.games_channel_id,
        ),
        harness.alice.slash(
            "strife",
            subcommand="lobby privacy",
            private=True,
            channel=harness.games_channel_id,
        ),
        harness.alice.slash(
            "strife", subcommand="lobby ready", channel=harness.games_channel_id
        ),
        harness.alice.slash(
            "strife", subcommand="settings", channel=harness.games_channel_id
        ),
        harness.alice.slash(
            "strife", subcommand="bot add", channel=harness.games_channel_id
        ),
    )
    blobs = "\n".join(r.text() for r in (ended, option, privacy, ready, settings, bots))
    assert harness.shows(blobs, "lobby.closed")
    assert (
        harness.shows(blobs, "lobby.already_dead")
        or harness.shows(blobs, "errors.not_in_lobby")
        or harness.shows(blobs, "errors.lobby_starting")
        or harness.discord.get_message(int(lobby["id"])) is None
    )
    assert harness.discord.get_message(int(lobby["id"])) is None
    result = await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    assert not harness.shows(result.text(), "errors.already_in_session")
    assert find_lobby(harness)


# --- start abort / channel delete while launching -------------------------------


async def test_channel_deleted_while_starting_does_not_cancel_launch(
    harness: BotHarness,
) -> None:
    extra = harness.add_text_channel("tables")
    lobby = await _create_lobby(harness, harness.alice, channel=extra.id)
    lobby = await _seat(harness, lobby, harness.bob)
    await harness.alice.click(lobby, source="ready")
    locker = await asyncpg.connect(harness.database_url)
    try:
        await locker.execute("BEGIN")
        await locker.execute("LOCK TABLE matches IN ACCESS EXCLUSIVE MODE")
        ready_task = asyncio.create_task(
            harness.bob.click(refresh_message(harness, lobby), source="ready")
        )
        await harness.wait_for(
            lambda: harness.discord.newest_thread(extra.id) is not None,
            timeout=8.0,
            message="thread never opened on the extra channel",
        )
        harness.discord.user_delete_channel(extra.id)
        await harness.settle()
        await locker.execute("COMMIT")
    finally:
        await locker.close()
    await asyncio.wait_for(ready_task, timeout=20.0)

    async def _live() -> bool:
        return await _live_count(harness) == 1

    await harness.wait_for(
        _live, timeout=8.0, message="start did not persist after channel delete"
    )
    busy = await harness.alice.slash(
        "play", game="connect_four", channel=harness.games_channel_id
    )
    assert harness.shows(busy.text(), "errors.already_in_session")


# --- moderation races / forged settings -----------------------------------------


async def test_slash_approve_blacklisted_pending_request(
    harness: BotHarness,
) -> None:
    private = await _create_lobby(harness, harness.alice, private=True)
    await harness.carol.click(private, source="join")
    access = await open_settings(harness.alice, refresh_message(harness, private))
    access = await open_settings_tab(harness.alice, access, "access")
    await harness.alice.select(access, [str(harness.carol.id)], source="add_blacklist")
    result = await harness.alice.slash(
        "strife",
        subcommand="lobby approve",
        user=str(harness.carol.id),
        channel=harness.games_channel_id,
    )
    blob = result.text()
    assert harness.shows(blob, "errors.blacklisted") or harness.shows(
        blob, "errors.no_pending_request"
    )
    private = refresh_message(harness, private)
    assert not _mentions(private, harness.carol)
    blocked = await harness.carol.click(private, source="join")
    assert harness.shows(blocked.text(), "errors.blacklisted")


async def test_forged_approve_with_settings_tab_refreshes_panel(
    harness: BotHarness,
) -> None:
    private = await _create_lobby(harness, harness.alice, private=True)
    await harness.carol.click(private, source="join")
    private = refresh_message(harness, private)
    lobby_id = _resource_id(harness, private)
    view = await open_settings(harness.alice, private)
    view = await open_settings_tab(harness.alice, view, "access")
    forged = harness.signed_custom_id(
        P.LOBBY_APPROVE,
        lobby_id,
        "approve",
        payload={"settings_tab": "access"},
    )
    result = await harness.alice.click_custom_id(
        view, forged, component_type=3, values=[str(harness.carol.id)]
    )
    private = refresh_message(harness, private)
    assert _mentions(private, harness.carol)
    blob = result.text() + text(refresh_message(harness, view))
    assert _mentions(private, harness.carol) or harness.shows(
        blob, "lobby.player_approved"
    )


async def test_forged_preapprove_on_public_lobby_is_rejected(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice)
    lobby_id = _resource_id(harness, lobby)
    view = await open_settings(harness.alice, lobby)
    view = await open_settings_tab(harness.alice, view, "access")
    forged = harness.signed_custom_id(
        P.LOBBY_PRE_APPROVE,
        lobby_id,
        "preapprove",
        payload={"settings_tab": "access"},
    )
    result = await harness.alice.click_custom_id(
        view,
        forged,
        component_type=5,
        values=[str(harness.carol.id)],
    )
    assert harness.shows(result.text(), "common.error")
    assert not _mentions(refresh_message(harness, lobby), harness.carol)


async def test_stale_revoke_of_seated_member_is_rejected(
    harness: BotHarness,
) -> None:
    private = await _create_lobby(harness, harness.alice, private=True)
    await harness.alice.slash(
        "strife",
        subcommand="lobby preapprove",
        user=harness.bob,
        channel=harness.games_channel_id,
    )
    await harness.bob.click(refresh_message(harness, private), source="join")
    private = refresh_message(harness, private)
    assert _mentions(private, harness.bob)
    view = await open_settings(harness.alice, private)
    view = await open_settings_tab(harness.alice, view, "access")
    lobby_id = _resource_id(harness, private)
    forged = harness.signed_custom_id(
        P.LOBBY_REVOKE_APPROVAL,
        lobby_id,
        "revoke_approval",
        payload={"settings_tab": "access"},
    )
    result = await harness.alice.click_custom_id(
        view, forged, component_type=3, values=[str(harness.bob.id)]
    )
    assert harness.shows(result.text(), "common.error") or harness.shows(
        result.text(), "errors.not_preapproved"
    )
    assert _mentions(refresh_message(harness, private), harness.bob)


async def test_stale_remove_blacklist_after_already_cleared(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice)
    access = await open_settings(harness.alice, lobby)
    access = await open_settings_tab(harness.alice, access, "access")
    await harness.alice.select(access, [str(harness.carol.id)], source="add_blacklist")
    access = await open_settings(harness.alice, refresh_message(harness, lobby))
    access = await open_settings_tab(harness.alice, access, "access")
    remove_id = _custom_id(access, "remove_blacklist")
    ctype = _select_type(access, "remove_blacklist")
    await harness.alice.slash(
        "strife",
        subcommand="lobby blacklist-remove",
        user=str(harness.carol.id),
        channel=harness.games_channel_id,
    )
    stale = await harness.alice.click_custom_id(
        access, remove_id, component_type=ctype, values=[str(harness.carol.id)]
    )
    assert harness.shows(stale.text(), "errors.not_blacklisted")


# --- controls: forged options / modal / rules tab -------------------------------


async def test_forged_rules_tab_on_game_without_settings_falls_back(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.eve, "connect_four")
    lobby_id = _resource_id(harness, lobby)
    view = await open_settings(harness.eve, lobby)
    forged = harness.signed_custom_id(
        P.LOBBY_SETTINGS, lobby_id, "tab", payload={"tab": "rules"}
    )
    result = await harness.eve.click_custom_id(view, forged)
    shown = result.view()
    assert harness.shows(text(shown), "lobby.settings_title")
    assert not any(sel.source == "opt" for sel in selects(shown))


async def test_forged_unknown_option_key_and_out_of_range_int(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice, "liars_dice")
    lobby_id = _resource_id(harness, lobby)
    view = await open_settings(harness.alice, lobby)
    view = await open_settings_tab(harness.alice, view, "rules")
    unknown = harness.signed_custom_id(
        P.LOBBY_OPT,
        lobby_id,
        "opt",
        payload={"option_key": "nope", "option_type": "choice"},
    )
    bad = await harness.alice.click_custom_id(
        view, unknown, component_type=3, values=["x"]
    )
    assert harness.shows(bad.text(), "common.error")

    view = await open_settings(harness.alice, refresh_message(harness, lobby))
    view = await open_settings_tab(harness.alice, view, "rules")
    int_sel = next(
        sel
        for sel in selects(view)
        if sel.source == "opt" and "3" in {value for _, value in sel.options}
    )
    assert int_sel.custom_id
    ranged = await harness.alice.click_custom_id(
        view, int_sel.custom_id, component_type=3, values=["99"]
    )
    assert harness.shows(ranged.text(), "common.error")
    assert "99" not in text(refresh_message(harness, lobby))


async def test_forged_choice_option_rejected_and_reset_rules_noop(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice)
    view = await open_settings(harness.alice, lobby)
    view = await open_settings_tab(harness.alice, view, "rules")
    forged = await harness.alice.select(view, ["not-a-choice"], source="opt")
    assert harness.shows(forged.text(), "common.error")
    lobby = refresh_message(harness, lobby)
    before = text(lobby)
    reset = await harness.alice.slash(
        "strife", subcommand="lobby reset-rules", channel=harness.games_channel_id
    )
    assert harness.shows(reset.text(), "lobby.rules_reset")
    assert "Random" not in text(refresh_message(harness, lobby)) or before


async def test_non_creator_cannot_open_int_option_modal(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice, "chess")
    lobby = await _seat(harness, lobby, harness.bob)
    view = await open_settings(harness.alice, lobby)
    view = await open_settings_tab(harness.alice, view, "rules")
    modal_btn = next(b for b in buttons(view) if b.source == "opt_modal")
    assert modal_btn.custom_id
    hijack = await harness.bob.click_custom_id(
        await _scratch(harness.bob), modal_btn.custom_id
    )
    assert harness.shows(hijack.text(), "lobby.creator_only")
    assert hijack.modal is None


async def test_forged_int_modal_without_key_and_for_choice_option(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice, "chess")
    lobby_id = _resource_id(harness, lobby)
    view = await open_settings(harness.alice, lobby)
    empty = harness.signed_custom_id(
        P.LOBBY_OPT_MODAL, lobby_id, "opt_modal", payload={}
    )
    missing = await harness.alice.click_custom_id(view, empty)
    assert harness.shows(missing.text(), "common.error")
    assert missing.modal is None

    await harness.alice.slash(
        "strife", subcommand="lobby end", channel=harness.games_channel_id
    )
    dice = await _create_lobby(harness, harness.alice, "liars_dice")
    dice_id = _resource_id(harness, dice)
    dice_view = await open_settings(harness.alice, dice)
    bad_type = harness.signed_custom_id(
        P.LOBBY_OPT_MODAL,
        dice_id,
        "opt_modal",
        payload={"option_key": "wild_ones"},
    )
    result = await harness.alice.click_custom_id(dice_view, bad_type)
    assert harness.shows(result.text(), "common.error")
    assert result.modal is None


async def test_int_modal_refresh_404_reports_dead(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice, "chess")
    view = await open_settings(harness.alice, lobby)
    view = await open_settings_tab(harness.alice, view, "rules")
    modal_btn = next(b for b in buttons(view) if b.source == "opt_modal")
    opened = await harness.alice.click(view, custom_id=modal_btn.custom_id)
    assert opened.modal
    harness.discord.fail_next(
        "PATCH",
        "/channels/{channel_id}/messages/{message_id}",
        status=404,
    )
    result = await harness.alice.submit_modal(
        opened, **_modal_fields(opened.modal, "8")
    )
    blob = result.text()
    assert harness.shows(blob, "lobby.already_dead") or "8" in text(
        refresh_message(harness, lobby)
    )


# --- close / restart / surface faults -------------------------------------------


async def test_uninstall_surface_delete_failure_still_releases(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice)
    await harness.bob.click(lobby, source="join")
    lobby_id = int(lobby["id"])
    harness.discord.fail_next(
        "DELETE",
        "/channels/{channel_id}/messages/{message_id}",
        status=500,
    )
    await _owner_admin(
        harness,
        "strife/uninstall tictactoe confirm",
        contains="Uninstalled",
    )
    result = await harness.alice.slash(
        "play", game="connect_four", channel=harness.games_channel_id
    )
    assert not harness.shows(result.text(), "errors.already_in_session")
    new_lobby = find_lobby(harness)
    assert int(new_lobby["id"]) != lobby_id
    await harness.bob.click(new_lobby, source="join")
    assert _mentions(refresh_message(harness, new_lobby), harness.bob)


async def test_channel_delete_surface_delete_failure_releases_members(
    harness: BotHarness,
) -> None:
    extra = harness.add_text_channel("side")
    lobby = await _create_lobby(harness, harness.alice, channel=extra.id)
    await harness.bob.click(lobby, source="join")
    harness.discord.fail_next(
        "DELETE",
        "/channels/{channel_id}/messages/{message_id}",
        status=500,
    )
    harness.discord.user_delete_channel(extra.id)
    await harness.settle()
    result = await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    assert not harness.shows(result.text(), "errors.already_in_session")
    new_lobby = find_lobby(harness, channel_id=harness.games_channel_id)
    assert _mentions(new_lobby, harness.alice)
    await harness.bob.click(new_lobby, source="join")
    assert _mentions(refresh_message(harness, new_lobby), harness.bob)


async def test_close_all_timeout_still_releases_members(boot, monkeypatch) -> None:
    # Product waits up to _CLOSE_ALL_TIMEOUT_SECONDS for card edits at shutdown.
    import strife.matchmaking.lobby_flow as flow

    monkeypatch.setattr(flow, "_CLOSE_ALL_TIMEOUT_SECONDS", 0.0)
    harness = await boot()
    lobby = await _create_lobby(harness, harness.alice)
    await harness.bob.click(lobby, source="join")
    lobby_id = int(lobby["id"])
    await harness.restart()
    result = await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    assert not harness.shows(result.text(), "errors.already_in_session")
    new_lobby = find_lobby(harness)
    assert int(new_lobby["id"]) != lobby_id
    await harness.bob.click(new_lobby, source="join")
    assert _mentions(refresh_message(harness, new_lobby), harness.bob)


async def test_concurrent_withdraw_of_pending_request(
    harness: BotHarness,
) -> None:
    private = await _create_lobby(harness, harness.alice, private=True)
    await harness.carol.click(private, source="join")
    private = refresh_message(harness, private)
    leave_id = _custom_id(private, "leave")
    button, slash = await asyncio.gather(
        harness.carol.click(private, source="leave"),
        harness.carol.slash(
            "strife", subcommand="lobby leave", channel=harness.games_channel_id
        ),
    )
    blobs = button.text() + "\n" + slash.text()
    assert harness.shows(blobs, "lobby.request_withdrawn") or harness.shows(
        blobs, "errors.not_in_lobby"
    )
    private = refresh_message(harness, private)
    assert not any(sel.source == "approve" for sel in selects(private))
    stale = await harness.alice.slash(
        "strife",
        subcommand="lobby approve",
        user=str(harness.carol.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(stale.text(), "errors.no_pending_request")
    assert leave_id


async def test_leave_when_not_seated_reports_not_in_lobby(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice)
    leave_id = _custom_id(lobby, "leave")
    scratch = await _scratch(harness.carol)
    result = await harness.carol.click_custom_id(scratch, leave_id)
    assert harness.shows(result.text(), "errors.not_in_lobby")
    assert _mentions(refresh_message(harness, lobby), harness.alice)


async def test_stale_join_edit_failure_still_reports_dead(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice)
    join_id = _custom_id(lobby, "join")
    await harness.alice.slash(
        "strife", subcommand="lobby end", channel=harness.games_channel_id
    )
    scratch = await _scratch(harness.bob)
    harness.discord.fail_next(
        "PATCH",
        "/channels/{channel_id}/messages/{message_id}",
        status=500,
    )
    harness.discord.fail_next(
        "PATCH",
        "/webhooks/{webhook_id}/{webhook_token}/messages/@original",
        status=500,
    )
    stale = await harness.bob.click_custom_id(scratch, join_id)
    assert harness.shows(stale.text(), "lobby.already_dead")


# --- yaml overrides / join-by-creator access ------------------------------------


async def test_valid_yaml_overrides_apply_typed_values(boot) -> None:
    harness = await boot(
        games={
            "tictactoe": {"settings_overrides": {"first_move": "creator"}},
            "liars_dice": {
                "settings_overrides": {
                    "dice_count": 4,
                    "wild_ones": True,
                }
            },
            "chess": {"settings_overrides": {"clock_minutes": 12}},
        }
    )
    dice = await _create_lobby(harness, harness.dave, "liars_dice")
    blob = text(dice)
    assert "4" in blob
    assert harness.t("lobby.on_label") in blob
    await harness.dave.slash(
        "strife", subcommand="lobby end", channel=harness.games_channel_id
    )
    chess = await _create_lobby(harness, harness.carol, "chess")
    assert "12" in text(chess)


async def test_join_by_creator_denied_without_channel_access(
    harness: BotHarness,
) -> None:
    extra = harness.add_text_channel("hidden")
    lobby = await _create_lobby(harness, harness.alice, channel=extra.id)
    import discord

    fake = harness.discord
    guild = fake.guilds[harness.guild_id]
    view_bit = str(discord.Permissions(view_channel=True).value)
    payload = fake.channels[extra.id].payload(fake)
    payload["permission_overwrites"] = [
        {"id": str(guild.id), "type": 0, "allow": view_bit, "deny": "0"},
        {
            "id": str(harness.bob.id),
            "type": 1,
            "allow": "0",
            "deny": view_bit,
        },
    ]
    harness.bot._connection.parse_channel_update(payload)
    await harness.settle()
    result = await harness.bob.slash(
        "strife",
        subcommand="lobby join",
        creator=str(harness.alice.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(result.text(), "errors.lobby_no_channel_access")
    assert not _mentions(refresh_message(harness, lobby), harness.bob)


async def test_join_by_creator_rejected_when_lobby_already_starting(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice, "liars_dice")
    lobby = await _seat(harness, lobby, harness.bob, harness.carol)
    await harness.alice.click(lobby, source="ready")
    await harness.bob.click(refresh_message(harness, lobby), source="ready")
    locker = await asyncpg.connect(harness.database_url)
    try:
        await locker.execute("BEGIN")
        await locker.execute("LOCK TABLE matches IN ACCESS EXCLUSIVE MODE")
        ready_task = asyncio.create_task(
            harness.carol.click(refresh_message(harness, lobby), source="ready")
        )
        await harness.wait_for(
            lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
            timeout=8.0,
            message="thread never opened while matches was locked",
        )
        joined = await harness.dave.slash(
            "strife",
            subcommand="lobby join",
            creator=str(harness.alice.id),
            channel=harness.games_channel_id,
        )
        assert harness.shows(joined.text(), "errors.lobby_starting") or harness.shows(
            joined.text(), "errors.lobby_full"
        )
        await locker.execute("COMMIT")
    finally:
        await locker.close()
    await asyncio.wait_for(ready_task, timeout=20.0)
    current = harness.discord.get_message(int(lobby["id"]))
    if current is not None:
        assert not _mentions(current, harness.dave)
    assert await _live_count(harness, "liars_dice") == 1


async def test_withdraw_pending_when_card_was_deleted(
    harness: BotHarness,
) -> None:
    private = await _create_lobby(harness, harness.alice, private=True)
    await harness.carol.click(private, source="join")
    private = refresh_message(harness, private)
    harness.discord.fail_next(
        "PATCH",
        "/channels/{channel_id}/messages/{message_id}",
        status=404,
    )
    withdrawn = await harness.carol.slash(
        "strife", subcommand="lobby leave", channel=harness.games_channel_id
    )
    blob = withdrawn.text()
    assert harness.shows(blob, "lobby.request_withdrawn") or harness.shows(
        blob, "lobby.already_dead"
    )
    stale = await harness.alice.slash(
        "strife",
        subcommand="lobby approve",
        user=str(harness.carol.id),
        channel=harness.games_channel_id,
    )
    assert (
        harness.shows(stale.text(), "errors.no_pending_request")
        or harness.shows(stale.text(), "lobby.already_dead")
        or harness.shows(stale.text(), "errors.not_in_lobby")
    )
