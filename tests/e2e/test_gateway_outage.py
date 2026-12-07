"""Turn clocks stop while the bot has no gateway connection.

Clicks and slash commands arrive over the gateway, so time spent disconnected
must not count against players. The harness dispatches disconnect, RESUMED
and READY the way discord.py's ``Shard`` and ``AutoShardedConnectionState`` do.
"""

from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path
from typing import Any

import asyncpg
import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import (
    click_tile,
    live_game,
    start_match,
    wait_resumed,
    wait_source,
)
from tests.harness.render import (
    all_public_text,
    find_board,
    refresh_message,
    text,
    tile_button,
)

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

_WARNING = 2
# Header deadlines are whole seconds; allow for that plus scheduler ticks.
_DEADLINE_SLACK = 2.0
_TIMESTAMP = re.compile(r"<t:(\d+):R>")
_CLOCK_SOURCES = {"timeout", "timeout_strike", "bot_takeover", "forfeit"}

_PROBE_TOML = """\
key = "gatewayprobe"
version = "1.0.0"
platform_version = "3.2.0"
dependencies = []
"""

_PROBE_INIT = "from .game import GatewayProbe\nGAME = GatewayProbe\n"

_PROBE_GAME = r"""
import asyncio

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
from strife.presentation.game_ui import add_controls, game_container


@game_metadata_from(
    key="gatewayprobe",
    name="Gateway Probe",
    summary="Gateway outage probe.",
    description="Harness plugin for gateway outage tests.",
    player_count=PlayerCount(minimum=2, maximum=2),
    player_order=PlayerOrder.CREATOR_FIRST,
    bots=(BotSpec("easy", "Always goes"),),
    settings=(
        SettingOption(
            key="mode",
            title="Mode",
            description="Which path to exercise",
            type=OptionType.CHOICE,
            default="race",
            choices=("race", "hang"),
        ),
    ),
)
class GatewayProbe(TurnBasedGame):
    def __init__(self, players, settings, rng):
        super().__init__(players, settings, rng)
        self.current = 0

    def apply_move(self, move: Move) -> None:
        return

    async def bot_move(self, request: BotRequest) -> Move:
        return Move(actor_seat=request.seat, source="go", args={})

    def render(self, ctx: GameContext, *, lead=None, prefix_emoji=None) -> LayoutView:
        view = LayoutView()
        container = game_container(
            ctx, lead=lead or "First to go wins", prefix_emoji=prefix_emoji
        )
        row = ActionRow()
        row.add_button(Button(source="go", label="Go", style=ButtonStyle.PRIMARY))
        add_controls(container, ctx, row)
        view.add_container(container)
        return view

    async def play(self, ctx: GameContext) -> GameOutcome:
        if str(self.setting("mode", "race")) == "hang":
            await ctx.update(self.render(ctx, lead="Probe is hanging"))
            await asyncio.Event().wait()
        seats = {p.seat for p in self.players}
        moves = await ctx.request_inputs(
            self.render(ctx), actors=seats, sources={"go"}, until="any"
        )
        winner = next(iter(moves), None)
        return GameOutcome(
            results={s: Result.WIN if s == winner else Result.LOSS for s in seats},
            summary={},
            description="",
            player_descriptions={s: "Won" if s == winner else "Lost" for s in seats},
        )
"""


def _write_probe(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "plugin.toml").write_text(_PROBE_TOML, encoding="utf-8")
    (dest / "__init__.py").write_text(_PROBE_INIT, encoding="utf-8")
    (dest / "game.py").write_text(_PROBE_GAME, encoding="utf-8")


async def _boot_strike(boot, *, seconds: int) -> BotHarness:
    return await boot(
        games={
            "tictactoe": {
                "turn_timeout_seconds": seconds,
                "turn_timeout_consequence": "strike",
                "turn_timeout_max_strikes": 3,
                "settings_overrides": {"first_move": "creator"},
            }
        },
        defaults={"turn_warning_seconds": _WARNING, "play_hang_seconds": 45},
    )


async def _boot_probe(boot, *, mode: str, seconds: int = 20, hang: int = 45):
    return await boot(
        plugins={"gatewayprobe": _write_probe},
        games={
            "gatewayprobe": {
                "enabled": True,
                "turn_timeout_seconds": seconds,
                "play_hang_seconds": hang,
                "settings_overrides": {"mode": mode},
            }
        },
    )


