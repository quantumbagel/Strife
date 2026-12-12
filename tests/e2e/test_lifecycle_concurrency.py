"""Scheduler isolation, shutdown mid-end, resume catch-up, takeover prompts, writer failure.

Regression tests for races between the AFK scheduler, match endings, shutdown and
resume. A few hold one internal step on a gate so the race is deterministic.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest

from strife.session.context import LiveContext
from strife.session.io import SessionIOMixin
from tests.harness.bot import BotHarness
from tests.harness.driver import (
    click_tile,
    is_finished_status,
    occupancy,
    start_match,
)
from tests.harness.render import all_public_text, buttons, find_board

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]


def _ttt(seconds: int, consequence: str) -> dict[str, Any]:
    return {
        "defaults": {
            "turn_timeout_seconds": seconds,
            "turn_warning_seconds": 1,
            "turn_timeout_consequence": consequence,
        },
        "games": {
            "tictactoe": {
                "turn_timeout_seconds": seconds,
                "turn_timeout_consequence": consequence,
                "settings_overrides": {"first_move": "creator"},
            }
        },
    }


def _session(harness: BotHarness, thread_id: int) -> Any:
    session = harness.bot.sessions.get_game(int(thread_id))
    assert session is not None, f"no live session for thread {thread_id}"
    return session


async def _sources(harness: BotHarness, match_id: int) -> list[str]:
    return [m["source"] for m in await harness.moves(match_id)]


# ---------------------------------------------------------------------------
# One match's end must not freeze the scheduler for every other match.
# ---------------------------------------------------------------------------


async def test_slow_match_end_does_not_hold_up_other_timeouts(boot) -> None:
    harness = await boot(**_ttt(2, "game_ends"))
    thread_a = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    session_a = _session(harness, thread_a.id)
    gate = asyncio.Event()
    entered = asyncio.Event()
    original = session_a.cancel

    async def held_cancel(*args: Any, **kwargs: Any) -> bool:
        # Stands in for a slow finalize: DB retries, final_view, Discord edits.
        entered.set()
        await gate.wait()
        return await original(*args, **kwargs)

    session_a.cancel = held_cancel
    try:
        thread_b = await start_match(
            harness, "tictactoe", creator=harness.carol, joiners=[harness.dave]
        )
        await asyncio.wait_for(entered.wait(), timeout=15.0)
        row_b = await harness.match_row(thread_id=thread_b.id)
        assert row_b is not None
        ended_b = await harness.wait_status(
            row_b, "abandoned", "completed", timeout=15.0
        )
        assert is_finished_status(ended_b["status"])
        row_a = await harness.match_row(thread_id=thread_a.id)
        assert row_a is not None and row_a["status"] == "live"
    finally:
        gate.set()
    ended_a = await harness.wait_status(row_a, "abandoned", "completed", timeout=15.0)
    assert is_finished_status(ended_a["status"])


# ---------------------------------------------------------------------------
# Shutdown while a timeout is ending a match: the match is paused, not lost.
# ---------------------------------------------------------------------------


async def test_shutdown_during_timeout_end_pauses_the_match(boot) -> None:
    harness = await boot(**_ttt(2, "game_ends"))
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    await click_tile(harness.alice, board, 0, 0)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    session = _session(harness, thread.id)
    entered = asyncio.Event()
    original = session._end_match

    async def held_end(*args: Any, **kwargs: Any) -> None:
        # The scheduler is inside cancel() with _ending set when shutdown lands.
        entered.set()
        await asyncio.Event().wait()
        await original(*args, **kwargs)

    session._end_match = held_end
    await asyncio.wait_for(entered.wait(), timeout=15.0)
    assert session._ending and not session._finalized

    seen: dict[str, Any] = {}

    async def _while_down(_db_url: str, _config: Path, _plugins: Path) -> None:
        seen["row"] = await harness.match_row(match_id=match_id)
        seen["sources"] = await _sources(harness, match_id)

    started = time.monotonic()
    await harness.restart(before_boot=_while_down)
    assert time.monotonic() - started < 30.0
    # Paused with its log stored: still live, every move kept, no end row.
    assert seen["row"]["status"] == "live"
    assert "tile_00" in seen["sources"]
    assert "game_end" not in seen["sources"]
    blob = all_public_text(harness, thread.id)
    assert harness.shows(blob, "match.session_paused"), blob
    await harness.wait_for(
        lambda: harness.shows(
            all_public_text(harness, thread.id), "match.session_resumed"
        ),
        timeout=15.0,
        message="paused match did not resume on the next boot",
    )


# ---------------------------------------------------------------------------
# A forfeit during resume catch-up waits for the game to be rebuilt.
# ---------------------------------------------------------------------------


async def test_forfeit_during_catchup_waits_for_rebuild(
    boot, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = await boot(**_ttt(120, "game_ends"))
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    await click_tile(harness.alice, board, 0, 0)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])

    gate = asyncio.Event()
    held = asyncio.Event()
    original = LiveContext._after_catchup_consume

    async def slow_catchup(self: LiveContext) -> None:
        if self._log is not None and self._log.at_end() and not gate.is_set():
            held.set()
            await gate.wait()
        await original(self)

    monkeypatch.setattr(LiveContext, "_after_catchup_consume", slow_catchup)
    try:
        await harness.restart()
        await asyncio.wait_for(held.wait(), timeout=15.0)
        await harness.bot.wait_until_live_resumed()
        session = _session(harness, thread.id)
        assert session.ctx._catching_up

        forfeit = asyncio.create_task(
            harness.alice.slash("strife", subcommand="forfeit", channel=thread.id)
        )
        await asyncio.sleep(0.75)
        assert not forfeit.done(), "forfeit did not wait for catch-up"
        sources = await _sources(harness, match_id)
        assert "forfeit" not in sources and "game_end" not in sources
        live = await harness.match_row(match_id=match_id)
        assert live is not None and live["status"] == "live"
    finally:
        gate.set()
    result = await asyncio.wait_for(forfeit, timeout=20.0)
    assert harness.shows(result.text(), "match.forfeited"), result.text()
    ended = await harness.wait_status(match_id, "abandoned", "completed")
    assert is_finished_status(ended["status"])
    results = await harness.player_results(match_id)
    assert results[harness.alice.id] == "loss"
    assert results[harness.bob.id] == "win"


# ---------------------------------------------------------------------------
# Bot takeover asks the bot with the seat's own prompt, like a normal bot turn.
# ---------------------------------------------------------------------------

_PROMPTS_TOML = """\
key = "prompts"
version = "1.0.0"
platform_version = "3.0.0"
dependencies = []
"""

_PROMPTS_INIT = "from .game import Prompts\nGAME = Prompts\n"

_PROMPTS_GAME = r"""
from strife.engine import (
    BotRequest,
    BotSpec,
    GameContext,
    GameOutcome,
    Move,
    PlayerCount,
    PlayerOrder,
    Result,
    SeatPrompt,
    TurnBasedGame,
    game_metadata_from,
)
from strife.presentation.components import ActionRow, Button, ButtonStyle, LayoutView
from strife.presentation.game_ui import add_controls, game_container


