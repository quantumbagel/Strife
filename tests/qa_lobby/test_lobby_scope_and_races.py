"""Lobby commands across servers, slash-vs-click races, default channel access, codes."""

from __future__ import annotations

import asyncio
from typing import Any

import discord
import pytest

from strife.matchmaking import lobby_flow
from tests.harness.bot import BotHarness
from tests.harness.driver import (
    create_lobby,
    join_lobby,
    set_default_channel,
    start_match,
)
from tests.harness.render import (
    buttons,
    find_lobby,
    has_source,
    refresh_message,
    shows_user,
)
from tests.harness.users import FakeUser

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(120)]


def _lobby_of(harness: BotHarness, user: FakeUser):
    loc = harness.bot.sessions.location_of(user.id)
    assert loc is not None and loc.kind == "lobby", loc
    lobby = harness.bot.sessions.get_lobby(loc.thread_id)
    assert lobby is not None
    return lobby


async def _until_queued(lock: asyncio.Lock, waiters: int) -> None:
    """Wait until *waiters* tasks are blocked on *lock* (the test holds it)."""
    for _ in range(1500):
        if len(getattr(lock, "_waiters", None) or ()) >= waiters:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"never saw {waiters} waiter(s) on the lobby lock")


def _deny_view(harness: BotHarness, channel_id: int, *blocked: FakeUser) -> None:
    """Deny view_channel for *blocked* members via a CHANNEL_UPDATE overwrite."""
    fake = harness.discord
    guild = fake.guilds[harness.guild_id]
    view_bit = str(discord.Permissions(view_channel=True).value)
    overwrites: list[dict[str, Any]] = [
        {"id": str(guild.id), "type": 0, "allow": view_bit, "deny": "0"}
    ]
    for user in blocked:
        overwrites.append(
            {"id": str(user.id), "type": 1, "allow": "0", "deny": view_bit}
        )
    payload = fake.channels[channel_id].payload(fake)
    payload["permission_overwrites"] = overwrites
    harness.bot._connection.parse_channel_update(payload)


def _has_join(harness: BotHarness, channel_id: int) -> bool:
    return any(
        button.source == "join"
        for message in harness.discord.messages_in(channel_id)
        for button in buttons(message)
    )


async def test_autostart_from_another_server_opens_thread_in_lobby_channel(
    harness: BotHarness,
) -> None:
    """Leaving from server B leaves everyone ready; the match still opens in A."""
    other = await harness.add_guild(
        "Elsewhere", users=[harness.alice, harness.bob, harness.carol]
    )
    lobby = await create_lobby(harness, harness.alice, "liars_dice")
    lobby = await join_lobby(harness, lobby, harness.bob, harness.carol)
    await harness.alice.click(lobby, source="ready")
    await harness.bob.click(refresh_message(harness, lobby), source="ready")

    left = await harness.carol.slash(
        "strife", subcommand="lobby leave", channel=other.games_channel_id
    )
    assert harness.shows(left.text(), "lobby.left"), left.text()
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        timeout=15.0,
        message="autostarted match did not open in the lobby's channel",
    )
    assert harness.discord.newest_thread(other.games_channel_id) is None


async def test_lobby_commands_from_another_server_are_refused(
    harness: BotHarness,
) -> None:
    other = await harness.add_guild("Elsewhere", users=[harness.alice, harness.bob])
    third = await harness.add_guild("Third", users=[harness.carol])
    lobby = await create_lobby(harness, harness.alice)
    lobby = await join_lobby(harness, lobby, harness.bob)
    await harness.alice.click(lobby, source="ready")

    ready = await harness.bob.slash(
        "strife", subcommand="lobby ready", channel=other.games_channel_id
    )
    assert harness.shows(ready.text(), "errors.lobby_in_other_server"), ready.text()
    ended = await harness.alice.slash(
        "strife", subcommand="lobby end", channel=other.games_channel_id
    )
    assert harness.shows(ended.text(), "errors.lobby_in_other_server"), ended.text()
    settings = await harness.alice.slash(
        "strife", subcommand="settings", channel=other.games_channel_id
    )
    assert harness.shows(settings.text(), "errors.lobby_in_other_server")

    assert harness.discord.newest_thread(harness.games_channel_id) is None
    assert harness.discord.newest_thread(other.games_channel_id) is None
    lobby = refresh_message(harness, lobby)
    assert has_source(lobby, "ready")
    assert shows_user(lobby, harness.bob)

    # Joining is scoped like its autocomplete: a lobby hosted elsewhere is not offered.
    joined = await harness.carol.slash(
        "strife",
        subcommand="lobby join",
        creator=str(harness.alice.id),
        channel=third.games_channel_id,
    )
    assert harness.shows(joined.text(), "errors.creator_not_hosting"), joined.text()
    assert not shows_user(refresh_message(harness, lobby), harness.carol)

    # The match still starts at home, where the lobby lives.
    await harness.bob.click(refresh_message(harness, lobby), source="ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        timeout=15.0,
        message="match did not open in the lobby's channel",
    )


async def test_slash_end_after_leave_handed_over_creator_is_refused(
    harness: BotHarness,
) -> None:
    lobby_msg = await create_lobby(harness, harness.alice)
    lobby_msg = await join_lobby(harness, lobby_msg, harness.bob)
    lobby = _lobby_of(harness, harness.alice)

    # Leave (queued first) hands the lobby to Bob before Alice's /lobby end gets the lock.
    async with lobby.lock:
        leave = asyncio.create_task(harness.alice.click(lobby_msg, source="leave"))
        await _until_queued(lobby.lock, 1)
        end = asyncio.create_task(harness.alice.slash("strife", subcommand="lobby end"))
        await _until_queued(lobby.lock, 2)
    _left, ended = await asyncio.gather(leave, end)

    assert not harness.shows(ended.text(), "lobby.closed"), ended.text()
    assert harness.bot.sessions.get_lobby(lobby.thread_id) is lobby
    assert lobby.creator_id == harness.bob.id
    assert shows_user(refresh_message(harness, lobby_msg), harness.bob)


