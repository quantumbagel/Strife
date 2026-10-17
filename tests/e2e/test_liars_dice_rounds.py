"""Liar's Dice rounds when a player leaves mid-bid, and the final replay frame."""

from __future__ import annotations

import pytest

from tests.e2e.test_rules_board_games import (
    _hands_from_log,
    _ld_bid,
    _ld_board,
    _ld_challenge,
    _to_act,
)
from tests.harness.bot import BotHarness
from tests.harness.driver import forfeit, start_match, wait_source
from tests.harness.render import buttons, find_button, refresh_message, text
from tests.harness.users import FakeUser

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]


async def _start(
    harness: BotHarness,
    humans: list[FakeUser],
    *,
    settings: dict,
) -> tuple[int, int]:
    thread = await start_match(
        harness,
        "liars_dice",
        creator=humans[0],
        joiners=humans[1:],
        settings=settings,
    )
    await wait_source(harness, thread.id, "bid")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    return thread.id, int(row["id"])


async def _sources(harness: BotHarness, match_id: int) -> list[dict]:
    return list(await harness.moves(match_id))


def _round_starts(moves: list[dict]) -> int:
    return sum(1 for move in moves if move["source"] == "round_start")


def _player_challenges(moves: list[dict]) -> int:
    return sum(
        1
        for move in moves
        if move["source"] == "challenge" and move["actor_seat"] is not None
    )


def _resolves(moves: list[dict]) -> int:
    return sum(1 for move in moves if move["source"] == "challenge_resolve")


async def test_liars_dice_call_liar_after_the_bidder_leaves_rerolls(
    harness: BotHarness,
) -> None:
    """Three players. The bidder forfeits. Call Liar re-rolls instead of spinning."""
    humans = [harness.alice, harness.bob, harness.carol]
    thread_id, match_id = await _start(
        harness, humans, settings={"dice_count": 2, "wild_ones": False}
    )
    bidder = _to_act(harness, thread_id, humans)
    await _ld_bid(bidder, thread_id, 1, 2)
    caller = _to_act(harness, thread_id, humans)
    assert caller.id != bidder.id
    reply = await forfeit(bidder, thread_id)
    assert harness.shows(reply, "match.forfeited"), reply
    await _ld_challenge(caller, thread_id)

    def _challenge_enabled() -> bool:
        return any(
            button.source == "challenge" and not button.disabled
            for message in harness.thread_messages(thread_id)
            for button in buttons(message)
        )

    async def _rerolled() -> bool:
        moves = await _sources(harness, match_id)
        # The new round's board has no bid yet, so Call Liar is off.
        return (
            _round_starts(moves) >= 2
            and _resolves(moves) == 0
            and not _challenge_enabled()
        )

    await harness.wait_for(
        _rerolled, message="calling liar after the bidder left did not re-roll"
    )
    moves = await _sources(harness, match_id)
    assert _player_challenges(moves) == 1, [m["source"] for m in moves]
    assert _resolves(moves) == 0
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"


async def test_liars_dice_call_liar_after_the_bidder_leaves_awards_the_match(
    harness: BotHarness,
) -> None:
    """Two players. The bidder forfeits. Call Liar gives the match to the player who stayed."""
    humans = [harness.alice, harness.bob]
    thread_id, match_id = await _start(
        harness, humans, settings={"dice_count": 2, "wild_ones": False}
    )
    bidder = _to_act(harness, thread_id, humans)
    await _ld_bid(bidder, thread_id, 1, 2)
    caller = _to_act(harness, thread_id, humans)
    assert caller.id != bidder.id
    reply = await forfeit(bidder, thread_id)
    assert harness.shows(reply, "match.forfeited"), reply
    await _ld_challenge(caller, thread_id)
    finished = await harness.wait_status(match_id, "completed")
    assert finished["status"] == "completed"
    results = await harness.player_results(match_id)
    assert results[caller.id] == "win", results
    assert results[bidder.id] == "loss", results
    moves = await _sources(harness, match_id)
    assert _resolves(moves) == 0, [m["source"] for m in moves]
    replay = await caller.slash(
        "strife", subcommand="replay", match=finished["code"]
    )
    assert harness.shows(replay.text(), "replay.action_label", current=1), replay.text()


def _contribution(hand: list[int], face: int, *, wild: bool) -> int:
    return hand.count(face) + (hand.count(1) if wild and face != 1 else 0)


def _face_they_affect(hand: list[int], *, wild: bool) -> int:
    faces = range(2, 7) if wild else range(1, 7)
    for face in faces:
        if _contribution(hand, face, wild=wild):
            return face
    raise AssertionError(f"hand {hand} affects no legal face")


async def _rolled_hands(harness: BotHarness, match_id: int) -> dict[int, list[int]]:
    async def _ready() -> bool:
        try:
            await _hands_from_log(harness, match_id)
            return True
        except AssertionError:
            return False

    await harness.wait_for(_ready, message="opening roll was not logged")
    return await _hands_from_log(harness, match_id)


