"""Regressions: a fee charged to a seat that already left, and prompts after the match is decided.

Forfeit rows placed right after ``submit_action`` land at ``action_declare``
(MockContext drains seat events at every ``record_event``), the same moment
the live host can apply a leave that races the declaration.
"""

from __future__ import annotations

from strife.engine.players import Result
from tests.qa_coup_a.drive import RecordingContext, assert_table, make_game, play, rig


def _events(ctx: RecordingContext, source: str) -> list[dict]:
    return [m.args for m in ctx.recorded if m.source == source and m.actor_seat is None]


def _coins_conserved(game) -> None:
    held = sum(game.coins.values())
    assert all(coins >= 0 for coins in game.coins.values()), game.coins
    assert held <= game.TREASURY, game.coins
    assert game._coins_in_treasury() == game.TREASURY - held


async def test_coup_fee_is_not_charged_after_the_actor_leaves_at_action_declare() -> (
    None
):
    game = make_game(3, seed=101)
    rig(
        game,
        {
            0: ["duke", "captain"],
            1: ["assassin", "contessa"],
            2: ["ambassador", "duke"],
        },
        {0: 7, 1: 2, 2: 2},
        0,
    )
    ctx = await play(
        game,
        [
            (0, "submit_action", {"action": "coup", "target": "1"}),
            (0, "forfeit", {"removed": True}),
        ],
    )
    # Was -7: the leave zeroed the coins, then the fee was taken anyway.
    assert game.coins[0] == 0, game.coins
    _coins_conserved(game)
    # The coup did not happen for a seat that is gone.
    assert game.hands[1] == ["assassin", "contessa"]
    assert not any("staged a coup" in line for line in game.history), game.history
    resolved = _events(ctx, "action_resolve")[-1]
    assert resolved["coins"][0] == 0, resolved["coins"]
    # Play moves straight on to the next seat's turn.
    assert ctx.prompts[-1]["seat"] == 1
    assert ctx.prompts[-1]["allowed"] == {"submit_action"}
    assert_table(game)


async def test_assassin_who_leaves_at_action_declare_pays_nothing_and_opens_no_window() -> (
    None
):
    game = make_game(3, seed=102)
    rig(
        game,
        {
            0: ["assassin", "captain"],
            1: ["duke", "contessa"],
            2: ["ambassador", "duke"],
        },
        {0: 3, 1: 2, 2: 2},
        0,
    )
    ctx = await play(
        game,
        [
            (0, "submit_action", {"action": "assassinate", "target": "1"}),
            (0, "forfeit", {"removed": True}),
        ],
    )
    assert game.coins[0] == 0, game.coins
    _coins_conserved(game)
    # No challenge window for a claim by a player who left.
    assert [p["phase"] for p in ctx.prompts] == ["turn", "turn"], [
        (p["seat"], p["phase"]) for p in ctx.prompts
    ]
    assert ctx.prompts[-1]["seat"] == 1
    assert game.hands[1] == ["duke", "contessa"]
    assert_table(game)


async def test_two_player_coup_by_a_leaver_ends_with_the_other_player_winning() -> None:
    game = make_game(2, seed=103)
    rig(game, {0: ["duke", "captain"], 1: ["assassin", "contessa"]}, {0: 8, 1: 2}, 0)
    ctx = RecordingContext(
        game,
        [
            (0, "submit_action", {"action": "coup", "target": "1"}),
            (0, "forfeit", {"removed": True}),
        ],
    )
    outcome = await game.play(ctx)
    assert outcome.results == {0: Result.LOSS, 1: Result.WIN}
    assert game.coins[0] == 0, game.coins
    _coins_conserved(game)
    assert game.hands[1] == ["assassin", "contessa"]


async def test_last_survivor_is_not_asked_to_exchange() -> None:
    """A proves Ambassador, B loses their last card: A has won, no Exchange prompt."""
    game = make_game(2, seed=104)
    rig(
        game,
        {0: ["ambassador", "duke"], 1: ["contessa"]},
        {0: 2, 1: 2},
        0,
        revealed={1: ["captain"]},
    )
    ctx = RecordingContext(
        game,
        [
            (0, "submit_action", {"action": "exchange"}),
            (1, "challenge", {}),
        ],
    )
    # Before the fix this asked seat 0 to exchange and ran out of script.
    outcome = await game.play(ctx)
    assert outcome.results == {0: Result.WIN, 1: Result.LOSS}
    assert "exchange" not in [p["phase"] for p in ctx.prompts]
    assert not _events(ctx, "exchange_resolve")
    assert len(game.hands[0]) == 2
    assert_table(game)


async def test_survivor_of_a_challenge_is_not_asked_to_reveal_after_the_claimant_leaves() -> (
    None
):
    """2 players. A taxes, B challenges, A leaves. B has won; no lose-influence prompt."""
    game = make_game(2, seed=105)
    rig(game, {0: ["duke", "captain"], 1: ["assassin", "contessa"]}, {0: 2, 1: 2}, 0)
    ctx = RecordingContext(
        game,
        [
            (0, "submit_action", {"action": "tax"}),
            (1, "challenge", {}),
            # Applied at challenge_declare, after the window closed.
            (0, "forfeit", {"removed": True}),
        ],
    )
    outcome = await game.play(ctx)
    assert outcome.results == {0: Result.LOSS, 1: Result.WIN}
    assert "lose_influence" not in [p["phase"] for p in ctx.prompts]
    assert game.hands[1] == ["assassin", "contessa"]


async def test_survivor_with_one_card_is_not_knocked_out_after_the_claimant_leaves() -> (
    None
):
    """Same race with B on one card. Revealing it used to leave nobody alive."""
    game = make_game(2, seed=106)
    rig(
        game,
        {0: ["duke", "captain"], 1: ["contessa"]},
        {0: 2, 1: 2},
        0,
        revealed={1: ["assassin"]},
    )
    ctx = RecordingContext(
        game,
        [
            (0, "submit_action", {"action": "tax"}),
            (1, "challenge", {}),
            (0, "forfeit", {"removed": True}),
        ],
    )
    outcome = await game.play(ctx)
    assert outcome.results == {0: Result.LOSS, 1: Result.WIN}
    assert outcome.summary["winner"] == 1
    assert game.hands[1] == ["contessa"]
    _coins_conserved(game)


async def test_survivor_is_not_asked_to_challenge_a_block_by_a_player_who_left() -> (
    None
):
    game = make_game(2, seed=107)
    rig(game, {0: ["captain", "duke"], 1: ["captain", "contessa"]}, {0: 2, 1: 4}, 0)
    ctx = RecordingContext(
        game,
        [
            (0, "submit_action", {"action": "steal", "target": "1"}),
            (1, "pass", {}),
            (1, "block_captain", {}),
            # Applied at block_declare.
            (1, "forfeit", {"removed": True}),
        ],
    )
    outcome = await game.play(ctx)
    assert outcome.results == {0: Result.WIN, 1: Result.LOSS}
    assert "block_challenge_window" not in [p["phase"] for p in ctx.prompts]
    # The leaver's coins went back to the treasury, not to the thief.
    assert game.coins == {0: 2, 1: 0}
    _coins_conserved(game)
