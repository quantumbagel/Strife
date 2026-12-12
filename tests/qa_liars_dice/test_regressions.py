"""Regressions: nobody left at the end, bid ceiling after a mid-round leave, bid menus."""

from __future__ import annotations

import random

from strife.engine.players import Player, Result
from strife.engine.testing import MockContext, ScriptExhausted
from strife.games.liars_dice.game import LiarsDice
from strife.presentation.components import Button, LayoutView, Select
from tests.qa_liars_dice.test_logic import EMOJI, blobs, make_game, rows


class HostLikeContext(MockContext):
    """A scripted ``bid`` with no args is a Submit click on the rendered board.

    The live router starts a click's args from the button payload
    (``strife/routing/router.py``); MockContext does not, so do it here.
    """

    def _take_scripted(self, seat, allowed, view):
        row = self._script_row(self._script_index)
        if row is not None and row[0] == seat and row[1] == "bid" and not row[2]:
            button = _submit_button(view)
            payload = dict(button.payload or {}) if not button.disabled else {}
            self._script[self._script_index] = (seat, "bid", payload)
        return super()._take_scripted(seat, allowed, view)


def _ctx(game: LiarsDice, script: list) -> MockContext:
    return HostLikeContext(game, emoji=EMOJI, script=script)


async def _run(game: LiarsDice, ctx: MockContext):
    """Play until the script runs out. Returns the outcome, or None if still going."""
    try:
        return await game.play(ctx)
    except ScriptExhausted:
        return None


def _events(ctx: MockContext, source: str) -> list[dict]:
    return [m.args for m in ctx.recorded if m.source == source and m.actor_seat is None]


def _select(view: LayoutView, source: str) -> Select | None:
    for row in rows(view):
        for item in row.items:
            if isinstance(item, Select) and item.source == source:
                return item
    return None


def _choices(view: LayoutView, source: str) -> list[str]:
    select = _select(view, source)
    return [] if select is None else [choice.value for choice in select.choices]


def _submit_button(view: LayoutView) -> Button:
    for row in rows(view):
        for item in row.items:
            if isinstance(item, Button) and item.source == "bid":
                return item
    raise AssertionError("no Submit Bid button")


def _submit_disabled(view: LayoutView) -> bool:
    return _submit_button(view).disabled


def _prompts(ctx: MockContext) -> list[LayoutView]:
    """Boards that asked for input (the reveal update after a challenge has no Submit)."""
    found = []
    for view in ctx.updates:
        if any(
            isinstance(item, Button) and item.source == "bid"
            for row in rows(view)
            for item in row.items
        ):
            found.append(view)
    return found


def _check_selects_fit(ctx: MockContext) -> None:
    for view in ctx.updates:
        for row in rows(view):
            for item in row.items:
                if isinstance(item, Select):
                    assert len(item.choices) <= 25, (item.source, len(item.choices))


# Bug 3 ---------------------------------------------------------------------


async def test_both_players_gone_after_a_challenge_ends_with_no_winner() -> None:
    """A calls liar on B's true bid and loses their last die; B leaves at the reveal."""
    game = make_game(2, dice=1, wild=False, start=1, rolls=[3, 6])
    ctx = _ctx(
        game,
        [
            (1, "bid", {"quantity": 1, "value": 6}),
            (0, "challenge", {}),
            # Applied at record_event("challenge_resolve").
            (1, "forfeit", {"removed": True}),
        ],
    )
    # Was RuntimeError (StopIteration from next(iter(set())) in a coroutine).
    outcome = await game.play(ctx)
    assert not game.alive
    assert outcome.results == {0: Result.LOSS, 1: Result.LOSS}
    assert outcome.summary["winner"] is None
    resolved = _events(ctx, "challenge_resolve")[0]
    assert resolved["loser"] == 0 and resolved["is_liar"] is False
    final = await game.final_view(ctx, outcome)
    assert final is not None
    text = "\n".join(blobs(final))
    assert "No one remains" in text, text
    assert "Unknown" not in text
    replay_frame = game.render_replay(ctx, None)
    assert replay_frame is not None
    assert "No one remains" in "\n".join(blobs(replay_frame))


