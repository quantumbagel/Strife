"""A failed bot move is a timeout for that turn. The match must still end.

When a timeout advances play (Liar's Dice, Spyfall) the game finishes. When it
does not, nobody can ever move: like the live host, which abandons that match
as stalled, ``MockContext`` stops at ``BOT_TIMEOUT_RUN_LIMIT`` failed bot moves
and raises ``MatchStalled``.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

from strife.config.emoji import load_emoji_config
from strife.engine.log import LogEntryKind
from strife.engine.players import Move, Player
from strife.engine.replay import run_replay
from strife.engine.testing import BOT_TIMEOUT_RUN_LIMIT, MatchStalled, MockContext
from strife.games.connectfour.game import ConnectFour
from strife.games.coup.game import Coup
from strife.games.liars_dice.game import LiarsDice
from strife.games.mafia.game import Mafia
from strife.games.spyfall.game import Spyfall
from strife.games.test.game import TestGame as APITestGame
from strife.games.tictactoe.game import TicTacToe
from strife.presentation.emoji import EmojiResolver

ROOT = EmojiResolver(load_emoji_config(Path("config/emoji.yaml")))


def _players(n: int, *, human_ok: bool = False) -> list[Player]:
    return [
        Player(i, None, f"P{i}", is_bot=True, bot_difficulty="easy")
        for i in range(n)
    ]


@dataclass
class _Run:
    outcome: object | None
    error: Exception | None
    prompts: list[object]
    ctx: MockContext
    elapsed: float


async def _drive(game, key: str, *, seconds: float, boom_seats: set[int] | None):
    run = await _run(game, key, seconds=seconds, boom_seats=boom_seats)
    if run.error is not None:
        raise run.error
    return run.outcome, run.prompts


async def _run(game, key: str, *, seconds: float, boom_seats: set[int] | None) -> _Run:
    original = game.bot_move
    stop = False

    async def _bot(request):
        if stop:
            raise asyncio.CancelledError
        if boom_seats is None or request.seat in boom_seats:
            raise RuntimeError("bot exploded")
        return await original(request)

    game.bot_move = _bot
    ctx = MockContext(game, emoji=ROOT.bind_game(key))
    prompts: list[object] = []
    one = ctx.request_input
    many = ctx.request_inputs

    async def _one(view, *, actor, **kwargs):
        prompts.append(actor)
        return await one(view, actor=actor, **kwargs)

    async def _many(view, *, actors, **kwargs):
        prompts.append(tuple(sorted(actors)))
        return await many(view, actors=actors, **kwargs)

    ctx.request_input = _one
    ctx.request_inputs = _many
    outcome = None
    error: Exception | None = None
    started = time.monotonic()
    task = asyncio.create_task(game.play(ctx))
    try:
        outcome = await asyncio.wait_for(asyncio.shield(task), seconds)
    except TimeoutError:
        outcome = None
    except Exception as exc:  # noqa: BLE001 - the caller asserts on its type
        error = exc
    finally:
        elapsed = time.monotonic() - started
        stop = True
        if not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(task, 2)
            except (asyncio.CancelledError, TimeoutError, Exception):
                pass
    return _Run(outcome, error, prompts, ctx, elapsed)


async def _assert_stalls(game, key: str, fresh) -> None:
    """Every bot fails and no timeout moves play on: play stops at the cap."""
    run = await _run(game, key, seconds=3, boom_seats=None)
    state = f"prompts={len(run.prompts)} elapsed={run.elapsed:.2f}s"
    assert run.outcome is None, f"a match nobody moved in finished: {run.outcome}"
    assert isinstance(run.error, MatchStalled), f"error={run.error!r} {state}"
    assert run.elapsed < 1.0, state
    assert run.error.timeouts == BOT_TIMEOUT_RUN_LIMIT, state
    recorded = run.ctx.recorded
    timeouts = [m for m in recorded if m.is_system and m.source == "timeout"]
    assert len(timeouts) == BOT_TIMEOUT_RUN_LIMIT, state
    assert not [m for m in recorded if m.is_game and m.actor_seat is not None]
    assert 0 < len(run.prompts) <= BOT_TIMEOUT_RUN_LIMIT, state

    # The live host closes the same log with a stalled game_end; it replays.
    stored = [
        *recorded,
        Move(
            actor_seat=None,
            source="game_end",
            args={"reason": "stalled", "cancelled": True},
            kind=LogEntryKind.SYSTEM,
            turn_index=len(recorded),
        ),
    ]
    frames = await asyncio.wait_for(
        run_replay(fresh(), stored, emoji=ROOT.bind_game(key), started_at=None), 5
    )
    assert frames


@pytest.fixture(autouse=True)
def _quiet_bot_failures():
    logger = logging.getLogger("strife.engine.testing")
    previous = logger.level
    logger.setLevel(logging.CRITICAL)
    yield
    logger.setLevel(previous)


async def test_tictactoe_one_failing_bot_still_ends() -> None:
    game = TicTacToe(_players(2), {"first_move": "creator"}, random.Random(1))
    outcome, prompts = await _drive(game, "tictactoe", seconds=5, boom_seats={0})
    assert outcome is not None, f"prompts={len(prompts)} board={game.board}"


async def test_tictactoe_every_bot_failing_still_ends() -> None:
    def fresh() -> TicTacToe:
        return TicTacToe(_players(2), {"first_move": "creator"}, random.Random(1))

    await _assert_stalls(fresh(), "tictactoe", fresh)


async def test_connect_four_every_bot_failing_still_ends() -> None:
    def fresh() -> ConnectFour:
        return ConnectFour(_players(2), {}, random.Random(1))

    await _assert_stalls(fresh(), "connect_four", fresh)


async def test_coup_every_bot_failing_still_ends() -> None:
    def fresh() -> Coup:
        return Coup(_players(2), {}, random.Random(1))

    await _assert_stalls(fresh(), "coup", fresh)


async def test_coup_one_failing_bot_still_ends() -> None:
    game = Coup(_players(2), {}, random.Random(1))
    outcome, prompts = await _drive(game, "coup", seconds=8, boom_seats={0})
    assert outcome is not None, (
        f"prompts={len(prompts)} alive={game.alive} coins={game.coins}"
    )


async def test_liars_dice_every_bot_failing_still_ends() -> None:
    game = LiarsDice(_players(2), {"dice_count": 2}, random.Random(1))
    outcome, _prompts = await _drive(game, "liars_dice", seconds=5, boom_seats=None)
    assert outcome is not None, f"dice={game.dice_counts} alive={game.alive}"


async def test_spyfall_every_bot_failing_still_ends() -> None:
    game = Spyfall(_players(3), {}, random.Random(1))
    outcome, prompts = await _drive(game, "spyfall", seconds=5, boom_seats=None)
    assert outcome is not None, f"prompts={len(prompts)} turn={game.turn}"


async def test_mafia_every_bot_failing_still_ends() -> None:
    def fresh() -> Mafia:
        return Mafia(_players(4), {"mafia_count": 1}, random.Random(1))

    await _assert_stalls(fresh(), "mafia", fresh)


async def test_api_test_failing_bot_still_ends() -> None:
    def fresh() -> APITestGame:
        return APITestGame(_players(2), {}, random.Random(1))

    await _assert_stalls(fresh(), "test", fresh)
