"""MockContext stops a match that only times out, and play() stays cancellable.

The live host abandons a match after ``BOT_TIMEOUT_RUN_LIMIT`` failed bot
moves with no real move (``tests/e2e/test_bot_timeout_liveness.py``). The test
host stops at the same cap with ``MatchStalled``.
"""

from __future__ import annotations

import asyncio
import importlib.util
import io
import logging
import os
import random
import sys
from typing import Any

import pytest

from strife.engine import (
    BotRequest,
    BotSpec,
    Game,
    GameContext,
    GameOutcome,
    Move,
    Player,
    PlayerCount,
    Result,
    game_metadata_from,
    run_replay,
)
from strife.engine.log import LogEntryKind
from strife.engine.testing import BOT_TIMEOUT_RUN_LIMIT, MatchStalled, MockContext
from strife.presentation.components import ActionRow, Button, LayoutView
from strife.session.types import BOT_TIMEOUT_RUN_LIMIT as LIVE_BOT_TIMEOUT_RUN_LIMIT
from tests.harness.bot import REPO_ROOT

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(30)]

_MODES = ("single", "any", "all")


def _emoji():
    from strife.config.emoji import load_emoji_config
    from strife.presentation.emoji import EmojiResolver

    return EmojiResolver(load_emoji_config(REPO_ROOT / "config" / "emoji.yaml"))


def _view() -> LayoutView:
    view = LayoutView()
    row = ActionRow()
    row.add_button(Button(source="go", label="Go"))
    view.add_action_row(row)
    return view


@game_metadata_from(
    key="loop",
    name="Loop",
    summary="Asks its bots for moves in a loop.",
    description="Liveness probe for MockContext.",
    player_count=PlayerCount(fixed=2),
    bots=(BotSpec("easy", "Fails unless told otherwise"),),
)
class LoopGame(Game):
    """Never ends on its own unless ``turns`` is set; a timeout changes nothing."""

    def __init__(self, players, settings, rng):
        super().__init__(players, settings, rng)
        self.mode = str(settings.get("mode", "single"))
        self.turns = int(settings.get("turns", 0))
        # Every Nth bot call succeeds; 0 means every call fails.
        self.ok_every = int(settings.get("ok_every", 0))
        self.bot_calls = 0
        self.played = 0

    async def bot_move(self, request: BotRequest) -> Move:
        self.bot_calls += 1
        if self.ok_every and self.bot_calls % self.ok_every == 0:
            return Move(actor_seat=request.seat, source="go", args={})
        raise RuntimeError("loop bot failed")

    def _outcome(self) -> GameOutcome:
        return GameOutcome(
            results={p.seat: Result.DRAW for p in self.players},
            summary={"played": self.played},
            description="loop over",
            player_descriptions={p.seat: "Done" for p in self.players},
        )

    async def play(self, ctx: GameContext) -> GameOutcome:
        bots = {p.seat for p in self.players if ctx.is_bot(p.seat)}
        everyone = {p.seat for p in self.players}
        if self.mode == "handoff":
            # A run one short of the cap, then a request a human can answer.
            for _ in range(BOT_TIMEOUT_RUN_LIMIT - 1):
                await ctx.request_input(_view(), actor=min(bots), sources={"go"})
            await ctx.request_inputs(_view(), actors=everyone, sources={"go"})
            return self._outcome()
        while not self.turns or self.played < self.turns:
            self.played += 1
            if self.mode == "single":
                await ctx.request_input(_view(), actor=min(bots), sources={"go"})
            else:
                await ctx.request_inputs(
                    _view(), actors=bots, sources={"go"}, until=self.mode
                )
        return self._outcome()


def _game(*, human: bool = False, **settings: Any) -> LoopGame:
    players = [
        Player(seat=i, user_id=1000 + i, display_name=f"Player {i + 1}")
        for i in range(2)
    ]
    for player in players[1 if human else 0 :]:
        player.is_bot = True
        player.bot_difficulty = "easy"
    return LoopGame(players, settings, random.Random(1))


def _ctx(game: Game, **kwargs: Any) -> MockContext:
    return MockContext(game, emoji=_emoji(), **kwargs)


@pytest.fixture(autouse=True)
def _quiet_bot_failures():
    logger = logging.getLogger("strife.engine.testing")
    previous = logger.level
    logger.setLevel(logging.CRITICAL)
    yield
    logger.setLevel(previous)


