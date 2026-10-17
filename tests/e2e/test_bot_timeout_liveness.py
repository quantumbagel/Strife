"""A run of failed bot moves must not keep a match alive forever."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import pytest

from strife.session.types import BOT_TIMEOUT_RUN_LIMIT
from tests.harness.bot import BotHarness
from tests.harness.driver import start_match, wait_source
from tests.harness.render import all_public_text, find_lobby

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

_TOML = """\
key = "liveness"
version = "1.0.0"
platform_version = "3.2.0"
dependencies = []
"""

_INIT = "from .game import Liveness\nGAME = Liveness\n"

_GAME = r"""
from strife.engine import (
    BotRequest,
    BotSpec,
    GameContext,
    GameOutcome,
    Move,
    OptionType,
    PlayerCount,
    PlayerOrder,
    Result,
    SettingOption,
    TurnBasedGame,
    game_metadata_from,
)
from strife.presentation.components import ActionRow, Button, ButtonStyle, LayoutView
from strife.presentation.game_ui import action_status, add_controls, game_container

_MODES = ("spin", "once", "handoff")


@game_metadata_from(
    key="liveness",
    name="Liveness",
    summary="Bot-timeout liveness probe.",
    description="Harness plugin whose bots always fail.",
    player_count=PlayerCount(minimum=2, maximum=2),
    player_order=PlayerOrder.CREATOR_FIRST,
    bots=(BotSpec("easy", "Always fails"),),
    settings=(
        SettingOption(
            key="mode",
            title="Mode",
            description="Which liveness path to exercise",
            type=OptionType.CHOICE,
            default="spin",
            choices=_MODES,
        ),
    ),
)
class Liveness(TurnBasedGame):
    def __init__(self, players, settings, rng):
        super().__init__(players, settings, rng)
        self.current = 0

    def apply_move(self, move: Move) -> None:
        return

    async def bot_move(self, request: BotRequest) -> Move:
        raise RuntimeError("liveness bot_move failed")

    def _done(self) -> GameOutcome:
        seats = [p.seat for p in self.players]
        return GameOutcome(
            results={seat: Result.WIN for seat in seats},
            summary={},
            description="",
            player_descriptions={seat: "Done" for seat in seats},
        )

    def _seat(self, *, bot: bool) -> int:
        return next(p.seat for p in self.players if p.is_bot is bot)

    def render(self, ctx: GameContext, *, lead=None, prefix_emoji=None) -> LayoutView:
        view = LayoutView()
        container = game_container(
            ctx,
            lead=lead or action_status(ctx, self.players[self.current]),
            prefix_emoji=prefix_emoji,
        )
        row = ActionRow()
        row.add_button(Button(source="go", label="Go", style=ButtonStyle.PRIMARY))
        add_controls(container, ctx, row)
        view.add_container(container)
        return view

    async def play(self, ctx: GameContext) -> GameOutcome:
        mode = str(self.setting("mode", "spin"))
        bot = self._seat(bot=True)
        human = self._seat(bot=False)
        if mode == "once":
            self.current = human
            await self.take_turn(ctx, {"go"})
            self.current = bot
            await self.take_turn(ctx, {"go"})
            return self._done()
        if mode == "handoff":
            self.current = bot
            await self.take_turn(ctx, {"go"})
            self.current = human
            await self.take_turn(ctx, {"go"})
            return self._done()
        while True:
            self.current = bot
            await self.take_turn(ctx, {"go"})
"""


def _write_liveness(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "plugin.toml").write_text(_TOML, encoding="utf-8")
    (dest / "__init__.py").write_text(_INIT, encoding="utf-8")
    (dest / "game.py").write_text(_GAME, encoding="utf-8")


async def _boot(boot, *, mode: str, hang: int = 2) -> BotHarness:
    return await boot(
        plugins={"liveness": _write_liveness},
        games={
            "liveness": {
                "enabled": True,
                "play_hang_seconds": hang,
                "turn_timeout_seconds": 30,
                "turn_timeout_max_strikes": 3,
                "settings_overrides": {"mode": mode},
            }
        },
    )


async def _timeout_rows(harness: BotHarness, match_id: int) -> list[Any]:
    return [
        move
        for move in await harness.moves(match_id)
        if move["source"] == "timeout" and move["kind"] == "system"
    ]


async def test_bot_timeout_run_abandons_the_match(boot) -> None:
    harness = await _boot(boot, mode="spin", hang=2)
    # Each failed bot move logs an exception. The run is capped, but that
    # log line is not what this test is checking.
    logger = logging.getLogger("strife.session")
    previous = logger.level
    logger.setLevel(logging.CRITICAL)
    try:
        thread = await start_match(harness, "liveness", creator=harness.alice, bots=1)
        row = await harness.match_row(thread_id=thread.id)
        assert row is not None
        match_id = int(row["id"])
        finished = await harness.wait_status(row, "abandoned", timeout=15.0)
    finally:
        logger.setLevel(previous)

    assert finished["status"] == "abandoned"
    notice = all_public_text(harness, thread.id)
    assert harness.shows(notice, "match.session_stalled"), notice
    assert not harness.shows(notice, "match.session_crashed"), notice

    async def _described() -> bool:
        blob = all_public_text(harness, harness.games_channel_id)
        return harness.shows(blob, "match.session_stalled_description")

    await harness.wait_for(
        _described, timeout=8.0, message="stall description never posted"
    )
    moves = await harness.moves(match_id)
    timeouts = await _timeout_rows(harness, match_id)
    # The first failure is only that turn. The match ends at the run cap,
    # not after one timeout and not after an unbounded spin.
    assert len(timeouts) == BOT_TIMEOUT_RUN_LIMIT, [
        (m["source"], m["kind"]) for m in moves
    ]
    assert not any(m["source"] == "go" for m in moves), moves
    ended = [m for m in moves if m["source"] == "game_end"]
    assert len(ended) == 1
    assert (ended[0]["arguments"] or {}).get("reason") == "stalled"
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    find_lobby(harness, source="join")


async def test_one_bot_timeout_does_not_end_the_match(boot) -> None:
    harness = await _boot(boot, mode="once", hang=2)
    thread = await start_match(harness, "liveness", creator=harness.alice, bots=1)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])
    board = await wait_source(harness, thread.id, "go")
    await harness.alice.click(board, source="go")
    finished = await harness.wait_status(row, "completed", timeout=10.0)
    assert finished["status"] == "completed"
    moves = await harness.moves(match_id)
    assert any(m["source"] == "go" and m["kind"] == "game" for m in moves), moves
    assert len(await _timeout_rows(harness, match_id)) == 1
    notice = all_public_text(harness, thread.id)
    assert not harness.shows(notice, "match.session_stalled"), notice


async def test_human_turn_after_a_bot_timeout_is_not_a_stall(boot) -> None:
    hang = 2
    harness = await _boot(boot, mode="handoff", hang=hang)
    thread = await start_match(harness, "liveness", creator=harness.alice, bots=1)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])

    async def _bot_timed_out() -> bool:
        return bool(await _timeout_rows(harness, match_id))

    await harness.wait_for(
        _bot_timed_out, timeout=8.0, message="bot timeout never logged"
    )
    await wait_source(harness, thread.id, "go")
    # Longer than play_hang_seconds. The human is the one who can act.
    await asyncio.sleep(hang + 1.5)
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live", live
    board = await wait_source(harness, thread.id, "go")
    await harness.alice.click(board, source="go")
    finished = await harness.wait_status(row, "completed", timeout=10.0)
    assert finished["status"] == "completed"
    assert len(await _timeout_rows(harness, match_id)) == 1
