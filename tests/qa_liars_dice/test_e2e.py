"""Liar's Dice faults through the fake Discord session."""

from __future__ import annotations

import pytest

from tests.e2e.test_rules_board_games import (
    _hands_from_log,
    _ld_bid,
    _ld_challenge,
    _to_act,
)
from tests.harness.bot import BotHarness
from tests.harness.driver import forfeit, start_match, wait_finished
from tests.harness.render import all_public_text, buttons, private_blob, text
from tests.harness.users import FakeUser

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]


async def _wait_turn(harness: BotHarness, thread_id: int, humans: list[FakeUser]) -> FakeUser:
    await harness.wait_for(
        lambda: any(
            button.source == "bid"
            for message in harness.thread_messages(thread_id)
            for button in buttons(message)
        ),
        message="liar's dice board never offered a bid",
    )
    return _to_act(harness, thread_id, humans)


async def test_quitter_does_not_win_when_the_other_player_times_out(boot) -> None:
    """2 players. Bidder forfeits. The player who stayed must win, not time out into a loss."""
    harness = await boot(
        games={"liars_dice": {"turn_timeout_seconds": 2}},
        defaults={"turn_timeout_seconds": 2, "play_hang_seconds": 20},
    )
    humans = [harness.alice, harness.bob]
    thread = await start_match(
        harness,
        "liars_dice",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"dice_count": 2, "wild_ones": False},
    )
    bidder = await _wait_turn(harness, thread.id, humans)
    await _ld_bid(bidder, thread.id, 1, 2)
    waiter = await _wait_turn(harness, thread.id, humans)
    assert waiter.id != bidder.id
    reply = await forfeit(bidder, thread.id)
    assert harness.shows(reply, "match.forfeited"), reply
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    finished = await harness.wait_status(
        match_id, "completed", "abandoned", timeout=15
    )
    results = await harness.player_results(match_id)
    outcome = finished["outcome"]
    assert finished["status"] == "completed", (finished["status"], outcome, results)
    assert results.get(waiter.id) == "win", (results, outcome)
    assert results.get(bidder.id) == "loss", (results, outcome)


async def test_call_liar_after_the_bidder_forfeits_does_not_spin(boot) -> None:
    """3 players so a human remains. Max bid, bidder forfeits, next player times out into a bot.

    The bidder left, so the bid is void and the round is re-rolled rather than
    resolved (commit 4835718; tests/e2e/test_liars_dice_rounds.py). Calling
    liar on it must not be logged over and over.
    """
    harness = await boot(
        games={"liars_dice": {"turn_timeout_seconds": 2}},
        defaults={"turn_timeout_seconds": 2, "play_hang_seconds": 20},
    )
    humans = [harness.alice, harness.bob, harness.carol]
    thread = await start_match(
        harness,
        "liars_dice",
        creator=harness.alice,
        joiners=[harness.bob, harness.carol],
        settings={"dice_count": 2, "wild_ones": False},
    )
    bidder = await _wait_turn(harness, thread.id, humans)
    await _ld_bid(bidder, thread.id, 6, 6)
    await _wait_turn(harness, thread.id, humans)
    reply = await forfeit(bidder, thread.id)
    assert harness.shows(reply, "match.forfeited"), reply

    snapshot: dict[str, int | bool] = {}

    def _watch() -> bool:
        session = harness.bot.sessions.get_game(thread.id) if harness.bot.sessions else None
        if session is None:
            return False
        entries = session.log.entries
        challenges = sum(
            1
            for move in entries
            if move.source == "challenge" and move.actor_seat is not None
        )
        starts = [i for i, move in enumerate(entries) if move.source == "round_start"]
        resolves = [i for i, move in enumerate(entries) if move.source == "challenge_resolve"]
        snapshot["challenges"] = challenges
        snapshot["starts"] = len(starts)
        # Any resolve before the second roll settled the leaver's bid.
        snapshot["resolved_void_bid"] = bool(resolves) and (
            len(starts) < 2 or resolves[0] < starts[1]
        )
        return len(starts) >= 2 or snapshot["resolved_void_bid"] or challenges >= 8

    try:
        await harness.wait_for(
            _watch,
            timeout=15,
            message="bidder forfeit never re-rolled and never spun",
        )
    finally:
        session = harness.bot.sessions.get_game(thread.id) if harness.bot.sessions else None
        if session is not None and not session._finalized:
            await session.cancel("error")
    assert not snapshot.get("resolved_void_bid"), (
        f"the forfeited bidder's bid was resolved instead of voided ({snapshot})"
    )
    assert snapshot.get("challenges", 0) < 8, (
        "Call Liar kept being logged after the bidder forfeited "
        f"({snapshot}); the round never re-rolled"
    )
    assert snapshot.get("starts", 0) >= 2, snapshot