@game_metadata_from(
    key="prompts",
    name="Prompts",
    summary="Per-seat prompt plugin.",
    description="Every seat acts at once with its own prompt.",
    player_count=PlayerCount(minimum=2, maximum=4),
    player_order=PlayerOrder.CREATOR_FIRST,
    bots=(BotSpec("easy", "Echoes its prompt"),),
)
class Prompts(TurnBasedGame):
    def apply_move(self, move: Move) -> None:
        return None

    async def bot_move(self, request: BotRequest) -> Move:
        return Move(
            actor_seat=request.seat,
            source="go",
            args={"prompt": request.description or ""},
        )

    def render(self, ctx: GameContext, *, lead=None, prefix_emoji=None) -> LayoutView:
        view = LayoutView()
        container = game_container(ctx, lead=lead)
        row = ActionRow()
        row.add_button(Button(source="go", label="Go", style=ButtonStyle.PRIMARY))
        add_controls(container, ctx, row)
        view.add_container(container)
        return view

    async def play(self, ctx: GameContext) -> GameOutcome:
        seats = {p.seat for p in self.players}
        await ctx.request_inputs(
            self.render(ctx),
            actors=seats,
            sources={"go"},
            description="shared prompt",
            per_seat={seat: SeatPrompt(description=f"seat-{seat}") for seat in seats},
        )
        return GameOutcome(
            results={seat: Result.DRAW for seat in seats},
            summary={},
            description="",
            player_descriptions={seat: "Draw" for seat in seats},
        )
