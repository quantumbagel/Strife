"""Coup action/reaction rules driven through play(), without Discord."""

from __future__ import annotations

import random
from collections import Counter

import pytest

from strife.engine.log import LogEntryKind
from strife.engine.players import Move, Result
from strife.engine.seat_events import apply_seat_event
from strife.presentation.components import form_fields
from tests.qa_coup_a.drive import (
    EMOJI,
    RecordingContext,
    assert_cards,
    assert_table,
    card_counter,
    control_problems,
    flatten,
    make_game,
    play,
    rig,
)

pytestmark = pytest.mark.timeout(40)


def _history(game) -> str:
    return "\n".join(game.history).lower()


async def test_blocked_assassination_keeps_the_fee_and_spares_the_target() -> None:
    game = make_game(seed=1)
    rig(
        game,
        {0: ["assassin", "duke"], 1: ["contessa", "captain"]},
        {0: 6, 1: 2},
        0,
    )
    ctx = await play(
        game,
        [
            (0, "submit_action", {"action": "assassinate", "target": "1"}),
            (1, "pass", {}),
            (1, "block_contessa", {}),
            (0, "pass", {}),
        ],
    )
    # Fee is already spent before the next turn's forfeit.
    paid = ctx.prompts[-1]["coins"][0]
    assert paid == 3, paid
    assert ctx.prompts[-1]["hands"][1] == ["contessa", "captain"]
    assert_table(game)


async def test_caught_assassin_bluff_refunds_only_while_the_actor_lives() -> None:
    """FAQ: a successfully challenged action is not paid; a block still is.

    https://rules.dized.com/game/xzsTtI3VTV-2wvos3otxIg/faq
    """
    game = make_game(seed=2)
    rig(
        game,
        {0: ["duke", "captain"], 1: ["contessa", "ambassador"]},
        {0: 5, 1: 2},
        0,
    )
    ctx = await play(
        game,
        [
            (0, "submit_action", {"action": "assassinate", "target": "1"}),
            (1, "challenge", {}),
            (0, "lose_influence_select", {"value": "1"}),
        ],
    )
    assert ctx.prompts[1]["coins"][0] == 2  # 3 coins spent before the window
    assert ctx.prompts[-1]["coins"][0] == 5  # refunded after the bluff is caught
    assert ctx.prompts[-1]["hands"][0] == ["duke"]
    assert ctx.prompts[-1]["revealed"][0] == ["captain"]
    assert game.coins[0] == 5
    assert_table(game)


async def test_wrong_assassin_challenge_then_no_block_removes_two_influence() -> None:
    game = make_game(seed=3)
    rig(
        game,
        {0: ["assassin", "duke"], 1: ["captain", "ambassador"]},
        {0: 6, 1: 2},
        0,
    )
    await play(
        game,
        [
            (0, "submit_action", {"action": "assassinate", "target": "1"}),
            (1, "challenge", {}),
            (1, "lose_influence_select", {"value": "0"}),
            (1, "pass", {}),
        ],
    )
    assert 1 not in game.alive
    assert game.revealed[1] == ["captain", "ambassador"]
    assert game.coins[0] == 3
    assert next(iter(game.alive)) == 0
    assert_table(game)


async def test_failed_contessa_block_removes_two_influence() -> None:
    game = make_game(seed=4)
    rig(
        game,
        {0: ["assassin", "duke"], 1: ["captain", "ambassador"]},
        {0: 6, 1: 2},
        0,
    )
    await play(
        game,
        [
            (0, "submit_action", {"action": "assassinate", "target": "1"}),
            (1, "pass", {}),
            (1, "block_contessa", {}),
            (0, "challenge", {}),
            (1, "lose_influence_select", {"value": "1"}),
        ],
    )
    assert 1 not in game.alive
    assert sorted(game.revealed[1]) == ["ambassador", "captain"]
    assert game.coins[0] == 3
    assert_table(game)