async def test_kicked_player_slash_ready_does_not_mark_them_ready(
    harness: BotHarness,
) -> None:
    lobby_msg = await create_lobby(harness, harness.alice, "liars_dice")
    lobby_msg = await join_lobby(harness, lobby_msg, harness.bob, harness.carol)
    lobby = _lobby_of(harness, harness.alice)

    # The kick is queued first; Carol's /lobby ready passed its pre-lock check already.
    async with lobby.lock:
        kick = asyncio.create_task(
            harness.alice.slash(
                "strife", subcommand="lobby kick", user=str(harness.carol.id)
            )
        )
        await _until_queued(lobby.lock, 1)
        ready = asyncio.create_task(
            harness.carol.slash("strife", subcommand="lobby ready")
        )
        await _until_queued(lobby.lock, 2)
    _kicked, readied = await asyncio.gather(kick, ready)

    assert not shows_user(refresh_message(harness, lobby_msg), harness.carol)
    assert harness.shows(readied.text(), "errors.not_in_lobby"), readied.text()
    assert harness.carol.id not in lobby.ready

    await harness.carol.click(refresh_message(harness, lobby_msg), source="join")
    assert shows_user(refresh_message(harness, lobby_msg), harness.carol)
    assert harness.carol.id not in lobby.ready


async def test_play_posts_here_when_creator_cannot_see_default_channel(
    harness: BotHarness,
) -> None:
    tables = harness.add_text_channel("tables")
    await set_default_channel(harness, tables.id)
    _deny_view(harness, tables.id, harness.alice)

    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    lobby = find_lobby(harness, channel_id=harness.games_channel_id)
    assert shows_user(lobby, harness.alice)
    assert not _has_join(harness, tables.id)

    # Creator commands work: the lobby is somewhere Alice can see.
    cleared = await harness.alice.slash("strife", subcommand="lobby clear-ready")
    assert harness.shows(cleared.text(), "lobby.ready_cleared"), cleared.text()

    # Someone who can see the default channel still gets routed there.
    await harness.bob.slash("play", game="tictactoe", channel=harness.games_channel_id)
    await harness.wait_for(
        lambda: _has_join(harness, tables.id),
        timeout=10.0,
        message="bob's lobby was not posted in the default channel",
    )


async def test_play_from_thread_refused_when_default_channel_hidden(
    harness: BotHarness,
) -> None:
    tables = harness.add_text_channel("tables")
    await set_default_channel(harness, tables.id)
    thread = await start_match(
        harness,
        "tictactoe",
        creator=harness.bob,
        joiners=[harness.carol],
        channel=tables.id,
    )
    _deny_view(harness, tables.id, harness.alice)

    result = await harness.alice.slash("play", game="tictactoe", channel=thread.id)
    blob = result.text()
    assert harness.shows(
        blob, "errors.default_channel_no_access", channel=f"<#{tables.id}>"
    ), blob
    assert harness.bot.sessions.location_of(harness.alice.id) is None


async def test_overlapping_game_closes_keep_the_game_closed_until_the_last_ends(
    harness: BotHarness,
) -> None:
    """Two holders (e.g. update and dbreset) close the same game; one ending reopens nothing."""
    lobby_svc = harness.bot.lobby
    lobby_svc.begin_closing_game("tictactoe")
    lobby_svc.begin_closing_game("tictactoe")
    lobby_svc.end_closing_game("tictactoe")
    assert lobby_svc.is_closing_game("tictactoe")
    refused = await harness.alice.slash("play", game="tictactoe")
    assert harness.shows(refused.text(), "lobby.already_dead"), refused.text()
    assert harness.bot.sessions.location_of(harness.alice.id) is None

    lobby_svc.end_closing_game("tictactoe")
    assert not lobby_svc.is_closing_game("tictactoe")
    # An unmatched end is a no-op, not a negative count that a later begin cancels.
    lobby_svc.end_closing_game("tictactoe")
    lobby_svc.begin_closing_game("tictactoe")
    assert lobby_svc.is_closing_game("tictactoe")
    lobby_svc.end_closing_game("tictactoe")

    await create_lobby(harness, harness.alice)


async def test_match_code_collision_renames_thread(
    harness: BotHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    taken = (await harness.match_row(thread_id=first.id))["code"]

    # Fault injection: a random 6-character code colliding is too rare to wait for.
    real = lobby_flow.generate_match_code
    calls = {"n": 0}

    def colliding(rng):
        calls["n"] += 1
        return taken if calls["n"] == 1 else real(rng)

    monkeypatch.setattr(lobby_flow, "generate_match_code", colliding)
    second = await start_match(
        harness, "tictactoe", creator=harness.carol, joiners=[harness.dave]
    )
    assert calls["n"] == 1
    stored = (await harness.match_row(thread_id=second.id))["code"]
    assert stored != taken
    await harness.wait_for(
        lambda: f"#{stored}" in harness.discord.channels[second.id].name,
        timeout=10.0,
        message="game thread was not renamed to the stored match code",
    )
    assert f"#{taken}" not in harness.discord.channels[second.id].name
