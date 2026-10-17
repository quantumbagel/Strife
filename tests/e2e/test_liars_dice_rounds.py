"""Liar's Dice rounds when the bidder leaves mid-bid."""

from __future__ import annotations

import pytest

from tests.e2e.test_rules_board_games import _ld_bid, _ld_challenge, _to_act
from tests.harness.bot import BotHarness
from tests.harness.driver import forfeit, start_match, wait_source
from tests.harness.render import buttons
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