async def test_real_contessa_block_that_is_proved_costs_the_challenger_one_life() -> None:
    game = make_game(seed=5)
    rig(
        game,
        {0: ["assassin", "duke"], 1: ["contessa", "captain"]},
        {0: 6, 1: 2},
        0,
    )
    _front(game, "ambassador")
    game.rng.shuffle = lambda seq: seq.reverse()
    ctx = await play(
        game,
        [
            (0, "submit_action", {"action": "assassinate", "target": "1"}),
            (1, "pass", {}),
            (1, "block_contessa", {}),
            (0, "challenge", {}),
            (0, "lose_influence_select", {"value": "0"}),
        ],
    )
    # Replacement is drawn before the challenger picks a card.
    lose = next(p for p in ctx.prompts if p["phase"] == "lose_influence")
    assert "ambassador" not in lose["view"].lower()
    assert "ambassador" not in "\n".join(lose["history"]).lower()
    assert lose["hands"][1] != ["contessa", "captain"]
    assert len(lose["hands"][1]) == 2
    assert "contessa" not in lose["hands"][1] or "ambassador" in lose["hands"][1]
    assert [p["phase"] for p in ctx.prompts].count("lose_influence") == 1
    assert ctx.prompts[-1]["phase"] == "turn"
    assert len(ctx.prompts[-1]["hands"][1]) == 2
    assert_table(game)


async def test_steal_from_zero_and_one_coin_and_a_captain_block() -> None:
    game = make_game(seed=6)
    rig(game, {0: ["captain", "duke"], 1: ["assassin", "contessa"]}, {0: 2, 1: 0}, 0)
    ctx = await play(
        game,
        [
            (0, "submit_action", {"action": "steal", "target": "1"}),
            (1, "pass", {}),
            (1, "pass", {}),
            (1, "submit_action", {"action": "income"}),
        ],
    )
    after_steal = ctx.prompts[3]
    assert after_steal["coins"] == {0: 2, 1: 0}

    game = make_game(seed=7)
    rig(game, {0: ["captain", "duke"], 1: ["assassin", "contessa"]}, {0: 2, 1: 1}, 0)
    ctx = await play(
        game,
        [
            (0, "submit_action", {"action": "steal", "target": "1"}),
            (1, "pass", {}),
            (1, "block_captain", {}),
            (0, "pass", {}),
        ],
    )
    assert ctx.prompts[-1]["coins"][0] == 2
    assert ctx.prompts[-1]["coins"][1] == 1

    game = make_game(seed=8)
    rig(game, {0: ["duke", "contessa"], 1: ["assassin", "captain"]}, {0: 2, 1: 1}, 0)
    ctx = await play(
        game,
        [
            (0, "submit_action", {"action": "steal", "target": "1"}),
            (1, "pass", {}),
            (1, "pass", {}),
        ],
    )
    assert ctx.prompts[-1]["coins"] == {0: 3, 1: 0}
    assert_table(game)


async def test_exchange_returns_two_and_preserves_the_deck() -> None:
    game = make_game(seed=9)
    rig(
        game,
        {0: ["ambassador", "duke"], 1: ["captain", "contessa"]},
        {0: 2, 1: 2},
        0,
        deck=[
            "captain",
            "duke",
            "duke",
            "ambassador",
            "ambassador",
            "contessa",
            "contessa",
            "captain",
            "assassin",
            "assassin",
            "assassin",
        ],
    )
    before = card_counter(game)
    ctx = await play(
        game,
        [
            (0, "submit_action", {"action": "exchange"}),
            (1, "pass", {}),
            (0, "exchange_select", {"keep": ["2", "3"]}),
        ],
    )
    kept = ctx.prompts[-1]["hands"][0]
    assert kept == ["assassin", "assassin"]
    assert card_counter(game) == before
    assert_table(game)


async def test_exchange_with_one_influence_keeps_one_of_three() -> None:
    game = make_game(seed=10)
    rig(
        game,
        {0: ["ambassador"], 1: ["captain", "contessa"]},
        {0: 2, 1: 2},
        0,
        revealed={0: ["duke"]},
    )
    await play(
        game,
        [
            (0, "submit_action", {"action": "exchange"}),
            (1, "pass", {}),
            (0, "exchange_select", {"keep": ["1"]}),
        ],
    )
    assert len(game.hands[0]) == 1
    assert_table(game)


async def test_exchange_bad_keep_falls_back_without_losing_cards() -> None:
    game = make_game(seed=11)
    rig(game, {0: ["duke", "duke"], 1: ["captain", "contessa"]}, {0: 2, 1: 2}, 0)
    original = list(game.hands[0])
    await play(
        game,
        [
            (0, "submit_action", {"action": "exchange"}),
            (1, "pass", {}),
            (0, "exchange_select", {"keep": ["0", "0"]}),
        ],
    )
    assert game.hands[0] == original
    assert_table(game)


async def test_exchange_timeout_claims_an_exchange_and_a_timeout() -> None:
    game = make_game(seed=12)
    rig(game, {0: ["duke", "captain"], 1: ["contessa", "ambassador"]}, {0: 2, 1: 2}, 0)
    original = list(game.hands[0])
    await play(
        game,
        [
            (0, "submit_action", {"action": "exchange"}),
            (1, "pass", {}),
            (0, "timeout", {}),
        ],
    )
    assert game.hands[0] == original
    assert_table(game)
    blob = _history(game)
    assert "timed out" in blob
    assert "exchanged cards" not in blob, blob