async def _challenge_resolved(harness: BotHarness, match_id: int) -> dict:
    async def _done() -> bool:
        return _resolves(await _sources(harness, match_id)) > 0

    await harness.wait_for(_done, message="challenge never resolved")
    return next(
        move
        for move in await _sources(harness, match_id)
        if move["source"] == "challenge_resolve"
    )


async def test_liars_dice_forfeit_keeps_rolled_dice_in_the_bid(
    harness: BotHarness,
) -> None:
    """A player who leaves after the roll still counts toward the outstanding bid."""
    humans = [harness.alice, harness.bob, harness.carol]
    wild = True
    thread_id, match_id = await _start(
        harness, humans, settings={"dice_count": 2, "wild_ones": wild}
    )
    hands = await _rolled_hands(harness, match_id)
    seats = await harness.player_seats(match_id)
    by_seat = {seats[user.id]: user for user in humans}
    bidder = _to_act(harness, thread_id, humans)
    bidder_seat = seats[bidder.id]
    caller = by_seat[(bidder_seat + 1) % 3]
    leaver = by_seat[(bidder_seat + 2) % 3]
    face = _face_they_affect(hands[seats[leaver.id]], wild=wild)
    full = sum(_contribution(dice, face, wild=wild) for dice in hands.values())
    without = full - _contribution(hands[seats[leaver.id]], face, wild=wild)
    assert without < full
    await _ld_bid(bidder, thread_id, full, face)
    assert _to_act(harness, thread_id, humans).id == caller.id
    reply = await forfeit(leaver, thread_id)
    assert harness.shows(reply, "match.forfeited"), reply
    await _ld_challenge(caller, thread_id)
    event = await _challenge_resolved(harness, match_id)
    args = event["arguments"] or {}
    shown = {int(seat) for seat in (args.get("hands") or {})}
    assert args.get("actual_count") == full, (args, hands, without)
    assert args.get("is_liar") is False, args
    assert int(args.get("loser")) == seats[caller.id], args
    assert seats[leaver.id] in shown, (shown, hands)


async def test_liars_dice_forfeit_on_your_turn_keeps_your_dice_in_the_bid(
    harness: BotHarness,
) -> None:
    """Quitting on your own turn does not pull the dice you rolled out of the bid."""
    humans = [harness.alice, harness.bob, harness.carol]
    wild = False
    thread_id, match_id = await _start(
        harness, humans, settings={"dice_count": 2, "wild_ones": wild}
    )
    hands = await _rolled_hands(harness, match_id)
    seats = await harness.player_seats(match_id)
    by_seat = {seats[user.id]: user for user in humans}
    bidder = _to_act(harness, thread_id, humans)
    bidder_seat = seats[bidder.id]
    quitter = by_seat[(bidder_seat + 1) % 3]
    caller = by_seat[(bidder_seat + 2) % 3]
    face = _face_they_affect(hands[seats[quitter.id]], wild=wild)
    full = sum(_contribution(dice, face, wild=wild) for dice in hands.values())
    assert _contribution(hands[seats[quitter.id]], face, wild=wild) > 0
    await _ld_bid(bidder, thread_id, full, face)
    assert _to_act(harness, thread_id, humans).id == quitter.id
    reply = await forfeit(quitter, thread_id)
    assert harness.shows(reply, "match.forfeited"), reply

    async def _caller_to_act() -> bool:
        try:
            return _to_act(harness, thread_id, humans).id == caller.id
        except AssertionError:
            return False

    await harness.wait_for(_caller_to_act, message="turn never passed the player who left")
    await _ld_challenge(caller, thread_id)
    event = await _challenge_resolved(harness, match_id)
    args = event["arguments"] or {}
    shown = {int(seat) for seat in (args.get("hands") or {})}
    assert args.get("actual_count") == full, args
    assert args.get("is_liar") is False, args
    assert int(args.get("loser")) == seats[caller.id], args
    assert seats[quitter.id] in shown, shown


def _dice_counts(arguments: dict | None) -> dict[int, int]:
    raw = (arguments or {}).get("dice_counts") or {}
    return {int(seat): int(count) for seat, count in raw.items()}