def _header_deadline(harness: BotHarness, thread_id: int, player: Any) -> int | None:
    """Unix deadline the thread header shows for ``player``, if it shows one."""
    line = harness.t_pattern("lobby.awaiting_action_line")
    for message in harness.thread_messages(thread_id):
        body = text(message)
        if player.mention in body and line.search(body):
            stamps = _TIMESTAMP.findall(body)
            if stamps:
                return int(stamps[-1])
    return None


async def _wait_header_deadline(
    harness: BotHarness, thread_id: int, player: Any
) -> int:
    await harness.wait_for(
        lambda: _header_deadline(harness, thread_id, player) is not None,
        timeout=15.0,
        message="header never showed a deadline for the player",
    )
    deadline = _header_deadline(harness, thread_id, player)
    assert deadline is not None
    return deadline


async def _alice_on_the_clock(harness: BotHarness) -> tuple[Any, int, int]:
    """Start tic-tac-toe with Alice to move; return thread, match id, header deadline."""
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    deadline = await _wait_header_deadline(harness, thread.id, harness.alice)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    return thread, int(row["id"]), deadline


async def _clock_moves(harness: BotHarness, match_id: int) -> list[Any]:
    return [m for m in await harness.moves(match_id) if m["source"] in _CLOCK_SOURCES]


async def _assert_nothing_fired(
    harness: BotHarness, thread_id: int, match_id: int
) -> None:
    blob = all_public_text(harness, thread_id)
    assert not harness.shows(blob, "match.turn_warning"), blob
    assert not harness.shows(
        blob, "match.strike_title", player=harness.alice.mention
    ), blob
    assert await _clock_moves(harness, match_id) == []
    row = await harness.match_row(match_id=match_id)
    assert row is not None and row["status"] == "live", row


async def test_outage_longer_than_the_timeout_fires_nothing(boot) -> None:
    seconds = 5
    harness = await _boot_strike(boot, seconds=seconds)
    thread, match_id, _ = await _alice_on_the_clock(harness)

    await harness.gateway_disconnect()
    # Past the warning, the timeout and a few scheduler ticks.
    await asyncio.sleep(seconds + 3)
    await _assert_nothing_fired(harness, thread.id, match_id)

    await harness.gateway_resume()
    await asyncio.sleep(0.5)
    await _assert_nothing_fired(harness, thread.id, match_id)


async def test_reconnect_gives_back_the_time_and_the_player_moves(boot) -> None:
    seconds = 8
    harness = await _boot_strike(boot, seconds=seconds)
    thread, match_id, before = await _alice_on_the_clock(harness)

    went_down = time.time()
    await harness.gateway_disconnect()
    await asyncio.sleep(seconds + 1)
    await _assert_nothing_fired(harness, thread.id, match_id)

    came_up = time.time()
    # A new session (READY + GUILD_CREATE), not a RESUME.
    await harness.gateway_reconnect()

    after = _header_deadline(harness, thread.id, harness.alice)
    assert after is not None
    assert abs((after - before) - (came_up - went_down)) <= _DEADLINE_SLACK, (
        before,
        after,
        came_up - went_down,
    )
    assert after > time.time()

    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    board = await click_tile(harness.alice, board, 0, 0)
    assert tile_button(board, 0, 0).disabled
    await _wait_header_deadline(harness, thread.id, harness.bob)
    assert await _clock_moves(harness, match_id) == []
    row = await harness.match_row(match_id=match_id)
    assert row is not None and row["status"] == "live"


async def test_idle_player_still_times_out_after_reconnect(boot) -> None:
    seconds = 5
    harness = await _boot_strike(boot, seconds=seconds)
    thread, match_id, before = await _alice_on_the_clock(harness)

    went_down = time.time()
    await harness.gateway_disconnect()
    remaining = before - went_down
    await asyncio.sleep(seconds + 2)
    await _assert_nothing_fired(harness, thread.id, match_id)

    await harness.gateway_resume()
    resumed = time.monotonic()

    async def _struck() -> bool:
        return any(
            m["source"] == "timeout_strike"
            for m in await _clock_moves(harness, match_id)
        )

    await harness.wait_for(
        _struck, timeout=remaining + 10, message="idle player never timed out"
    )
    elapsed = time.monotonic() - resumed
    # The rest of her turn, not a fresh one and not zero.
    assert remaining - _DEADLINE_SLACK <= elapsed <= remaining + 5, (
        remaining,
        elapsed,
    )
    await harness.wait_for(
        lambda: harness.shows(
            all_public_text(harness, thread.id),
            "match.strike_title",
            player=harness.alice.mention,
        ),
        message="strike notice never posted",
    )
    row = await harness.match_row(match_id=match_id)
    assert row is not None and row["status"] == "live"