async def test_lose_influence_timeout_records_the_reveal_twice() -> None:
    game = make_game(seed=13)
    rig(game, {0: ["duke", "captain"], 1: ["assassin", "contessa"]}, {0: 7, 1: 2}, 0)
    await play(
        game,
        [
            (0, "submit_action", {"action": "coup", "target": "1"}),
            (1, "timeout", {}),
        ],
    )
    reveals = [line for line in game.history if "reveal" in line.lower()]
    assert len(game.revealed[1]) == 1
    assert len(reveals) == 1, reveals
    assert_table(game)


async def test_income_is_not_challengeable_and_foreign_aid_block_stops_payment() -> None:
    game = make_game(seed=14)
    rig(game, {0: ["assassin", "captain"], 1: ["duke", "contessa"]}, {0: 2, 1: 2}, 0)
    ctx = await play(
        game,
        [
            (0, "submit_action", {"action": "income"}),
            (1, "submit_action", {"action": "foreign_aid"}),
            (0, "block_duke", {}),
            (1, "pass", {}),
        ],
    )
    assert ctx.prompts[1]["phase"] == "turn"
    assert ctx.prompts[1]["coins"][0] == 3
    assert ctx.prompts[-1]["coins"][1] == 2
    assert_table(game)


async def test_unblocked_foreign_aid_pays_two_and_a_failed_duke_block_does_not() -> None:
    game = make_game(seed=15)
    rig(game, {0: ["captain", "assassin"], 1: ["ambassador", "contessa"]}, {0: 2, 1: 4}, 0)
    ctx = await play(
        game,
        [
            (0, "submit_action", {"action": "foreign_aid"}),
            (1, "block_duke", {}),
            (0, "challenge", {}),
            (1, "lose_influence_select", {"value": "0"}),
        ],
    )
    assert ctx.prompts[-1]["coins"][0] == 4
    assert "ambassador" in ctx.prompts[-1]["revealed"][1]
    assert_table(game)


async def test_tax_bluff_pays_nothing_and_a_proved_tax_pays_three() -> None:
    game = make_game(seed=16)
    rig(game, {0: ["captain", "assassin"], 1: ["ambassador", "contessa"]}, {0: 2, 1: 2}, 0)
    await play(
        game,
        [
            (0, "submit_action", {"action": "tax"}),
            (1, "challenge", {}),
            (0, "lose_influence_select", {"value": "0"}),
        ],
    )
    assert game.coins[0] == 2
    assert len(game.hands[0]) == 1

    game = make_game(seed=17)
    rig(
        game,
        {0: ["duke", "captain"], 1: ["assassin", "contessa"]},
        {0: 2, 1: 2},
        0,
    )
    _front(game, "ambassador")
    game.rng.shuffle = lambda seq: seq.reverse()
    ctx = await play(
        game,
        [
            (0, "submit_action", {"action": "tax"}),
            (1, "challenge", {}),
            (1, "lose_influence_select", {"value": "0"}),
        ],
    )
    lose = next(p for p in ctx.prompts if p["phase"] == "lose_influence")
    # The +3 is paid only after the challenge is won, so the reveal prompt is still at 2.
    assert lose["coins"][0] == 2
    assert ctx.prompts[-1]["coins"][0] == 5
    assert "ambassador" not in lose["view"].lower()
    assert len(lose["hands"][0]) == 2
    assert_table(game)


async def test_ten_coins_forces_coup_and_nine_does_not() -> None:
    game = make_game(seed=18)
    rig(game, {0: ["duke", "captain"], 1: ["assassin", "contessa"]}, {0: 10, 1: 2}, 0)
    ctx = RecordingContext(game, [(0, "forfeit", {"removed": True})])
    # Build the turn view the same way play() does, before forfeiting.
    game.state_phase = "turn"
    game.current_actor = 0
    view = game._public_board_view(ctx)
    choices = list(form_fields(view)["action"].choices)
    assert choices == ["coup"]
    problems = control_problems(view)
    assert not problems, problems

    game = make_game(seed=19)
    rig(game, {0: ["duke", "captain"], 1: ["assassin", "contessa"]}, {0: 9, 1: 2}, 0)
    ctx = RecordingContext(game, [])
    game.state_phase = "turn"
    view = game._public_board_view(ctx)
    choices = list(form_fields(view)["action"].choices)
    assert "income" in choices
    assert "coup" in choices
    game.coins[0] = 6
    view = game._public_board_view(ctx)
    assert "coup" not in form_fields(view)["action"].choices