async def test_liars_dice_replacement_bid_after_the_bidder_leaves_rerolls(
    harness: BotHarness,
) -> None:
    """A higher bid after the bidder leaves does not replace the bid or drop a die."""
    humans = [harness.alice, harness.bob, harness.carol]
    thread_id, match_id = await _start(
        harness, humans, settings={"dice_count": 2, "wild_ones": False}
    )
    bidder = _to_act(harness, thread_id, humans)
    await _ld_bid(bidder, thread_id, 1, 6)
    caller = _to_act(harness, thread_id, humans)
    assert caller.id != bidder.id
    reply = await forfeit(bidder, thread_id)
    assert harness.shows(reply, "match.forfeited"), reply
    await _ld_bid(caller, thread_id, 2, 2)

    async def _rerolled() -> bool:
        moves = await _sources(harness, match_id)
        starts = [move for move in moves if move["source"] == "round_start"]
        if len(starts) < 2:
            return False
        accepted = [
            move for move in moves if move["source"] == "bid" and move["actor_seat"] is None
        ]
        return not any(
            (move["arguments"] or {}).get("quantity") == 2
            and (move["arguments"] or {}).get("value") == 2
            for move in accepted
        )

    await harness.wait_for(
        _rerolled, message="a bid after the bidder left was not thrown out"
    )
    moves = await _sources(harness, match_id)
    accepted = [
        move for move in moves if move["source"] == "bid" and move["actor_seat"] is None
    ]
    assert [
        ((move["arguments"] or {}).get("quantity"), (move["arguments"] or {}).get("value"))
        for move in accepted
    ] == [(1, 6)]
    starts = [move for move in moves if move["source"] == "round_start"]
    before = _dice_counts(starts[0]["arguments"])
    after = _dice_counts(starts[1]["arguments"])
    seats = await harness.player_seats(match_id)
    assert set(after) == set(before) - {seats[bidder.id]}
    assert all(after[seat] == before[seat] for seat in after)
    assert _resolves(moves) == 0
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"


async def test_liars_dice_takeover_bot_stops_calling_liar_after_the_bidder_leaves(
    boot,
) -> None:
    """The bidder forfeits on a max bid. The takeover bot must not challenge forever."""
    harness = await boot(
        games={"liars_dice": {"turn_timeout_seconds": 2}},
        defaults={"turn_timeout_seconds": 2, "play_hang_seconds": 20},
    )
    humans = [harness.alice, harness.bob, harness.carol]
    thread_id, match_id = await _start(
        harness, humans, settings={"dice_count": 2, "wild_ones": False}
    )
    bidder = _to_act(harness, thread_id, humans)
    await _ld_bid(bidder, thread_id, 6, 6)
    await wait_source(harness, thread_id, "challenge")
    reply = await forfeit(bidder, thread_id)
    assert harness.shows(reply, "match.forfeited"), reply
    seen = {"challenges": 0, "starts": 0}

    async def _settled() -> bool:
        moves = await _sources(harness, match_id)
        seen["challenges"] = _player_challenges(moves)
        seen["starts"] = _round_starts(moves)
        return seen["starts"] >= 2 or seen["challenges"] >= 5

    await harness.wait_for(
        _settled,
        timeout=12.0,
        message="bidder forfeit never re-rolled and never spun",
    )
    assert seen["starts"] >= 2, seen
    assert seen["challenges"] < 5, seen


async def test_liars_dice_final_replay_frame_says_who_won(
    harness: BotHarness,
) -> None:
    """The last replay frame uses the finished board, not the next bidding prompt."""
    humans = [harness.alice, harness.bob]
    thread_id, match_id = await _start(
        harness, humans, settings={"dice_count": 2, "wild_ones": False}
    )
    for _step in range(8):
        row = await harness.match_row(match_id=match_id)
        if row is not None and row["status"] != "live":
            break
        actor = _to_act(harness, thread_id, humans)
        board = _ld_board(harness, thread_id)
        before = text(board)
        logged = len(await _sources(harness, match_id))
        challenge = next(b for b in buttons(board) if b.source == "challenge")
        if challenge.disabled:
            await _ld_bid(actor, thread_id, 1, 1)
        else:
            await _ld_challenge(actor, thread_id)

        async def _moved(before: str = before, logged: int = logged) -> bool:
            current = await harness.match_row(match_id=match_id)
            if current is not None and current["status"] != "live":
                return True
            if len(await _sources(harness, match_id)) <= logged:
                return False
            try:
                fresh = _ld_board(harness, thread_id)
            except AssertionError:
                return False
            return text(fresh) != before

        await harness.wait_for(_moved, message="liars dice action did not advance")
    else:
        raise AssertionError("two-player liar's dice never finished")

    finished = await harness.wait_status(match_id, "completed")
    results = await harness.player_results(match_id)
    winner = next(user for user in humans if results[user.id] == "win")

    async def _winner_on_board() -> bool:
        current = await harness.match_row(match_id=match_id)
        if current is None or not current["board_message_id"]:
            return False
        payload = harness.discord.get_message(int(current["board_message_id"]))
        return payload is not None and winner.mention in text(payload)

    await harness.wait_for(
        _winner_on_board, message="finished board never named the winner"
    )
    current = await harness.match_row(match_id=match_id)
    assert current is not None and current["board_message_id"]
    payload = harness.discord.get_message(int(current["board_message_id"]))
    assert payload is not None
    header = next(
        line
        for line in text(payload).splitlines()
        if line.startswith("###") and winner.mention in line
    )
    replay = await winner.slash("strife", subcommand="replay", match=finished["code"])
    view = replay.view()
    if not find_button(view, source="last").disabled:
        await winner.click(view, source="last")
        view = refresh_message(harness, view)
    blob = text(view)
    assert header in blob, blob
    assert harness.shows(blob, "replay.action_label_detail", label="Final"), blob
    assert "to bid" not in blob, blob