async def test_repeated_disconnects_credit_the_outage_once(boot) -> None:
    seconds = 5
    harness = await _boot_strike(boot, seconds=seconds)
    thread, match_id, before = await _alice_on_the_clock(harness)

    went_down = time.time()
    await harness.gateway_disconnect()
    await asyncio.sleep(3)
    # discord.py dispatches another disconnect for each failed reconnect.
    await harness.gateway_disconnect()
    await asyncio.sleep(3)
    await harness.gateway_disconnect()
    await _assert_nothing_fired(harness, thread.id, match_id)

    came_up = time.time()
    await harness.gateway_resume()
    # A second "connected" signal for the same outage changes nothing.
    await harness.gateway_resume()

    after = _header_deadline(harness, thread.id, harness.alice)
    assert after is not None
    assert abs((after - before) - (came_up - went_down)) <= _DEADLINE_SLACK, (
        before,
        after,
        came_up - went_down,
    )


async def test_outage_on_another_shard_does_not_pause_the_match(boot) -> None:
    seconds = 4
    harness = await _boot_strike(boot, seconds=seconds)
    harness.set_shard_count(2)
    _, match_id, _ = await _alice_on_the_clock(harness)

    await harness.gateway_disconnect(1 - harness.shard_of())

    async def _struck() -> bool:
        return any(
            m["source"] == "timeout_strike"
            for m in await _clock_moves(harness, match_id)
        )

    await harness.wait_for(
        _struck, timeout=seconds + 8, message="timeout paused by another shard"
    )
    await harness.gateway_resume(1 - harness.shard_of())
    row = await harness.match_row(match_id=match_id)
    assert row is not None and row["status"] == "live"


async def test_reconnect_without_an_outage_changes_no_deadline(boot) -> None:
    seconds = 6
    harness = await _boot_strike(boot, seconds=seconds)
    thread, match_id, before = await _alice_on_the_clock(harness)

    # Like the first READY at boot: no disconnect came before it.
    await harness.gateway_reconnect()
    await harness.gateway_resume()
    assert _header_deadline(harness, thread.id, harness.alice) == before

    async def _struck() -> bool:
        return any(
            m["source"] == "timeout_strike"
            for m in await _clock_moves(harness, match_id)
        )

    await harness.wait_for(
        _struck,
        timeout=max(0.0, before - time.time()) + 6,
        message="idle player never timed out",
    )


async def test_hang_watchdog_waits_out_an_outage(boot) -> None:
    hang = 4
    harness = await _boot_probe(boot, mode="hang", hang=hang)
    thread = await start_match(harness, "gatewayprobe", creator=harness.alice, bots=1)
    await harness.wait_for(
        lambda: "Probe is hanging" in all_public_text(harness, thread.id),
        timeout=15.0,
        message="probe board never posted",
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None

    await harness.gateway_disconnect()
    await asyncio.sleep(hang + 2)
    live = await harness.match_row(match_id=int(row["id"]))
    assert live is not None and live["status"] == "live", live
    blob = all_public_text(harness, thread.id)
    assert not harness.shows(blob, "match.session_crashed"), blob

    await harness.gateway_resume()
    # Still a watchdog: a game that stays stuck after the outage is caught.
    finished = await harness.wait_status(row, "abandoned", timeout=hang + 10)
    assert finished["status"] == "abandoned"
    await harness.wait_for(
        lambda: harness.shows(
            all_public_text(harness, thread.id), "match.session_crashed"
        ),
        message="hang notice never posted",
    )


async def test_bot_waits_for_the_gateway_in_a_first_to_act_window(boot) -> None:
    # 20s window: bots wait min(8, max(2, 20 * 0.2)) = 4s before taking it.
    harness = await _boot_probe(boot, mode="race", seconds=20)
    thread = await start_match(harness, "gatewayprobe", creator=harness.alice, bots=1)
    await wait_source(harness, thread.id, "go")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])

    await harness.gateway_disconnect()
    await asyncio.sleep(5.5)
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live", live
    assert not any(m["source"] == "go" for m in await harness.moves(match_id))

    await harness.gateway_resume()
    board = await wait_source(harness, thread.id, "go")
    await harness.alice.click(board, source="go")
    finished = await harness.wait_status(row, "completed", timeout=10.0)
    assert finished["status"] == "completed"
    seats = await harness.player_seats(match_id)
    goes = [m for m in await harness.moves(match_id) if m["source"] == "go"]
    assert [m["actor_seat"] for m in goes] == [seats[harness.alice.id]], goes


