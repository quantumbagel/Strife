"""Spyfall round timer, bot head start, and accuser-leaves regressions."""

from __future__ import annotations

import random
from contextlib import asynccontextmanager
from typing import Literal

from strife.engine.match_log import MatchLog
from strife.engine.players import Move, Result
from strife.engine.replay import run_replay
from strife.engine.testing import MockContext, ScriptExhausted
from strife.games.spyfall.game import Spyfall
from tests.qa_spyfall.test_logic import _EMOJI, _game, _history, _play, _villagers


class _HostLikeContext(MockContext):
    """The live host in miniature, for ``until="any"`` discussion windows.

    Humans never click. A bot in the window answers after its head start
    unless the enclosing ``turn_deadline`` has run out, and every window costs
    one tick of that deadline. With no bot left in the window the humans sit
    out the clock and the window times out with ``{}``. Scripted rows, when
    present, are played first as in ``MockContext``.
    """

    def __init__(self, game: Spyfall, *, ticks: int = 4, max_windows: int = 300):
        super().__init__(game, emoji=_EMOJI, script=[])
        self._rng = random.Random(0)
        self._ticks = ticks
        self._max_windows = max_windows
        self._deadlines: list[int] = []
        self.deadlines_entered = 0
        self.windows: list[tuple[int, frozenset[int]]] = []

    @asynccontextmanager
    async def turn_deadline(self, seconds: float | None = None):
        self.deadlines_entered += 1
        self._deadlines.append(self._ticks)
        try:
            yield
        finally:
            self._deadlines.pop()

    async def request_inputs(
        self,
        view,
        *,
        actors: set[int],
        sources: set[str] | None = None,
        until: Literal["all", "any"] = "all",
        **kwargs,
    ) -> dict[int, Move]:
        if until != "any":
            return await super().request_inputs(
                view, actors=actors, sources=sources, until=until, **kwargs
            )
        game = self._game
        assert isinstance(game, Spyfall)
        self.windows.append((game.turn, frozenset(actors)))
        if len(self.windows) > self._max_windows:
            raise AssertionError(
                f"discussion never ended: {len(self.windows)} windows, turn={game.turn}"
            )
        expired = False
        if self._deadlines:
            self._deadlines[-1] -= 1
            expired = self._deadlines[-1] < 0
        if self._script_row(self._script_index) is not None:
            return await super().request_inputs(
                view, actors=actors, sources=sources, until=until, **kwargs
            )
        bots = {seat for seat in actors if self.is_bot(seat)}
        if expired or not bots:
            self.log.system(
                "timeout",
                {"reason": "timeout", "until": "any", "seats": sorted(actors)},
            )
            return {}
        return await super().request_inputs(
            view, actors=actors, sources=sources, until=until, **kwargs
        )


def _seed_with_spy(n: int, spy: int, *, bots: set[int]) -> int:
    for seed in range(500):
        if _game(n, seed=seed, bots=bots).spy == spy:
            return seed
    raise AssertionError("no seed found")


async def test_bot_spy_passing_cannot_hold_the_round_open_forever() -> None:
    """Bug 1: each bot pass used to start a fresh deadline, so AFK humans plus a
    bot spy (which always passes) meant the round clock never ran out."""
    bots = {2}
    seed = _seed_with_spy(3, 2, bots=bots)
    game = _game(3, seed=seed, bots=bots)
    ctx = _HostLikeContext(game)
    outcome = await game.play(ctx)
    assert outcome.summary["winner_faction"] == "spy", _history(game)
    assert any("Timer/turn limit" in line for line in game.history)
    assert game.turn == game.max_turns + 1
    # One clock per round, not one per pass.
    assert ctx.deadlines_entered == game.max_turns
    # Within a round the bot is asked once; after its pass only humans remain.
    for turn in range(1, game.max_turns + 1):
        in_round = [actors for t, actors in ctx.windows if t == turn]
        assert in_round == [frozenset({0, 1, 2}), frozenset({0, 1})], (turn, in_round)
    clone = _game(3, seed=seed, bots=bots)
    await run_replay(clone, ctx.recorded, emoji=_EMOJI, started_at=None)


