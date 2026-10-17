"""Spyfall votes and the final board: ballots, timeouts, and bot names."""

from __future__ import annotations

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import (
    assert_released,
    forfeit,
    live_game,
    select_source,
    start_match,
    wait_finished,
    wait_source,
    wait_spyfall_secrets,
)
from tests.harness.render import private_blob, text
from tests.harness.users import FakeUser

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]


def _others(users: list[FakeUser], user: FakeUser) -> list[FakeUser]:
    return [candidate for candidate in users if candidate.id != user.id]


async def _accuse(
    harness: BotHarness, accuser: FakeUser, thread_id: int, board: dict, target_seat: int
) -> dict:
    await select_source(accuser, board, "target", [str(target_seat)])
    board = harness.discord.get_message(int(board["id"])) or board
    await accuser.click(board, source="accuse")
    return await wait_source(harness, thread_id, "vote_guilty")


async def _vote_then_leave(
    harness: BotHarness,
    *,
    match_id: int,
    thread_id: int,
    board: dict,
    quitter: FakeUser,
    quitter_seat: int,
    last_voter: FakeUser,
) -> None:
    """Guilty vote, then forfeit, then the last seated voter also votes guilty."""
    await quitter.click(board, source="vote_guilty")

    async def _voted() -> bool:
        return any(
            move["source"] == "vote_guilty" and int(move["actor_seat"]) == quitter_seat
            for move in await harness.moves(match_id)
        )

    await harness.wait_for(_voted, timeout=5, message="guilty vote was not logged")
    notice = await forfeit(quitter, thread_id)
    assert harness.shows(notice, "match.forfeited")
    board = harness.discord.get_message(int(board["id"])) or board
    await last_voter.click(board, source="vote_guilty")


