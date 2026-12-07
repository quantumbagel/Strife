"""A live-host loop where only bots act must still yield to the event loop.

``bot_move`` may be fully synchronous and the session lock is uncontended, so
nothing on the all-bot paths of ``_request_input`` / ``_request_inputs`` is
guaranteed to suspend. Without a yield per bot turn such a loop starves
heartbeats, cancellation and the hang watchdog.

The probe game runs a fixed number of bot-only turns while a sibling task
counts event-loop turns. Every bot turn must let that task run. The loop is
finite, so a regression fails the assertion instead of hanging the suite.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.harness.driver import start_match

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(45)]

TURNS = 60

_TOML = """\
key = "botloop"
version = "1.0.0"
platform_version = "3.2.0"
dependencies = []
"""

_INIT = "from .game import BotLoop\nGAME = BotLoop\n"

_GAME = r"""
import asyncio
import json
from pathlib import Path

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

_PROBE = Path(__file__).with_name("probe.json")
_MODES = ("single", "any", "all")


@game_metadata_from(
    key="botloop",
    name="Bot loop",
    summary="Bots-only loop liveness probe.",
    description="Harness plugin that asks only its bot for moves.",
    player_count=PlayerCount(minimum=2, maximum=2),
    player_order=PlayerOrder.CREATOR_FIRST,
    bots=(BotSpec("easy", "Answers at once"),),
    settings=(
        SettingOption(
            key="mode",
            title="Mode",
            description="Which request path to exercise",
            type=OptionType.CHOICE,
            default="single",
            choices=_MODES,
        ),
        SettingOption(
            key="turns",
            title="Turns",
            description="Bot-only turns to run",
            type=OptionType.INT,
            default=10,
            minimum=1,
            maximum=1000,
        ),
    ),
)
class BotLoop(TurnBasedGame):
    def __init__(self, players, settings, rng):
        super().__init__(players, settings, rng)
        self.current = 0

    def apply_move(self, move: Move) -> None:
        return

    async def bot_move(self, request: BotRequest) -> Move:
        # No await: the bot answers without ever suspending.
        return Move(actor_seat=request.seat, source="go", args={})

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
        mode = str(self.setting("mode", "single"))
        turns = int(self.setting("turns", 10))
        bot = next(p.seat for p in self.players if p.is_bot)
        self.current = bot
        ticks = 0

        async def ticker() -> None:
            nonlocal ticks
            while True:
                ticks += 1
                await asyncio.sleep(0)

        task = asyncio.create_task(ticker())
        await asyncio.sleep(0)
        starved = 0
        try:
            for _ in range(turns):
                before = ticks
                view = self.render(ctx)
                if mode == "single":
                    await ctx.request_input(view, actor=bot, sources={"go"})
                else:
                    await ctx.request_inputs(
                        view, actors={bot}, sources={"go"}, until=mode
                    )
                if ticks == before:
                    starved += 1
        finally:
            task.cancel()
        _PROBE.write_text(json.dumps({"turns": turns, "starved": starved}))
        seats = [p.seat for p in self.players]
        return GameOutcome(
            results={seat: Result.DRAW for seat in seats},
            summary={},
            description="",
            player_descriptions={seat: "Done" for seat in seats},
        )
"""


def _write_botloop(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "plugin.toml").write_text(_TOML, encoding="utf-8")
    (dest / "__init__.py").write_text(_INIT, encoding="utf-8")
    (dest / "game.py").write_text(_GAME, encoding="utf-8")


@pytest.mark.parametrize(
    "mode",
    [
        pytest.param("single", id="request_input"),
        pytest.param("any", id="request_inputs-any"),
        pytest.param("all", id="request_inputs-all"),
    ],
)
async def test_bots_only_loop_yields_every_turn(boot, tmp_path, mode: str) -> None:
    plugin_dirs: list[Path] = []

    def _install(dest: Path) -> None:
        plugin_dirs.append(dest)
        _write_botloop(dest)

    harness = await boot(
        plugins={"botloop": _install},
        games={
            "botloop": {
                "enabled": True,
                "turn_timeout_seconds": 30,
                "settings_overrides": {"mode": mode, "turns": TURNS},
            }
        },
    )
    thread = await start_match(harness, "botloop", creator=harness.alice, bots=1)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await harness.wait_status(row, "completed", timeout=15.0)
    assert finished["status"] == "completed"

    probe = json.loads((plugin_dirs[0] / "probe.json").read_text())
    assert probe["turns"] == TURNS
    # Each bot turn must have suspended at least once so another task ran.
    assert probe["starved"] == 0, probe