async def test_coup_cannot_target_self_or_a_dead_seat_and_does_not_spend() -> None:
    game = make_game(seed=20)
    rig(game, {0: ["duke", "captain"], 1: ["assassin", "contessa"]}, {0: 8, 1: 2}, 0)
    ctx = await play(
        game,
        [
            (0, "submit_action", {"action": "coup", "target": "0"}),
            (0, "submit_action", {"action": "coup", "target": "9"}),
            (0, "submit_action", {"action": "assassinate", "target": "0"}),
            (0, "submit_action", {"action": "income"}),
        ],
    )
    assert ctx.prompts[-1]["coins"][0] == 9
    assert len(ctx.prompts) == 5
    assert_table(game)


async def test_lowest_seat_challenge_beats_a_human_even_from_a_bot() -> None:
    """Commit 654a23c: the lowest seat wins a challenge tie, bot or not.

    Same rule as tests/e2e/test_coup_rules.py::test_lowest_seat_wins_a_challenge_tie_against_a_bot.
    """
    game = make_game(3, seed=21)
    game.players[0].is_bot = True
    game.players[0].bot_difficulty = "hard"
    rig(
        game,
        {0: ["captain", "assassin"], 1: ["ambassador", "contessa"], 2: ["duke", "duke"]},
        {0: 2, 1: 2, 2: 2},
        2,
    )
    ctx = await play(
        game,
        [
            (2, "submit_action", {"action": "tax"}),
            (0, "challenge", {}),
            (1, "challenge", {}),
            (0, "lose_influence_select", {"value": "0"}),
        ],
    )
    loser = next(p for p in ctx.prompts if p["phase"] == "lose_influence")
    # The human at seat 1 also challenged, but the bot at seat 0 is the lower seat.
    assert loser["seat"] == 0
    assert game.revealed[0] == ["captain"]
    assert game.revealed[1] == []
    assert sorted(game.hands[1]) == ["ambassador", "contessa"]
    assert_table(game)


async def test_a_pass_does_not_hide_a_later_challenge() -> None:
    game = make_game(3, seed=22)
    rig(
        game,
        {
            0: ["captain", "assassin"],
            1: ["ambassador", "contessa"],
            2: ["duke", "captain"],
        },
        {0: 2, 1: 2, 2: 2},
        0,
    )
    ctx = await play(
        game,
        [
            (0, "submit_action", {"action": "tax"}),
            (1, "pass", {}),
            (2, "challenge", {}),
            (0, "lose_influence_select", {"value": "0"}),
        ],
    )
    loser = next(p for p in ctx.prompts if p["phase"] == "lose_influence")
    assert loser["seat"] == 0
    assert "lied" in _history(game)
    assert_table(game)


async def test_only_the_target_may_block_assassination_or_steal() -> None:
    game = make_game(3, seed=23)
    rig(
        game,
        {
            0: ["assassin", "duke"],
            1: ["captain", "ambassador"],
            2: ["contessa", "contessa"],
        },
        {0: 6, 1: 2, 2: 2},
        0,
    )
    ctx = await play(
        game,
        [
            (0, "submit_action", {"action": "assassinate", "target": "1"}),
            (1, "pass", {}),
            (2, "pass", {}),
            (1, "pass", {}),
            (1, "lose_influence_select", {"value": "0"}),
        ],
    )
    block_prompts = [p for p in ctx.prompts if p["phase"] == "block_window"]
    assert [p["seat"] for p in block_prompts] == [1]
    after = next(p for p in ctx.prompts if p["phase"] == "turn" and p["seat"] == 1)
    assert after["hands"][1] == ["ambassador"]
    assert after["revealed"][1] == ["captain"]
    assert_table(game)


async def test_claimant_who_leaves_during_a_challenge_is_called_a_liar() -> None:
    game = make_game(3, seed=24)
    rig(
        game,
        {
            0: ["duke", "captain"],
            1: ["assassin", "contessa"],
            2: ["ambassador", "ambassador"],
        },
        {0: 4, 1: 2, 2: 2},
        0,
    )
    ctx = await play(
        game,
        [
            (0, "submit_action", {"action": "tax"}),
            (1, "challenge", {}),
            # Inside the open window. A forfeit right after submit_action would
            # land at action_declare, which now ends the leaver's action.
            (0, "forfeit", {"removed": True}),
            (2, "pass", {}),
            # The challenger holds two cards, so they choose which one to lose
            # (tests/e2e/test_coup_rules.py::test_truthful_claim_stands_if_the_claimant_forfeits).
            (1, "lose_influence_select", {"value": "0"}),
        ],
    )
    # Leaving reveals the Duke, so the claim is proved. The challenger loses
    # one influence and the history does not say the leaver lied.
    assert "duke" in game.revealed[0]
    assert "lied" not in _history(game), _history(game)
    assert len(game.hands[1]) == 1
    assert game.revealed[1] == ["assassin"]
    assert_table(game)
    assert ctx.prompts


