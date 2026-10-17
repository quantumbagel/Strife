"""Chess must resolve a failed bot move instead of re-asking the same position."""

from __future__ import annotations

import asyncio
import logging
import random
from pathlib import Path

import pytest

from strife.config.emoji import load_emoji_config
from strife.engine.players import Player, Result
from strife.engine.replay import ReplayDivergence, run_replay
from strife.engine.testing import MockContext, ScriptExhausted
from strife.games.chess.game import VARIANT_CHOICES, Chess
from strife.presentation.components import Container, LayoutView, TextDisplay
from strife.presentation.emoji import EmojiResolver

EMOJI = EmojiResolver(load_emoji_config(Path("config/emoji.yaml"))).bind_game("chess")


def _players() -> list[Player]:
    return [
        Player(0, 1, "White", is_bot=False),
        Player(1, 2, "Black", is_bot=False),
    ]


def _bots(difficulty: str) -> list[Player]:
    return [
        Player(0, None, "White", is_bot=True, bot_difficulty=difficulty),
        Player(1, None, "Black", is_bot=True, bot_difficulty=difficulty),
    ]


def _cheap_render(self, ctx, **kwargs):
    view = LayoutView()
    box = Container()
    box.add_text(TextDisplay("board"))
    view.add_container(box)
    return view


@pytest.mark.parametrize("clock_minutes", [0, 1])
async def test_system_timeout_does_not_replay_the_same_position(clock_minutes: int) -> None:
    """A host timeout (the failed-bot fallback) must end the turn or the match.

    Expected: GameOutcome, or the next prompt is the opponent.
    """
    game = Chess(_players(), {"clock_minutes": clock_minutes}, random.Random(1))
    fen = game.board.fen()
    clocks = list(game.clocks)
    ctx = MockContext(game, emoji=EMOJI, script=[(0, "timeout", {})])
    try:
        outcome = await game.play(ctx)
    except ScriptExhausted as exc:
        outcome = None
        exhausted = str(exc)
    else:
        exhausted = ""

    assert outcome is not None or "seat 1" in exhausted, (
        "timeout left the same seat to move on an unchanged board: "
        f"next={exhausted!r} fen={game.board.fen()} clocks={game.clocks} "
        f"(start fen={fen} clocks={clocks})"
    )


async def test_persistent_bot_failure_stalls_the_match() -> None:
    """One crashing bot must not spin the match on the same position."""
    import strife.games.chess.game as cg

    sleep = cg.asyncio.sleep
    render = cg.Chess.render

    async def _nosleep(*_args, **_kwargs):
        return None

    async def _boom(_request):
        raise RuntimeError("bot exploded")

    cg.asyncio.sleep = _nosleep
    cg.Chess.render = _cheap_render
    logging.getLogger("strife.engine.testing").setLevel(logging.CRITICAL)
    try:
        game = Chess(_bots("random"), {"clock_minutes": 1}, random.Random(1))
        start_fen = game.board.fen()
        start_clocks = list(game.clocks)
        ctx = MockContext(game, emoji=EMOJI)
        prompts: list[int] = []
        original = ctx.request_input

        async def _watch(view, *, actor, **kwargs):
            prompts.append(actor)
            return await original(view, actor=actor, **kwargs)

        ctx.request_input = _watch
        game.bot_move = _boom
        task = asyncio.create_task(game.play(ctx))
        try:
            outcome = await asyncio.wait_for(asyncio.shield(task), 1.5)
        except TimeoutError:
            outcome = None
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        assert outcome is not None, (
            f"still running after 1.5s: {len(prompts)} prompts "
            f"seats={prompts[:6]} unique_fens={len({start_fen, game.board.fen()})} "
            f"fen_unchanged={game.board.fen() == start_fen} "
            f"clocks={game.clocks} start_clocks={start_clocks}"
        )
    finally:
        cg.asyncio.sleep = sleep
        cg.Chess.render = render
        logging.getLogger("strife.engine.testing").setLevel(logging.NOTSET)


@pytest.mark.parametrize("difficulty", ["random", "capture-priority"])
@pytest.mark.parametrize("variant", list(VARIANT_CHOICES))
async def test_healthy_bots_finish_and_replay(difficulty: str, variant: str) -> None:
    import strife.games.chess.game as cg

    sleep = cg.asyncio.sleep
    render = cg.Chess.render

    async def _nosleep(*_args, **_kwargs):
        return None

    cg.asyncio.sleep = _nosleep
    cg.Chess.render = _cheap_render
    try:
        players = _bots(difficulty)
        game = Chess(players, {"variant": variant}, random.Random(3))
        game.bot_rng = random.Random(3)
        ctx = MockContext(game, emoji=EMOJI)
        ctx._rng = random.Random(3)
        outcome = await asyncio.wait_for(game.play(ctx), 30)
        assert set(outcome.results) == {0, 1}
        assert all(result in {Result.WIN, Result.LOSS, Result.DRAW} for result in outcome.results.values())
        wins = [seat for seat, result in outcome.results.items() if result == Result.WIN]
        assert len(wins) <= 1
        if not wins:
            assert set(outcome.results.values()) == {Result.DRAW}
        replay_players = [
            Player(p.seat, p.user_id, p.display_name, p.is_bot, p.bot_difficulty)
            for p in players
        ]
        replay = Chess(replay_players, {"variant": variant}, random.Random(3))
        try:
            await run_replay(replay, ctx.recorded, emoji=EMOJI, started_at=None)
        except ReplayDivergence as exc:
            pytest.fail(f"{variant}/{difficulty} replay diverged: {exc}")
        assert replay.board.fen() == game.board.fen()
    finally:
        cg.asyncio.sleep = sleep
        cg.Chess.render = render