# Bug 4 ---------------------------------------------------------------------


async def test_raise_ceiling_counts_the_dice_of_a_player_who_left_this_round() -> None:
    """3x5 dice. A bids 10x6, C leaves, B may still bid up to the 15 dice in play."""
    game = make_game(3, dice=5, wild=False, start=0, rolls=[6] * 15)
    ctx = _ctx(
        game,
        [
            (0, "bid", {"quantity": 10, "value": 6}),
            # Applied at record_event("bid").
            (2, "forfeit", {"removed": True}),
            (1, "bid", {"quantity": 11, "value": 6}),
            (0, "challenge", {}),
        ],
    )
    await _run(game, ctx)
    bids = [(e["quantity"], e["value"]) for e in _events(ctx, "bid")]
    # Was rejected with "Quantity must be between 1 and 10."
    assert bids[:2] == [(10, 6), (11, 6)], bids
    seat1_board = _prompts(ctx)[1]
    offered = [int(v) for v in _choices(seat1_board, "quantity") if v.isdigit()]
    assert offered == list(range(11, 16)), offered
    resolved = _events(ctx, "challenge_resolve")[0]
    # The leaver's five 6s still count for this round's call, so 11x6 is true.
    assert resolved["actual_count"] == 15 and resolved["is_liar"] is False
    assert resolved["loser"] == 0
    assert 2 in {int(seat) for seat in resolved["hands"]}


def test_ceiling_is_dice_in_play_this_round_and_alive_dice_next_round() -> None:
    game = make_game(3, dice=5, wild=True, start=0, rolls=[])
    game.hands = {0: [2] * 5, 1: [3] * 5, 2: [4] * 5}
    game.alive = {0, 1}
    game.current_bid = (10, 6)
    game.last_bidder = 0
    assert game._dice_in_play() == 15
    assert game._bid_quantities() == list(range(11, 16))
    assert game._validate_bid(15, 6) == (True, None)
    assert not game._is_max_bid()
    game.current_bid = (15, 6)
    assert game._is_max_bid()
    # New round: only the players still in rolled.
    game.hands = {0: [2] * 5, 1: [3] * 5}
    game.current_bid = None
    assert game._dice_in_play() == 10
    assert game._validate_bid(11, 2)[0] is False


# Bug 5a --------------------------------------------------------------------


def _defaults(view: LayoutView, source: str) -> list[str]:
    select = _select(view, source)
    return [] if select is None else [c.value for c in select.choices if c.default]


async def test_face_menu_only_offers_legal_raises_and_submit_waits_for_a_legal_pick() -> (
    None
):
    game = make_game(2, dice=3, wild=False, start=0, rolls=[4, 4, 4, 5, 5, 5])
    ctx = _ctx(
        game,
        [
            (0, "bid", {"quantity": 3, "value": 4}),
            # Seat 1 builds bids the way the live host delivers select picks.
            (1, "quantity", {"value": "2", "values": ["2"]}),  # stale: below 3
            (1, "quantity", {"value": "4", "values": ["4"]}),
            (1, "value", {"value": "2", "values": ["2"]}),  # 4x2 is a raise
            (1, "quantity", {"value": "3", "values": ["3"]}),  # 3x2 is not
            (1, "value", {"value": "4", "values": ["4"]}),  # 3x4 is not
            (1, "value", {"value": "5", "values": ["5"]}),
            (1, "bid", {}),
            (0, "challenge", {}),
        ],
    )
    await _run(game, ctx)
    boards = _prompts(ctx)
    opening, first, stale, at_four, four_twos, at_three, bad_face, ready = boards[:8]

    # Opening: any face opens. The turn starts on the minimum bid, 1x1.
    assert _choices(opening, "value") == ["1", "2", "3", "4", "5", "6"]
    assert (_defaults(opening, "quantity"), _defaults(opening, "value")) == (
        ["1"],
        ["1"],
    )
    assert not _submit_disabled(opening)

    # Over 3x4 the turn starts on 3x5; at quantity 3 only 5 and 6 are offered.
    assert _choices(first, "quantity") == ["3", "4", "5", "6"]
    assert _choices(first, "value") == ["5", "6"]
    assert (_defaults(first, "quantity"), _defaults(first, "value")) == (["3"], ["5"])
    assert "not a legal raise" in "\n".join(blobs(stale))

    # A higher quantity offers every face.
    assert _choices(at_four, "value") == ["1", "2", "3", "4", "5", "6"]
    assert not _submit_disabled(four_twos)

    # Back to 3: the picked 2 no longer beats 3x4, so it is dropped and
    # Submit stays off until a legal face is chosen.
    assert _choices(at_three, "value") == ["5", "6"]
    assert _defaults(at_three, "value") == []
    assert _submit_disabled(at_three)
    assert "not a legal raise" in "\n".join(blobs(bad_face))
    assert _submit_disabled(bad_face)

    assert not _submit_disabled(ready)
    assert _defaults(ready, "value") == ["5"]
    assert _submit_button(ready).payload == {"quantity": 3, "value": 5}
    assert _submit_button(at_three).payload is None

    bids = [(e["quantity"], e["value"]) for e in _events(ctx, "bid")]
    assert bids[:2] == [(3, 4), (3, 5)], bids


