"""Chess clock accounting, executed without Discord.

These tests encode the real time-control rule: a move that arrives after the
clock has already hit zero does not count, and increment is not added to a
flagged clock.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from strife.config.emoji import load_emoji_config
from strife.engine.log import PAUSE_SOURCE, LogEntryKind
from strife.engine.pauses import pause_args
from strife.engine.players import Move, Player
from strife.engine.replay import run_replay
from strife.engine.testing import MockContext
from strife.games.chess.game import Chess
from strife.presentation.emoji import EmojiResolver

_EMOJI = EmojiResolver(load_emoji_config(Path("config/emoji.yaml"))).bind_game(
    "chess"
)
_START = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def _game(*, increment: int) -> Chess:
    players = [
        Player(seat=0, user_id=1, display_name="White"),
        Player(seat=1, user_id=2, display_name="Black"),
    ]
    return Chess(
        players,
        {
            "variant": "standard",
            "clock_minutes": 1,
            "increment_seconds": increment,
            "color": "white",
            "creator_id": 1,
        },
        random.Random(0),
    )


def _overdue(game: Chess) -> tuple[int, Move]:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    game.last_move_time = start
    mover = game.current
    move = Move(
        actor_seat=mover,
        source="e2e4",
        created_at=start + timedelta(seconds=90),
    )
    return mover, move


def test_flagged_clock_does_not_gain_increment() -> None:
    game = _game(increment=10)
    assert game.time_control_active
    assert game.clocks == [60.0, 60.0]
    mover, move = _overdue(game)
    game.apply_move(move)
    assert game.clocks[mover] <= 0


def test_move_after_flag_does_not_change_the_board() -> None:
    game = _game(increment=0)
    mover, move = _overdue(game)
    game.apply_move(move)
    assert game.board.move_stack == []
    assert game.current == mover
    assert game.clocks[mover] <= 0


def _at(seconds: float) -> datetime:
    return _START + timedelta(seconds=seconds)


def _log(*steps: tuple) -> list[Move]:
    """Rows the live host stores for ``("move", seat, san, t)`` / ``("outage", down, up)``.

    A played move is the player's row plus Chess's ``record_event`` echo. The
    log ends with a cancel so the replay can stop mid-game.
    """
    rows: list[Move] = []

    def add(**fields) -> None:
        rows.append(Move(turn_index=len(rows), **fields))

    for step in steps:
        if step[0] == "move":
            _, seat, san, t = step
            add(actor_seat=seat, source="move", args={"move": san}, created_at=_at(t))
            add(actor_seat=None, source="move", args={"move": san}, created_at=_at(t))
        else:
            _, down, up = step
            add(
                actor_seat=None,
                source=PAUSE_SOURCE,
                args=pause_args(_at(down), _at(up)),
                kind=LogEntryKind.SYSTEM,
                created_at=_at(up),
            )
    add(
        actor_seat=None,
        source="game_end",
        args={"reason": "cancelled", "cancelled": True},
        kind=LogEntryKind.SYSTEM,
    )
    return rows


async def _replayed(*steps: tuple) -> Chess:
    game = _game(increment=0)
    await run_replay(game, _log(*steps), emoji=_EMOJI, started_at=_START)
    return game


async def test_log_without_outage_rows_replays_as_before() -> None:
    game = await _replayed(("move", 0, "e4", 5), ("move", 1, "e5", 17))
    assert game.clocks == pytest.approx([55.0, 48.0])


async def test_outage_inside_a_turn_is_not_charged() -> None:
    game = await _replayed(
        ("move", 0, "e4", 5),
        ("outage", 7, 13),
        ("move", 1, "e5", 17),
    )
    assert game.clocks == pytest.approx([55.0, 54.0])


async def test_several_outages_in_one_turn_are_all_credited() -> None:
    game = await _replayed(
        ("move", 0, "e4", 5),
        ("outage", 6, 9),
        ("outage", 10, 20),
        ("move", 1, "e5", 25),
    )
    assert game.clocks == pytest.approx([55.0, 53.0])


async def test_outage_across_a_move_credits_only_the_next_turn() -> None:
    # A bot can move while the gateway is down. Its row is stored before the
    # outage row, so it is charged up to its move; the next turn gets the rest.
    game = await _replayed(
        ("move", 0, "e4", 5),
        ("move", 1, "e5", 10),
        ("outage", 8, 30),
        ("move", 0, "Nf3", 32),
    )
    assert game.clocks == pytest.approx([53.0, 55.0])


async def test_outage_longer_than_the_clock_does_not_flag() -> None:
    # 15s left; a 40s outage, then a move 5s after reconnecting. The gap is
    # past the clock but inside the late-flag grace, so uncredited it flags.
    game = await _replayed(
        ("move", 0, "e4", 5),
        ("move", 1, "e5", 50),
        ("outage", 51, 91),
        ("move", 0, "Nf3", 96),
    )
    assert [m.uci() for m in game.board.move_stack] == ["e2e4", "e7e5", "g1f3"]
    assert game.clocks == pytest.approx([49.0, 15.0])


async def test_outage_row_before_an_invalid_move_is_credited_once() -> None:
    rows = _log(("move", 0, "e4", 5))[:-1]
    rows += [
        Move(
            actor_seat=None,
            source=PAUSE_SOURCE,
            args=pause_args(_at(6), _at(16)),
            kind=LogEntryKind.SYSTEM,
            turn_index=len(rows),
        ),
        Move(1, "move", {"move": "e6e5"}, turn_index=len(rows) + 1, created_at=_at(18)),
        Move(1, "move", {"move": "e5"}, turn_index=len(rows) + 2, created_at=_at(20)),
        Move(None, "move", {"move": "e5"}, turn_index=len(rows) + 3),
        Move(
            None,
            "game_end",
            {"reason": "cancelled", "cancelled": True},
            kind=LogEntryKind.SYSTEM,
            turn_index=len(rows) + 4,
        ),
    ]
    game = _game(increment=0)
    await run_replay(game, rows, emoji=_EMOJI, started_at=_START)
    assert game.clocks == pytest.approx([55.0, 55.0])


async def test_mock_context_passes_outage_rows_through() -> None:
    game = _game(increment=0)
    ctx = MockContext(
        game,
        emoji=_EMOJI,
        script=[
            (0, "move", {"move": "e4"}),
            (None, PAUSE_SOURCE, pause_args(_at(0), _at(1))),
            (1, "move", {"move": "e5"}),
        ],
    )
    try:
        await game.play(ctx)
    except Exception as exc:  # noqa: BLE001 - script runs out on White's turn
        assert "seat 0" in str(exc), exc
    sources = [m.source for m in ctx.recorded]
    # Drained before Chess's record_event echo, as LogCursor.take_event does.
    assert sources == ["move", PAUSE_SOURCE, "move", "move", "move"]
    assert ctx.recorded[1].is_system
    assert [m.uci() for m in game.board.move_stack] == ["e2e4", "e7e5"]