async def test_last_human_forfeit_with_two_bots_has_one_winner(
    harness: BotHarness,
) -> None:
    """The host ends the match when the last human leaves. Only one bot is the winner."""
    thread = await start_match(harness, "liars_dice", creator=harness.alice, bots=2)

    async def _live() -> bool:
        current = await harness.match_row(thread_id=thread.id)
        return current is not None and current["status"] == "live"

    await harness.wait_for(_live, message="liar's dice never went live")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    blob = await forfeit(harness.alice, thread.id)
    assert harness.shows(blob, "match.forfeited"), blob
    finished = await wait_finished(harness, match_id)
    players = await harness.db.fetch(
        "SELECT seat_index, is_bot, result FROM match_players "
        "WHERE match_id = $1 ORDER BY seat_index",
        match_id,
    )
    wins = [player for player in players if player["result"] == "win"]
    assert finished["status"] == "abandoned", finished["status"]
    assert len(wins) == 1, [
        (player["seat_index"], player["is_bot"], player["result"]) for player in players
    ]
    assert wins[0]["is_bot"] is True
    human = next(player for player in players if not player["is_bot"])
    assert human["result"] == "loss"


async def test_forfeit_of_a_third_player_does_not_change_a_true_bid(
    harness: BotHarness,
) -> None:
    humans = [harness.alice, harness.bob, harness.carol]
    thread = await start_match(
        harness,
        "liars_dice",
        creator=harness.alice,
        joiners=[harness.bob, harness.carol],
        settings={"dice_count": 2, "wild_ones": False},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])

    async def _rolled() -> bool:
        try:
            await _hands_from_log(harness, match_id)
            return True
        except AssertionError:
            return False

    await harness.wait_for(_rolled, message="opening roll was not logged")
    hands = await _hands_from_log(harness, match_id)
    seats = await harness.player_seats(match_id)
    by_seat = {seats[user.id]: user for user in humans}
    bidder = await _wait_turn(harness, thread.id, humans)
    bidder_seat = seats[bidder.id]
    actor = by_seat[(bidder_seat + 1) % 3]
    leaver = by_seat[(bidder_seat + 2) % 3]
    leaver_seat = seats[leaver.id]
    face = hands[leaver_seat][0]
    full = sum(dice.count(face) for dice in hands.values())
    without = full - hands[leaver_seat].count(face)
    assert full >= 1
    assert without < full

    public_before = all_public_text(harness, thread.id)
    for human in humans:
        secret = private_blob(human)
        hand_line = next((line for line in secret.splitlines() if "rolled hand" in line), "")
        if hand_line:
            assert hand_line not in public_before, public_before[-1500:]

    await _ld_bid(bidder, thread.id, full, face)
    assert _to_act(harness, thread.id, humans).id == actor.id
    reply = await forfeit(leaver, thread.id)
    assert harness.shows(reply, "match.forfeited"), reply
    board = text(
        next(
            message
            for message in reversed(harness.thread_messages(thread.id))
            if any(button.source == "challenge" for button in buttons(message))
        )
    )
    await _ld_challenge(actor, thread.id)

    async def _resolved() -> bool:
        return any(
            move["source"] == "challenge_resolve" for move in await harness.moves(match_id)
        )

    await harness.wait_for(_resolved, timeout=8, message="challenge never resolved")
    event = next(
        move
        for move in await harness.moves(match_id)
        if move["source"] == "challenge_resolve"
    )
    args = event["arguments"] or {}
    shown = sorted(int(seat) for seat in (args.get("hands") or {}))
    assert args.get("actual_count") == full, (
        args,
        hands,
        "without",
        without,
        "shown",
        shown,
        "board",
        board[-800:],
    )
    assert args.get("is_liar") is False, args
    assert int(args.get("loser")) == seats[actor.id], (args, seats)
    assert seats[leaver.id] in shown, (shown, hands)
