"""Chess clock accounting, executed without Discord.

These tests encode the real time-control rule: a move that arrives after the
clock has already hit zero does not count, and increment is not added to a
flagged clock.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta

from strife.engine.players import Move, Player
from strife.games.chess.game import Chess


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