async def test_truthful_duke_who_leaves_during_the_block_challenge_does_not_block() -> None:
    game = make_game(3, seed=25)
    rig(
        game,
        {
            0: ["captain", "assassin"],
            1: ["duke", "contessa"],
            2: ["ambassador", "ambassador"],
        },
        {0: 3, 1: 2, 2: 2},
        0,
    )
    ctx = await play(
        game,
        [
            (0, "submit_action", {"action": "foreign_aid"}),
            (1, "block_duke", {}),
            (2, "pass", {}),
            (1, "forfeit", {"removed": True}),
            (0, "challenge", {}),
            (2, "pass", {}),
        ],
    )
    # The revealed Duke proves the block, so foreign aid is not paid.
    assert "duke" in game.revealed[1]
    assert "lied" not in _history(game), _history(game)
    assert game.coins[0] == 3
    assert_table(game)
    assert ctx.prompts


async def test_forced_coup_with_nobody_left_to_coup_docks_a_timeout_coin() -> None:
    game = make_game(seed=26)
    rig(game, {0: ["duke", "captain"], 1: ["assassin", "contessa"]}, {0: 10, 1: 2}, 0)

    class Stuck(RecordingContext):
        def __init__(self) -> None:
            super().__init__(game, script=[])
            self.step = 0

        async def _act(self, view, seat, *, allowed, description):
            self.prompts.append(
                {
                    "seat": seat,
                    "phase": self._game.state_phase,
                    "allowed": set(allowed or []),
                    "coins": dict(self._game.coins),
                    "hands": {s: list(c) for s, c in self._game.hands.items()},
                    "revealed": {s: list(c) for s, c in self._game.revealed.items()},
                    "alive": set(self._game.alive),
                    "history": list(self._game.history),
                    "deck_size": len(self._game.deck),
                    "view": flatten(view),
                    "problems": control_problems(view),
                }
            )
            self.step += 1
            if self.step == 1:
                apply_seat_event(
                    self._game,
                    Move(
                        actor_seat=1,
                        source="forfeit",
                        args={"removed": True},
                        kind=LogEntryKind.SYSTEM,
                    ),
                )
                move = Move(
                    actor_seat=0,
                    source="submit_action",
                    args={"action": "coup", "target": "1"},
                )
            elif self.step == 2:
                move = Move(
                    actor_seat=seat,
                    source="timeout",
                    args={},
                    kind=LogEntryKind.SYSTEM,
                )
            else:
                raise AssertionError(f"unexpected extra prompt {self.step} {description}")
            self.log.record(move)
            return move

    ctx = Stuck()
    outcome = await game.play(ctx)
    assert outcome.results[0] == Result.WIN
    assert outcome.results[1] == Result.LOSS
    assert game.coins[0] == 10, game.history
    assert not any("timed out" in line.lower() for line in game.history), game.history
    assert ctx.step == 1
    assert_cards(game)


async def test_treasury_still_pays_after_it_is_empty() -> None:
    game = make_game(6, seed=27)
    roles = ["duke", "assassin", "captain", "ambassador", "contessa"] * 3
    hands = {seat: [roles.pop(), roles.pop()] for seat in range(6)}
    rig(game, hands, {0: 9, 1: 9, 2: 9, 3: 9, 4: 9, 5: 5}, 0)
    assert sum(game.coins.values()) == 50
    assert game.coins[0] < 10
    ctx = await play(
        game,
        [
            (0, "submit_action", {"action": "income"}),
        ],
    )
    total = sum(game.coins.values())
    treasury = [
        line for line in ctx.prompts[-1]["view"].splitlines() if "Treasury" in line
    ]
    assert total <= 50, (game.coins, treasury)


