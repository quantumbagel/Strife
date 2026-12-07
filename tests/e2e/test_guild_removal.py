"""Strife removed from a server (kick, ban, server deleted) versus a server outage."""

from __future__ import annotations

import logging

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import (
    assert_released,
    create_lobby,
    join_lobby,
    occupancy,
    start_match,
)
from tests.harness.render import find_lobby, shows_user

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]


async def _can_open_lobby_at_home(harness: BotHarness, *users) -> None:
    """Each of *users* can open a lobby in the harness guild (one at a time)."""
    for user in users:
        await user.slash("play", game="tictactoe", channel=harness.games_channel_id)
        home = find_lobby(harness, channel_id=harness.games_channel_id)
        assert shows_user(home, user)
        ended = await user.slash(
            "strife", subcommand="lobby end", channel=harness.games_channel_id
        )
        assert harness.shows(ended.text(), "lobby.closed")


@pytest.mark.parametrize("deleted", [False, True], ids=["kicked", "server_deleted"])
async def test_removed_from_server_closes_its_lobbies(
    harness: BotHarness, deleted: bool
) -> None:
    other = await harness.add_guild(
        "Elsewhere", users=[harness.alice, harness.bob, harness.carol]
    )
    lobby = await create_lobby(harness, harness.alice, channel=other.games_channel_id)
    await join_lobby(harness, lobby, harness.bob)
    home = await create_lobby(harness, harness.carol)

    harness.discord.remove_bot_from_guild(other.guild_id, deleted=deleted)
    await assert_released(harness, harness.alice, harness.bob)
    held = occupancy(harness, harness.carol.id)
    assert held is not None and held.guild_id == harness.guild_id
    assert shows_user(find_lobby(harness, message_id=int(home["id"])), harness.carol)
    await _can_open_lobby_at_home(harness, harness.alice, harness.bob)


@pytest.mark.parametrize("deleted", [False, True], ids=["kicked", "server_deleted"])
async def test_removed_from_server_abandons_its_live_matches(
    harness: BotHarness, deleted: bool, caplog: pytest.LogCaptureFixture
) -> None:
    other = await harness.add_guild(
        "Elsewhere", users=[harness.alice, harness.bob, harness.carol, harness.dave]
    )
    thread = await start_match(
        harness,
        "tictactoe",
        creator=harness.alice,
        joiners=[harness.bob],
        channel=other.games_channel_id,
    )
    home = await start_match(
        harness, "tictactoe", creator=harness.carol, joiners=[harness.dave]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"

    caplog.clear()
    with caplog.at_level(logging.INFO):
        harness.discord.remove_bot_from_guild(other.guild_id, deleted=deleted)
        await assert_released(harness, harness.alice, harness.bob)
        finished = await harness.wait_status(row, "abandoned")
        await harness.settle()
    results = await harness.player_results(int(finished["id"]))
    assert set(results) == {harness.alice.id, harness.bob.id}
    assert set(results.values()) == {"None"}, results
    # Its channels are unreachable now: ending the match there is expected, not an error.
    tracebacks = [
        f"{r.name}: {r.getMessage()}" for r in caplog.records if r.exc_info
    ]
    assert not tracebacks, tracebacks

    home_row = await harness.match_row(thread_id=home.id)
    assert home_row is not None and home_row["status"] == "live"
    assert occupancy(harness, harness.carol.id) is not None
    assert occupancy(harness, harness.dave.id) is not None
    await _can_open_lobby_at_home(harness, harness.alice, harness.bob)


async def test_server_outage_ends_nothing(harness: BotHarness) -> None:
    other = await harness.add_guild(
        "Elsewhere", users=[harness.alice, harness.bob, harness.carol, harness.dave]
    )
    lobby = await create_lobby(harness, harness.alice, channel=other.games_channel_id)
    await join_lobby(harness, lobby, harness.bob)
    thread = await start_match(
        harness,
        "tictactoe",
        creator=harness.carol,
        joiners=[harness.dave],
        channel=other.games_channel_id,
    )
    before = {
        user.id: occupancy(harness, user.id)
        for user in (harness.alice, harness.bob, harness.carol, harness.dave)
    }
    assert all(seat is not None for seat in before.values())

    harness.discord.guild_unavailable(other.guild_id)
    await harness.settle()
    assert {user_id: occupancy(harness, user_id) for user_id in before} == before
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"

    harness.discord.guild_available(other.guild_id)
    await harness.settle()
    assert {user_id: occupancy(harness, user_id) for user_id in before} == before
    left = await harness.bob.slash(
        "strife", subcommand="lobby leave", channel=other.games_channel_id
    )
    assert harness.shows(left.text(), "lobby.left")
    await assert_released(harness, harness.bob)