def test_cap_matches_the_live_host() -> None:
    assert BOT_TIMEOUT_RUN_LIMIT == LIVE_BOT_TIMEOUT_RUN_LIMIT


@pytest.mark.parametrize("mode", _MODES)
async def test_every_bot_failing_stops_at_the_cap(mode: str) -> None:
    game = _game(mode=mode)
    ctx = _ctx(game)
    with pytest.raises(MatchStalled) as stalled:
        await asyncio.wait_for(game.play(ctx), 5)
    assert stalled.value.timeouts == BOT_TIMEOUT_RUN_LIMIT
    # Like the live host: the last timeout is logged, then play stops.
    assert [m.source for m in ctx.recorded] == ["timeout"] * BOT_TIMEOUT_RUN_LIMIT
    assert all(m.kind is LogEntryKind.SYSTEM for m in ctx.recorded)

    stored = [
        *ctx.recorded,
        Move(
            actor_seat=None,
            source="game_end",
            args={"reason": "stalled", "cancelled": True},
            kind=LogEntryKind.SYSTEM,
            turn_index=len(ctx.recorded),
        ),
    ]
    frames = await asyncio.wait_for(
        run_replay(_game(mode=mode), stored, emoji=_emoji(), started_at=None), 5
    )
    assert frames


@pytest.mark.parametrize("mode", _MODES)
async def test_a_real_move_clears_the_run(mode: str) -> None:
    # Runs of 99 failures, each ended by one real move, well past the cap.
    turns = 3 * BOT_TIMEOUT_RUN_LIMIT * (2 if mode == "all" else 1)
    game = _game(mode=mode, turns=turns, ok_every=100)
    ctx = _ctx(game)
    outcome = await asyncio.wait_for(game.play(ctx), 5)
    assert outcome.summary["played"] == turns
    timeouts = [m for m in ctx.recorded if m.source == "timeout"]
    assert len(timeouts) > BOT_TIMEOUT_RUN_LIMIT


async def test_a_waiting_human_keeps_the_match_going(monkeypatch) -> None:
    game = _game(mode="handoff", human=True)
    # The bot's turn in the shared request is its 128th failure in a row, but
    # seat 0 is still waiting in that request, so the human gets to answer.
    answers = iter(["0", "go", ""])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    ctx = _ctx(game, interactive=True)
    outcome = await asyncio.wait_for(game.play(ctx), 5)
    assert outcome.description == "loop over"
    timeouts = [m for m in ctx.recorded if m.source == "timeout"]
    assert len(timeouts) == BOT_TIMEOUT_RUN_LIMIT
    assert ctx.recorded[-1].source == "go" and ctx.recorded[-1].actor_seat == 0


@pytest.mark.parametrize("mode", _MODES)
async def test_play_with_instant_bots_can_be_cancelled(mode: str) -> None:
    # Bots that answer without awaiting never suspend inside wait_for. The
    # loop is bounded so a regression fails here instead of hanging.
    turns = 100_000
    game = _game(mode=mode, turns=turns, ok_every=1)
    task = asyncio.create_task(game.play(_ctx(game)))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert game.played < turns


def _load_run_game() -> Any:
    path = REPO_ROOT / "scripts" / "run_game.py"
    spec = importlib.util.spec_from_file_location("strife_cli_run_game_stall", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _BotPlayer(Player):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.is_bot = True
        self.bot_difficulty = "easy"


def test_run_game_reports_a_stall(monkeypatch) -> None:
    run_game = _load_run_game()

    def _failing_bots(game: Game) -> None:
        async def _fail(request: BotRequest) -> Move:
            raise RuntimeError("bot failed")

        game.bot_move = _fail  # type: ignore[method-assign]

    buf = io.StringIO()
    monkeypatch.setattr(run_game, "Player", _BotPlayer)
    monkeypatch.setattr(run_game, "guard_bot_move", _failing_bots)
    monkeypatch.setattr(sys, "argv", ["run_game.py", "tictactoe", "--replay"])
    monkeypatch.setattr(sys, "stdout", buf)
    cwd = os.getcwd()
    try:
        code = run_game.main()
    finally:
        os.chdir(cwd)
    out = buf.getvalue()
    assert code == 1, out[-2000:]
    assert "Match Stalled" in out
    assert f"{BOT_TIMEOUT_RUN_LIMIT} bot moves in a row failed" in out
    assert "Game Over" not in out
