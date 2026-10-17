"""A failed bot move is a timeout for that turn. The match must still end."""

from __future__ import annotations

import asyncio
import logging
import random
from pathlib import Path

import pytest

from strife.config.emoji import load_emoji_config
from strife.engine.players import Player
from strife.engine.testing import MockContext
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


async def _drive(game, key: str, *, seconds: float, boom_seats: set[int] | None):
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
    task = asyncio.create_task(game.play(ctx))
    try:
        outcome = await asyncio.wait_for(asyncio.shield(task), seconds)
    except TimeoutError:
        outcome = None
    finally:
        stop = True
        if not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(task, 2)
            except (asyncio.CancelledError, TimeoutError, Exception):
                pass
    return outcome, prompts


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
    game = TicTacToe(_players(2), {"first_move": "creator"}, random.Random(1))
    outcome, prompts = await _drive(game, "tictactoe", seconds=1.5, boom_seats=None)
    assert outcome is not None, (
        f"still running after 1.5s prompts={len(prompts)} board={game.board} "
        f"current={game.current}"
    )


async def test_connect_four_every_bot_failing_still_ends() -> None:
    game = ConnectFour(_players(2), {}, random.Random(1))
    outcome, prompts = await _drive(game, "connect_four", seconds=1.5, boom_seats=None)
    assert outcome is not None, (
        f"still running after 1.5s prompts={len(prompts)} "
        f"filled={sum(cell is not None for cell in game.board)} current={game.current}"
    )


async def test_coup_every_bot_failing_still_ends() -> None:
    game = Coup(_players(2), {}, random.Random(1))
    outcome, prompts = await _drive(game, "coup", seconds=1.5, boom_seats=None)
    assert outcome is not None, (
        f"still running after 1.5s prompts={len(prompts)} alive={game.alive} "
        f"coins={game.coins}"
    )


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
    game = Mafia(_players(4), {"mafia_count": 1}, random.Random(1))
    outcome, prompts = await _drive(game, "mafia", seconds=1.5, boom_seats=None)
    assert outcome is not None, (
        f"still running after 1.5s prompts={len(prompts)} day={game.day} "
        f"alive={sorted(game.alive)}"
    )


async def test_api_test_failing_bot_still_ends() -> None:
    game = APITestGame(_players(2), {}, random.Random(1))
    outcome, prompts = await _drive(game, "test", seconds=1.5, boom_seats=None)
    assert outcome is not None, (
        f"still running after 1.5s prompts={len(prompts)} phase={game.phase}"
    )