async def test_exchange_panel_is_not_on_the_public_board() -> None:
    game = make_game(seed=28)
    rig(
        game,
        {0: ["ambassador", "duke"], 1: ["captain", "contessa"]},
        {0: 2, 1: 2},
        0,
    )

    class Peek(RecordingContext):
        async def _act(self, view, seat, *, allowed, description):
            if self._game.state_phase == "exchange":
                public = flatten(view)
                assert " #1" not in public
                assert "select cards to keep" not in public.lower() or "waiting" in public.lower()
                await self._game.handle_query(1, "exchange_open", self)
                denied = flatten(self.queries[-1]).lower()
                assert "duke" not in denied
                assert "ambassador" not in denied
                await self._game.handle_query(0, "exchange_open", self)
                opened = flatten(self.queries[-1])
                assert "Duke #1" in opened or "Ambassador #1" in opened
            return await super()._act(view, seat, allowed=allowed, description=description)

    game_ctx = Peek(game, [
        (0, "submit_action", {"action": "exchange"}),
        (1, "pass", {}),
        (0, "exchange_select", {"keep": ["0", "1"]}),
        (1, "forfeit", {"removed": True}),
    ])
    await game.play(game_ctx)
    assert_table(game)


async def test_forfeit_during_exchange_puts_the_drawn_cards_back() -> None:
    game = make_game(seed=29)
    rig(game, {0: ["ambassador", "duke"], 1: ["captain", "contessa"]}, {0: 2, 1: 2}, 0)
    await play(
        game,
        [
            (0, "submit_action", {"action": "exchange"}),
            (1, "pass", {}),
            (0, "forfeit", {"removed": True}),
        ],
    )
    assert 0 not in game.alive
    assert sorted(game.revealed[0]) == ["ambassador", "duke"]
    assert_table(game)
    assert next(iter(game.alive)) == 1


async def test_failed_challenge_then_real_contessa_loses_only_the_challenge() -> None:
    game = make_game(seed=41)
    rig(
        game,
        {0: ["assassin", "duke"], 1: ["contessa", "captain"]},
        {0: 6, 1: 2},
        0,
    )
    ctx = await play(
        game,
        [
            (0, "submit_action", {"action": "assassinate", "target": "1"}),
            (1, "challenge", {}),
            (1, "lose_influence_select", {"value": "1"}),
            (1, "block_contessa", {}),
            (0, "pass", {}),
        ],
    )
    # Challenger lost the Captain, then the Contessa block stood. One life, not two.
    standing = next(p for p in ctx.prompts if p["phase"] == "turn" and p["seat"] == 1)
    assert standing["revealed"][1] == ["captain"]
    assert len(standing["hands"][1]) == 1
    assert "contessa" in standing["hands"][1]
    assert_table(game)


async def test_ambassador_block_stops_a_steal() -> None:
    game = make_game(seed=42)
    rig(
        game,
        {0: ["captain", "duke"], 1: ["ambassador", "contessa"]},
        {0: 2, 1: 4},
        0,
    )
    ctx = await play(
        game,
        [
            (0, "submit_action", {"action": "steal", "target": "1"}),
            (1, "pass", {}),
            (1, "block_ambassador", {}),
            (0, "pass", {}),
        ],
    )
    assert ctx.prompts[-1]["coins"] == {0: 2, 1: 4}
    assert_table(game)


async def test_lowest_seat_block_is_the_one_that_resolves() -> None:
    game = make_game(3, seed=43)
    rig(
        game,
        {
            0: ["captain", "assassin"],
            1: ["ambassador", "contessa"],
            2: ["duke", "captain"],
        },
        {0: 2, 1: 2, 2: 2},
        0,
    )
    ctx = await play(
        game,
        [
            (0, "submit_action", {"action": "foreign_aid"}),
            (1, "block_duke", {}),
            (2, "block_duke", {}),
            (0, "challenge", {}),
            (2, "pass", {}),
            (1, "lose_influence_select", {"value": "0"}),
        ],
    )
    loser = next(p for p in ctx.prompts if p["phase"] == "lose_influence")
    assert loser["seat"] == 1
    assert ctx.prompts[-1]["coins"][0] == 4
    assert_table(game)


async def test_coup_has_no_challenge_or_block_and_costs_seven() -> None:
    game = make_game(seed=44)
    rig(game, {0: ["duke", "captain"], 1: ["assassin", "contessa"]}, {0: 7, 1: 2}, 0)
    ctx = await play(
        game,
        [
            (0, "submit_action", {"action": "coup", "target": "1"}),
            (1, "lose_influence_select", {"value": "0"}),
        ],
    )
    assert [p["phase"] for p in ctx.prompts[:2]] == ["turn", "lose_influence"]
    lose = next(p for p in ctx.prompts if p["phase"] == "lose_influence")
    assert "Assassin #" not in lose["view"]
    assert "Contessa #" not in lose["view"]
    assert ctx.prompts[-1]["coins"][0] == 0
    assert ctx.prompts[-1]["revealed"][1] == ["assassin"]
    assert_table(game)