async def test_submit_without_picks_bids_the_minimum_raise() -> None:
    game = make_game(2, dice=3, wild=True, start=0, rolls=[4, 4, 4, 5, 5, 5])
    ctx = _ctx(
        game,
        [
            (0, "bid", {}),
            (1, "bid", {}),
            (0, "challenge", {}),
        ],
    )
    await _run(game, ctx)
    bids = [(e["quantity"], e["value"]) for e in _events(ctx, "bid")]
    # Wild ones: 1x2 opens, and the next raise is 1x3.
    assert bids[:2] == [(1, 2), (1, 3)], bids
    # The logged click names the bid, so a replay needs no menu state.
    clicks = [
        m.args for m in ctx.recorded if m.source == "bid" and m.actor_seat is not None
    ]
    assert clicks[:2] == [{"quantity": 1, "value": 2}, {"quantity": 1, "value": 3}]


# Bug 5b --------------------------------------------------------------------


async def test_every_opening_quantity_up_to_36_is_reachable_from_the_menu() -> None:
    game = make_game(6, dice=6, wild=True, start=0, rolls=[2] * 36)
    ctx = _ctx(
        game,
        [
            (0, "quantity", {"value": "page:1", "values": ["page:1"]}),
            (0, "quantity", {"value": "36", "values": ["36"]}),
            (0, "value", {"value": "6", "values": ["6"]}),
            (0, "bid", {}),
            (1, "challenge", {}),
        ],
    )
    await _run(game, ctx)
    _check_selects_fit(ctx)
    first_page, second_page = _prompts(ctx)[:2]
    assert _choices(first_page, "quantity") == [str(n) for n in range(1, 24)] + [
        "page:1"
    ]
    assert _choices(second_page, "quantity") == ["page:0"] + [
        str(n) for n in range(24, 37)
    ]
    assert _events(ctx, "bid")[0] == {"player": 0, "quantity": 36, "value": 6}


async def test_bots_bid_legally_through_the_host_checks_at_a_full_table() -> None:
    """Every seat a bot, 36 dice: MockContext runs the same form/source checks as the host."""
    for seed in range(4):
        for difficulty in ("easy", "medium", "hard"):
            players = [
                Player(
                    seat=seat,
                    user_id=None,
                    display_name=f"B{seat}",
                    is_bot=True,
                    bot_difficulty=difficulty,
                )
                for seat in range(6)
            ]
            game = LiarsDice(
                players,
                {"dice_count": 6, "wild_ones": seed % 2 == 0},
                random.Random(seed),
            )
            game.bot_rng.seed(seed)
            ctx = _ctx(game, [])
            outcome = await game.play(ctx)
            timeouts = [m for m in ctx.recorded if m.source == "timeout"]
            assert not timeouts, (seed, difficulty, timeouts[:3])
            wins = [s for s, r in outcome.results.items() if r == Result.WIN]
            assert wins == [next(iter(game.alive))]
            _check_selects_fit(ctx)