async def test_passes_share_one_deadline_and_everyone_passing_ends_the_round() -> None:
    game = _game(3, seed=8)
    script = [(seat, "pass", {}) for _round in range(5) for seat in range(3)]
    ctx = _HostLikeContext(game, ticks=10)
    ctx._script = script
    outcome = await game.play(ctx)
    assert outcome.summary["winner_faction"] == "spy"
    assert ctx.deadlines_entered == 5
    assert game.turn == 6


async def test_passed_human_can_still_accuse_in_the_same_round() -> None:
    game = _game(4, seed=3)
    spy = game.spy
    accuser, other, third = _villagers(game)
    outcome, _ctx, exhausted = await _play(
        game,
        [
            (accuser, "pass", {}),
            (accuser, "accuse", {"target": str(spy)}),
            (other, "vote_guilty", {}),
            (third, "vote_innocent", {}),
            (accuser, "vote_guilty", {}),
        ],
    )
    assert outcome is None
    assert accuser in game._accused_seats
    assert any("Accusation of" in line for line in game.history), _history(game)
    # The pass still stands after the failed vote.
    assert accuser in game._passes
    assert game.turn == 1
    assert exhausted is not None


async def test_passed_bot_sits_out_the_rest_of_the_round_only() -> None:
    bots = {1}
    game = _game(3, seed=4, bots=bots)
    seen: list[frozenset[int]] = []
    ctx = MockContext(
        game,
        emoji=_EMOJI,
        script=[
            (1, "pass", {}),
            (0, "pass", {}),
            (2, "pass", {}),
            (1, "pass", {}),
        ],
    )
    real = ctx.request_inputs

    async def _spy(view, *, actors, **kwargs):
        if kwargs.get("until") == "any":
            seen.append(frozenset(actors))
        return await real(view, actors=actors, **kwargs)

    ctx.request_inputs = _spy  # type: ignore[method-assign]
    try:
        await game.play(ctx)
    except ScriptExhausted:
        pass
    assert seen[:4] == [
        frozenset({0, 1, 2}),
        frozenset({0, 2}),
        frozenset({0, 2}),
        frozenset({0, 1, 2}),
    ], seen
    assert game.turn == 2


async def test_last_unpassed_seat_leaving_ends_the_round() -> None:
    game = _game(4, seed=5)
    a, b, c, d = range(4)
    _outcome, _ctx, exhausted = await _play(
        game,
        [
            (a, "pass", {}),
            (b, "pass", {}),
            (c, "pass", {}),
            # d leaves without passing. Unless d is the spy, play goes on.
            (d, "forfeit", {"reason": "forfeit", "removed": True}),
        ],
    )
    if game.spy == d:
        assert exhausted is None
        return
    assert exhausted is not None
    assert game.turn == 2
    assert not game._passes


async def test_all_bot_games_terminate_for_many_seeds() -> None:
    for n in range(3, 9):
        for seed in range(25):
            game = _game(n, seed=seed, bots=set(range(n)))
            game.bot_rng = random.Random(seed)
            ctx = MockContext(game, emoji=_EMOJI, script=[])
            ctx._rng = random.Random(seed)
            outcome = await game.play(ctx)
            assert outcome.summary["winner_faction"] in {"spy", "villagers"}
            # Every round is one pass per seat at most, plus accusations.
            asks = sum(
                1 for m in ctx.recorded if m.is_game and m.actor_seat is not None
            )
            assert asks <= game.max_turns * n * 2 + n * n, (n, seed, asks)
            clone = _game(n, seed=seed, bots=set(range(n)))
            await run_replay(clone, ctx.recorded, emoji=_EMOJI, started_at=None)


async def test_old_logs_with_repeat_bot_passes_still_replay() -> None:
    """Before the fix a bot that had passed could be picked again in the same
    round. Those stored logs must still replay."""
    bots = {2}
    seed = _seed_with_spy(3, 2, bots=bots)
    game = _game(3, seed=seed, bots=bots)
    log = MatchLog()
    log.event("setup", {"location": game.location, "spy": game.spy})
    for _ in range(3):
        log.record(Move(actor_seat=2, source="pass", args={}))
    log.system("timeout", {"reason": "timeout", "until": "any", "seats": [0, 1, 2]})
    log.record(Move(actor_seat=2, source="pass", args={}))
    log.record(Move(actor_seat=2, source="pass", args={}))
    log.system("game_end", {"reason": "cancelled"})
    clone = _game(3, seed=seed, bots=bots)
    await run_replay(clone, log.entries, emoji=_EMOJI, started_at=None)
    assert clone.turn == 2