# Chess keeps its own clocks, computed from the stored move timestamps, so the
# outage has to reach the game through the log as well as the host deadline.
_CHESS_CLOCK = 60.0
_BLACK_CLOCK = re.compile(r"Black: `(\d+):(\d+)`")


async def _clocked_chess(harness: BotHarness) -> tuple[Any, int]:
    thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"color": "white", "clock": 1},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    assert int(row["settings"]["clock_minutes"]) == 1
    return thread, int(row["id"])


async def _chess_move(user: Any, thread_id: int, notation: str) -> None:
    await user.slash("chess", "move", channel=thread_id, move=notation)


def _clocks_by_color(harness: BotHarness, thread_id: int) -> tuple[float, float]:
    game = live_game(harness, thread_id)
    return game.clocks[game.white_seat], game.clocks[1 - game.white_seat]


def _black_seconds(body: str) -> int:
    match = _BLACK_CLOCK.search(body)
    assert match is not None, body
    return int(match.group(1)) * 60 + int(match.group(2))


async def test_chess_clock_is_not_charged_for_a_short_outage(
    harness: BotHarness,
) -> None:
    outage = 6.0
    thread, match_id = await _clocked_chess(harness)
    await _chess_move(harness.alice, thread.id, "f3")

    # Bob is on the clock with far more than the outage left.
    await harness.gateway_disconnect()
    await asyncio.sleep(outage)
    await harness.gateway_resume()
    await _chess_move(harness.bob, thread.id, "e5")

    white, black = _clocks_by_color(harness, thread.id)
    assert black >= _CHESS_CLOCK - outage / 2, (white, black)
    assert white > _CHESS_CLOCK - outage / 2, (white, black)

    # The credit is in the log, so catch-up after a restart rebuilds it.
    await harness.restart()
    await wait_resumed(harness, thread.id)
    assert _clocks_by_color(harness, thread.id) == pytest.approx(
        (white, black), abs=1e-3
    )

    await _chess_move(harness.alice, thread.id, "g4")
    await _chess_move(harness.bob, thread.id, "Qh4")
    finished = await harness.wait_status(match_id, "completed")

    # And so does the replay of the finished match.
    replay = await harness.alice.slash(
        "strife", subcommand="replay", match=finished["code"]
    )
    view = replay.view()
    await harness.alice.click(view, source="last")
    shown = _black_seconds(text(refresh_message(harness, view)))
    assert shown >= _CHESS_CLOCK - outage / 2, shown


async def _rewind_live_start(db_url: str, _config_dir, _plugins_dir) -> None:
    """Stand-in for a white player who already spent most of the clock."""
    conn = await asyncpg.connect(db_url)
    try:
        await conn.execute(
            """
            UPDATE matches
            SET started_at = started_at - interval '45 seconds'
            WHERE status = 'live'
            """
        )
    finally:
        await conn.close()


async def test_chess_outage_longer_than_the_clock_does_not_flag(
    harness: BotHarness,
) -> None:
    outage = 20.0
    thread, match_id = await _clocked_chess(harness)
    await harness.restart(before_boot=_rewind_live_start)
    await wait_resumed(harness, thread.id)

    # About 15s of Alice's clock is left; the outage is longer than that.
    await harness.gateway_disconnect()
    await asyncio.sleep(outage)
    await harness.gateway_resume()
    await _chess_move(harness.alice, thread.id, "e4")

    row = await harness.match_row(match_id=match_id)
    assert row is not None and row["status"] == "live", row["outcome"]
    game = live_game(harness, thread.id)
    assert [move.uci() for move in game.board.move_stack] == ["e2e4"]
    white, black = _clocks_by_color(harness, thread.id)
    assert 0 < white < _CHESS_CLOCK - 40, (white, black)
    assert black == _CHESS_CLOCK