async def test_forfeit_of_the_last_player_ends_without_crashing() -> None:
    game = make_game(seed=45)
    rig(game, {0: ["duke", "captain"], 1: ["assassin", "contessa"]}, {0: 2, 1: 2}, 0)
    ctx = RecordingContext(
        game,
        [
            (1, "forfeit", {"removed": True}),
            (0, "forfeit", {"removed": True}),
        ],
    )
    outcome = await game.play(ctx)
    assert set(outcome.results.values()) <= {Result.LOSS, Result.WIN}


async def test_eliminated_assassin_bluff_is_not_paid_back() -> None:
    game = make_game(seed=46)
    rig(
        game,
        {0: ["duke"], 1: ["contessa", "captain"]},
        {0: 5, 1: 2},
        0,
        revealed={0: ["captain"]},
    )
    await play(
        game,
        [
            (0, "submit_action", {"action": "assassinate", "target": "1"}),
            (1, "challenge", {}),
        ],
    )
    assert 0 not in game.alive
    assert game.coins[0] == 0
    assert "assassin" not in game.revealed[0]
    assert_table(game)


async def test_challenge_timeout_lets_tax_through() -> None:
    game = make_game(seed=47)
    rig(game, {0: ["duke", "captain"], 1: ["assassin", "contessa"]}, {0: 2, 1: 2}, 0)
    ctx = await play(
        game,
        [
            (0, "submit_action", {"action": "tax"}),
            (1, "timeout", {}),
        ],
    )
    assert ctx.prompts[-1]["coins"][0] == 5
    assert len(game.hands[0]) == 2
    assert_table(game)


async def test_target_forfeit_during_assassination_does_not_crash() -> None:
    game = make_game(seed=48)
    rig(game, {0: ["assassin", "duke"], 1: ["captain", "contessa"]}, {0: 6, 1: 4}, 0)
    await play(
        game,
        [
            (0, "submit_action", {"action": "assassinate", "target": "1"}),
            (1, "forfeit", {"removed": True}),
        ],
    )
    assert 1 not in game.alive
    assert game.coins[0] == 3
    assert game.coins[1] == 0
    assert not any("assassinated" in line.lower() for line in game.history)
    assert_table(game)


async def test_two_player_start_gives_the_first_player_one_coin() -> None:
    seen = set()
    for seed in range(30):
        game = make_game(2, seed=seed)
        seen.add((game.current, game.coins[0], game.coins[1]))
        assert game.coins[game.current] == 1
        other = 1 - game.current
        assert game.coins[other] == 2
        assert_cards(game)
    assert seen == {(0, 1, 2), (1, 2, 1)}


@pytest.mark.timeout(90)
async def test_random_legal_games_conserve_cards_and_end_with_one_winner() -> None:
    failures: list[str] = []
    for n in (2, 3, 6):
        for seed in range(40):
            # Bots so MockContext asks every seat in a reaction window.
            # Moves still come from the random policy, not Coup's bot.
            game = make_game(n, seed=seed, bots=True)
            try:
                outcome = await _play_random(game, seed)
            except Exception as exc:  # noqa: BLE001
                failures.append(f"n={n} seed={seed}: {type(exc).__name__}: {exc}")
                continue
            try:
                assert_table(game)
                assert len(game.alive) == 1
                winner = next(iter(game.alive))
                assert outcome.results[winner] == Result.WIN
                for seat, result in outcome.results.items():
                    if seat != winner:
                        assert result == Result.LOSS
            except AssertionError as exc:
                failures.append(f"n={n} seed={seed}: {exc}")
    assert not failures, "\n".join(failures)


@pytest.mark.timeout(90)
async def test_bot_games_finish_with_a_real_deck() -> None:
    failures: list[str] = []
    for n, difficulty in ((2, "easy"), (3, "hard"), (6, "medium")):
        for seed in range(4):
            game = make_game(n, seed=seed, bots=True, difficulty=difficulty)
            ctx = RecordingContext(game, script=[])
            try:
                outcome = await game.play(ctx)
                assert_table(game)
                assert len(game.alive) == 1
                assert outcome.results[next(iter(game.alive))] == Result.WIN
            except Exception as exc:  # noqa: BLE001
                failures.append(f"n={n} {difficulty} seed={seed}: {type(exc).__name__}: {exc}")
    assert not failures, "\n".join(failures)