"""


def _write_prompts(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "plugin.toml").write_text(_PROMPTS_TOML, encoding="utf-8")
    (dest / "__init__.py").write_text(_PROMPTS_INIT, encoding="utf-8")
    (dest / "game.py").write_text(_PROMPTS_GAME, encoding="utf-8")


async def test_takeover_bot_gets_the_seat_prompt(boot) -> None:
    harness = await boot(
        plugins={"prompts": _write_prompts},
        defaults={"turn_timeout_seconds": 2, "turn_warning_seconds": 1},
        games={
            "prompts": {
                "enabled": True,
                "turn_timeout_seconds": 2,
                "turn_timeout_consequence": "abandon",
            }
        },
    )
    thread = await start_match(
        harness, "prompts", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])

    async def _bot_moved() -> bool:
        return any(
            m["source"] == "go" and m["kind"] == "game"
            for m in await harness.moves(match_id)
        )

    await harness.wait_for(_bot_moved, timeout=15.0, message="takeover bot never moved")
    for move in await harness.moves(match_id):
        if move["source"] != "go":
            continue
        args = move["arguments"]
        if isinstance(args, str):
            args = json.loads(args)
        assert args["prompt"] == f"seat-{move['actor_seat']}", args


# ---------------------------------------------------------------------------
# A failed resume notice does not abandon a match that is already running.
# ---------------------------------------------------------------------------


async def test_resume_notice_failure_keeps_the_match_running(
    boot, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = await boot(**_ttt(120, "game_ends"))
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    await click_tile(harness.alice, board, 0, 0)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])

    resumed_text = harness.t("match.session_resumed")
    original = SessionIOMixin._notify_thread

    async def flaky(self: Any, content: str) -> None:
        if content == resumed_text:
            raise OSError("connection reset by peer")
        await original(self, content)

    monkeypatch.setattr(SessionIOMixin, "_notify_thread", flaky)
    await harness.restart()
    await harness.bot.wait_until_live_resumed()

    def _live_again() -> bool:
        session = harness.bot.sessions.get_game(thread.id)
        if session is None or session.ctx._catching_up:
            return False
        board = find_board(harness, thread.id, source_prefix="tile_", count=9)
        return any(
            (b.source or "").startswith("tile_") and not b.disabled
            for b in buttons(board)
        )

    await harness.wait_for(
        _live_again, timeout=15.0, message="resumed match never went live"
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    await click_tile(harness.bob, board, 1, 0)

    async def _stored() -> bool:
        return "tile_10" in await _sources(harness, match_id)

    await harness.wait_for(_stored, message="move after resume never stored")


# ---------------------------------------------------------------------------
# A move the database refuses closes the row instead of leaving it live.
# ---------------------------------------------------------------------------


async def test_writer_refused_move_abandons_the_row(boot) -> None:
    harness = await boot(**_ttt(120, "game_ends"))
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    session = _session(harness, thread.id)
    writer = session._move_writer
    assert writer is not None
    original = writer._append

    async def refuse_tiles(mid: int, moves: list[Any]) -> None:
        if any(m.source.startswith("tile_") for m in moves):
            raise TypeError("Object of type set is not JSON serializable")
        await original(mid, moves)

    writer._append = refuse_tiles
    await click_tile(harness.alice, board, 0, 0)

    ended = await harness.wait_status(match_id, "abandoned", timeout=15.0)
    assert ended["status"] == "abandoned"
    moves = await harness.moves(match_id)
    sources = [m["source"] for m in moves]
    assert "tile_00" not in sources
    assert sources[-1] == "game_end"
    indexes = [int(m["turn_index"]) for m in moves]
    assert indexes == list(range(indexes[0], indexes[0] + len(indexes))), indexes

    await harness.wait_for(
        lambda: harness.shows(all_public_text(harness, thread.id), "match.interrupted"),
        message="writer failure never posted the interrupted notice",
    )
    await harness.wait_for(
        lambda: occupancy(harness, harness.alice.id) is None,
        message="alice still seated after the writer failed",
    )