async def test_accuser_leaving_mid_vote_does_not_cancel_the_vote() -> None:
    """Bug 5: only the accused leaving cancels. The accuser has no implicit
    ballot; once gone they are not a voter, and the rest decide."""
    game = _game(4, seed=2)
    spy = game.spy
    accuser, v1, v2 = _villagers(game)
    outcome, ctx, exhausted = await _play(
        game,
        [
            (accuser, "accuse", {"target": str(spy)}),
            (accuser, "forfeit", {"reason": "forfeit", "removed": True}),
            (v1, "vote_guilty", {}),
            (v2, "vote_guilty", {}),
        ],
    )
    assert exhausted is None, _history(game)
    assert outcome is not None
    assert outcome.summary["winner_faction"] == "villagers", _history(game)
    resolve = [m.args for m in ctx.recorded if m.source == "accusation_resolve"]
    assert resolve and resolve[-1]["unanimous"] is True
    assert "cancelled" not in resolve[-1]
    assert outcome.results[accuser] == Result.LOSS
    assert outcome.results[v1] == Result.WIN


async def test_accuser_ballot_cast_before_leaving_still_counts() -> None:
    game = _game(4, seed=2)
    spy = game.spy
    accuser, v1, v2 = _villagers(game)
    _outcome, ctx, _exhausted = await _play(
        game,
        [
            (accuser, "accuse", {"target": str(spy)}),
            (accuser, "vote_innocent", {}),
            (accuser, "forfeit", {"reason": "forfeit", "removed": True}),
            (v1, "vote_guilty", {}),
            (v2, "vote_guilty", {}),
        ],
    )
    resolve = [m.args for m in ctx.recorded if m.source == "accusation_resolve"]
    assert resolve and resolve[-1]["unanimous"] is False, _history(game)
    assert "cancelled" not in resolve[-1]
    assert resolve[-1]["votes"][accuser] == "innocent"
    assert any("failed" in line for line in game.history), _history(game)


async def test_accused_leaving_mid_vote_still_cancels_it() -> None:
    game = _game(5, seed=6)
    spy = game.spy
    accuser, accused, v1, v2 = _villagers(game)
    _outcome, ctx, exhausted = await _play(
        game,
        [
            (accuser, "accuse", {"target": str(accused)}),
            (spy, "vote_guilty", {}),
            (accused, "forfeit", {"reason": "forfeit", "removed": True}),
            (accuser, "vote_guilty", {}),
            (v1, "vote_guilty", {}),
            (v2, "vote_guilty", {}),
        ],
    )
    assert exhausted is not None
    resolve = [m.args for m in ctx.recorded if m.source == "accusation_resolve"]
    assert resolve and resolve[-1].get("cancelled") is True, resolve
    # The accuser gets their accusation back.
    assert accuser not in game._accused_seats


async def test_accused_leaving_before_the_vote_opens_cancels_without_crashing() -> None:
    """The removal lands at accusation_start, before the voting board is built."""
    game = _game(5, seed=6)
    accuser, accused, _v1, _v2 = _villagers(game)
    _outcome, ctx, exhausted = await _play(
        game,
        [
            (accuser, "accuse", {"target": str(accused)}),
            (accused, "forfeit", {"reason": "forfeit", "removed": True}),
        ],
    )
    assert exhausted is not None
    sources = [m.source for m in ctx.recorded]
    assert sources[-4:] == [
        "accuse",
        "forfeit",
        "accusation_start",
        "accusation_resolve",
    ], sources
    resolve = [m.args for m in ctx.recorded if m.source == "accusation_resolve"]
    assert resolve and resolve[-1].get("cancelled") is True, resolve
    assert not any(m.source.startswith("vote_") for m in ctx.recorded)
    assert accuser not in game._accused_seats