async def test_unanimous_guilty_stands_when_voter_leaves_after_voting(
    harness: BotHarness,
) -> None:
    users = [harness.alice, harness.bob, harness.carol]
    thread = await start_match(
        harness, "spyfall", creator=harness.alice, joiners=[harness.bob, harness.carol]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    spy, _location = await wait_spyfall_secrets(harness, users)
    accuser, quitter = _others(users, spy)
    board = await wait_source(harness, thread.id, "accuse")
    board = await _accuse(harness, accuser, thread.id, board, seats[spy.id])
    await _vote_then_leave(
        harness,
        match_id=match_id,
        thread_id=thread.id,
        board=board,
        quitter=quitter,
        quitter_seat=seats[quitter.id],
        last_voter=accuser,
    )
    finished = await wait_finished(harness, match_id)
    assert finished["status"] == "completed"
    results = await harness.player_results(match_id)
    assert results[spy.id] == "loss"
    assert results[accuser.id] == "win"
    assert results[quitter.id] == "loss"
    moves = await harness.moves(match_id)
    vote_at = next(
        index
        for index, move in enumerate(moves)
        if move["source"] == "vote_guilty" and int(move["actor_seat"]) == seats[quitter.id]
    )
    forfeit_row = next(
        (index, move)
        for index, move in enumerate(moves)
        if move["source"] == "forfeit" and int(move["actor_seat"]) == seats[quitter.id]
    )
    assert forfeit_row[0] > vote_at
    assert (forfeit_row[1]["arguments"] or {}).get("removed") is True
    resolved = next(move for move in moves if move["source"] == "accusation_resolve")
    args = resolved["arguments"] or {}
    assert args.get("unanimous") is True
    ballots = {str(seat): value for seat, value in (args.get("votes") or {}).items()}
    assert ballots.get(str(seats[quitter.id])) == "guilty"
    assert ballots.get(str(seats[accuser.id])) == "guilty"


async def test_false_unanimous_accusation_stands_when_voter_leaves(
    harness: BotHarness,
) -> None:
    users = [harness.alice, harness.bob, harness.carol, harness.dave]
    thread = await start_match(
        harness,
        "spyfall",
        creator=harness.alice,
        joiners=[harness.bob, harness.carol, harness.dave],
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    spy, _location = await wait_spyfall_secrets(harness, users)
    accused, accuser, quitter = _others(users, spy)
    board = await wait_source(harness, thread.id, "accuse")
    board = await _accuse(harness, accuser, thread.id, board, seats[accused.id])
    await spy.click(board, source="vote_guilty")
    await _vote_then_leave(
        harness,
        match_id=match_id,
        thread_id=thread.id,
        board=board,
        quitter=quitter,
        quitter_seat=seats[quitter.id],
        last_voter=accuser,
    )
    finished = await wait_finished(harness, match_id)
    assert finished["status"] == "completed"
    results = await harness.player_results(match_id)
    assert results[spy.id] == "win"
    assert results[accused.id] == "loss"
    assert results[accuser.id] == "loss"
    assert results[quitter.id] == "loss"
    resolved = next(
        move
        for move in await harness.moves(match_id)
        if move["source"] == "accusation_resolve"
    )
    assert (resolved["arguments"] or {}).get("unanimous") is True


def _ballot(votes: dict, seat: int):
    if seat in votes:
        return votes[seat]
    return votes.get(str(seat))


async def test_vote_timeout_is_not_recorded_as_innocent(boot) -> None:
    seconds = 12
    harness = await boot(
        defaults={
            "turn_timeout_seconds": seconds,
            "turn_warning_seconds": 2,
            "play_hang_seconds": 30,
            "turn_timeout_consequence": "skip",
        },
        games={
            "spyfall": {
                "turn_timeout_seconds": seconds,
                "turn_warning_seconds": 2,
                "play_hang_seconds": 30,
                "turn_timeout_consequence": "skip",
            }
        },
    )
    users = [harness.alice, harness.bob, harness.carol]
    thread = await start_match(
        harness, "spyfall", creator=harness.alice, joiners=[harness.bob, harness.carol]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    spy, _location = await wait_spyfall_secrets(harness, users)
    accuser, voter = _others(users, spy)
    afk_seat = seats[accuser.id]
    board = await wait_source(harness, thread.id, "accuse")
    board = await _accuse(harness, accuser, thread.id, board, seats[spy.id])
    await voter.click(board, source="vote_guilty")

    async def _resolved() -> bool:
        return any(
            move["source"] == "accusation_resolve" for move in await harness.moves(match_id)
        )

    await harness.wait_for(
        _resolved,
        timeout=seconds + 12,
        message="vote never resolved after the skip timeout",
    )
    moves = await harness.moves(match_id)
    assert any(
        move["source"] == "timeout" and int(move["actor_seat"]) == afk_seat
        for move in moves
    )
    guilty = [
        move
        for move in moves
        if move["source"] == "vote_guilty" and int(move["actor_seat"]) == seats[voter.id]
    ]
    assert len(guilty) == 1
    resolved = next(move for move in moves if move["source"] == "accusation_resolve")
    recorded = dict((resolved["arguments"] or {}).get("votes") or {})
    assert _ballot(recorded, afk_seat) is None
    assert _ballot(recorded, seats[voter.id]) == "guilty"
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"


async def test_vote_board_hides_player_who_already_left(harness: BotHarness) -> None:
    users = [harness.alice, harness.bob, harness.carol]
    thread = await start_match(
        harness, "spyfall", creator=harness.alice, joiners=[harness.bob, harness.carol]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    spy, _location = await wait_spyfall_secrets(harness, users)
    quitter, accuser = _others(users, spy)
    notice = await forfeit(quitter, thread.id)
    assert harness.shows(notice, "match.forfeited")
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    assert seats[quitter.id] not in live_game(harness, thread.id).alive
    board = await wait_source(harness, thread.id, "accuse")
    board = await _accuse(harness, accuser, thread.id, board, seats[spy.id])
    blob = text(board)
    assert quitter.mention not in blob
    assert accuser.mention in blob


@pytest.mark.timeout(150)
async def test_bot_spy_name_is_bold_once_on_the_final_board(
    harness: BotHarness,
) -> None:
    users = [harness.alice, harness.bob]
    for _attempt in range(12):
        thread = await start_match(
            harness,
            "spyfall",
            creator=harness.alice,
            joiners=[harness.bob],
            bots=1,
        )
        row = await harness.match_row(thread_id=thread.id)
        assert row is not None and row["status"] == "live"
        match_id = int(row["id"])

        async def _roles_ready() -> bool:
            return all(private_blob(user) for user in users)

        await harness.wait_for(
            _roles_ready, timeout=15, message="spyfall role DMs never arrived"
        )
        game = live_game(harness, thread.id)
        seats = await harness.player_seats(match_id)
        spy_seat = int(game.spy)
        human_spy = next((user for user in users if seats[user.id] == spy_seat), None)
        if human_spy is not None:
            notice = await forfeit(human_spy, thread.id)
            assert harness.shows(notice, "match.forfeited")
            await wait_finished(harness, match_id)
            await assert_released(harness, *users)
            continue
        spy = game.players[spy_seat]
        assert spy.is_bot and spy.bot_difficulty
        board = await wait_source(harness, thread.id, "accuse")
        board = await _accuse(harness, users[0], thread.id, board, spy_seat)
        for voter in users:
            payload = harness.discord.get_message(int(board["id"])) or board
            await voter.click(payload, source="vote_guilty")
        await wait_finished(harness, match_id)
        final = harness.discord.get_message(int(board["id"])) or board
        blob = text(final)
        marked = f"**{spy.display_name}** ({spy.bot_difficulty})"
        assert marked in blob, blob
        assert f"{marked}**" not in blob, blob
        assert "****" not in blob, blob
        return
    pytest.fail("spy was a human on every attempt")