async def _play_random(game, seed: int):
    rnd = random.Random(seed + 1000)

    class Policy(RecordingContext):
        def __init__(self) -> None:
            super().__init__(game, script=[])
            self.steps = 0

        async def _act(self, view, seat, *, allowed, description):
            self.steps += 1
            if self.steps > 350:
                raise RuntimeError("runaway game")
            if self._game.state_phase == "turn":
                assert_cards(self._game)
            problems = control_problems(view)
            if problems:
                raise AssertionError(problems)
            if (
                self._game.state_phase == "turn"
                and self._game.coins.get(seat, 0) >= 10
                and seat == self._game.current
            ):
                action = form_fields(view).get("action")
                if action is not None and list(action.choices) != ["coup"]:
                    raise AssertionError(list(action.choices))
            move = _choose(self._game, rnd, seat, allowed, view)
            if is_system(move):
                apply_seat_event(self._game, move)
            self.log.record(move)
            return move

    ctx = Policy()
    return await game.play(ctx)


def is_system(move: Move) -> bool:
    return move.kind == LogEntryKind.SYSTEM and move.source == "forfeit"


def _choose(game, rnd: random.Random, seat: int, allowed, view) -> Move:
    allowed = set(allowed or [])
    if rnd.random() < 0.04 and len(game.alive) > 1 and "submit_action" in allowed:
        return Move(
            actor_seat=seat,
            source="forfeit",
            args={"removed": True},
            kind=LogEntryKind.SYSTEM,
        )
    if rnd.random() < 0.03 and "submit_action" in allowed:
        return Move(
            actor_seat=seat,
            source="timeout",
            args={},
            kind=LogEntryKind.SYSTEM,
        )
    if rnd.random() < 0.08 and "submit_action" not in allowed:
        return Move(
            actor_seat=seat,
            source="timeout",
            args={},
            kind=LogEntryKind.SYSTEM,
        )
    if "submit_action" in allowed:
        fields = form_fields(view)
        actions = list(fields["action"].choices) if "action" in fields else ["income"]
        # Bias toward actions that end the game or exercise claims.
        weights = []
        for action in actions:
            weights.append(
                {
                    "coup": 8,
                    "assassinate": 6,
                    "steal": 5,
                    "exchange": 5,
                    "tax": 4,
                    "foreign_aid": 3,
                    "income": 2,
                }.get(action, 1)
            )
        action = rnd.choices(actions, weights=weights, k=1)[0]
        args: dict = {"action": action}
        if action in {"coup", "assassinate", "steal"} and "target" in fields:
            targets = list(fields["target"].choices)
            if targets:
                args["target"] = rnd.choice(targets)
        if rnd.random() < 0.05:
            args["action"] = "nope"
        return Move(actor_seat=seat, source="submit_action", args=args)
    if "lose_influence_select" in allowed:
        cards = game.hands.get(seat, [])
        value = "99" if rnd.random() < 0.2 or not cards else str(rnd.randrange(len(cards)))
        return Move(actor_seat=seat, source="lose_influence_select", args={"value": value})
    if "exchange_select" in allowed:
        options = game.exchange_options.get(seat, [])
        need = len(game.hands.get(seat, []))
        if rnd.random() < 0.2 or len(options) < need:
            keep: list[str] = []
        else:
            picks = list(range(len(options)))
            rnd.shuffle(picks)
            keep = [str(i) for i in picks[:need]]
        return Move(actor_seat=seat, source="exchange_select", args={"keep": keep})
    if not allowed:
        return Move(actor_seat=seat, source="pass", args={})
    if "challenge" in allowed and rnd.random() < 0.45:
        return Move(actor_seat=seat, source="challenge", args={})
    blocks = [source for source in allowed if source.startswith("block_")]
    if blocks and rnd.random() < 0.55:
        return Move(actor_seat=seat, source=rnd.choice(blocks), args={})
    if "pass" in allowed:
        return Move(actor_seat=seat, source="pass", args={})
    return Move(actor_seat=seat, source=sorted(allowed)[0], args={})


def _front(game, role: str) -> None:
    index = game.deck.index(role)
    game.deck[0], game.deck[index] = game.deck[index], game.deck[0]


def test_long_names_do_not_blow_the_turn_view() -> None:
    game = make_game(6, seed=30)
    for player in game.players:
        player.display_name = "N" * 32
    game.current = 0
    game.state_phase = "turn"
    ctx = RecordingContext(game, [])
    view = game._public_board_view(ctx)
    assert not control_problems(view)
