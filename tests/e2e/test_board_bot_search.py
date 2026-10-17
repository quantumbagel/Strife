"""Bot search must not publish trial marks on the live board.

A forfeit renders the live board from another thread while the worker is
still searching. The Discord harness cannot hold that window open, so these
tests watch the board from a side thread during choose_move / bot_move.
"""

from __future__ import annotations

import random
import threading

import pytest

from strife.engine.players import Player
from strife.engine.requests import BotRequest
from strife.games.connectfour.bot import choose_move as choose_c4
from strife.games.connectfour.game import ConnectFour
from strife.games.tictactoe.bot import choose_move as choose_ttt
from strife.games.tictactoe.game import TicTacToe

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]


def _players() -> list[Player]:
    return [
        Player(seat=0, user_id=101, display_name="Alice"),
        Player(seat=1, user_id=202, display_name="Bob"),
    ]


def _ttt() -> TicTacToe:
    return TicTacToe(_players(), {"first_move": "creator", "creator_id": 101}, random.Random(0))


def _c4() -> ConnectFour:
    return ConnectFour(_players(), {}, random.Random(0))


def _watch(board_of, run) -> None:
    expected = tuple(board_of())
    phantom: list[tuple] = []
    stop = False

    def watch() -> None:
        while not stop:
            snap = tuple(board_of())
            if snap != expected:
                phantom.append(snap)
                return

    watcher = threading.Thread(target=watch)
    watcher.start()
    try:
        run()
    finally:
        stop = True
        watcher.join()
    assert tuple(board_of()) == expected
    assert not phantom


def test_tictactoe_search_does_not_publish_trial_marks() -> None:
    game = _ttt()
    # Top row XX. is a win for seat 0; the left column is a threat for seat 1.
    game.board = [0, 0, None, None, 1, None, None, 1, None]
    assert choose_ttt(game, "medium", 0) == (2, 0)
    # (2, 0), (0, 1), and (0, 2) are all forced wins; the tie stays the seeded pick.
    game.bot_rng.seed(0)
    assert choose_ttt(game, "hard", 0) == (0, 1)
    assert game.board == [0, 0, None, None, 1, None, None, 1, None]

    game.board = [None] * 9

    def search() -> None:
        for _ in range(2):
            col, row = choose_ttt(game, "hard", 0)
            assert game.board[game._idx(col, row)] is None

    _watch(lambda: game.board, search)


def test_connect_four_search_does_not_publish_trial_discs() -> None:
    game = _c4()
    # Seat 0 can finish column 1; seat 1 threatens column 0. Win comes first.
    for row in (5, 4, 3):
        game.board[row * 7 + 1] = 0
        game.board[row * 7 + 0] = 1
    assert choose_c4(game, "medium", 0) == 1
    assert choose_c4(game, "hard", 0) == 1
    # A lone vertical threat is blocked.
    game.board = [None] * 42
    for row in (5, 4, 3):
        game.board[row * 7 + 2] = 1
    assert choose_c4(game, "medium", 0) == 2
    assert choose_c4(game, "hard", 0) == 2

    game.board = [None] * 42

    def medium() -> None:
        for _ in range(400):
            choose_c4(game, "medium", 0)

    _watch(lambda: game.board, medium)

    rng = random.Random(2)
    placed = 0
    while placed < 12 and game.get_valid_moves():
        col = rng.choice(game.get_valid_moves())
        row = game.get_next_open_row(col)
        assert row is not None
        game.board[row * 7 + col] = placed % 2
        placed += 1
    seat = 0

    def hard() -> None:
        for _ in range(6):
            col = choose_c4(game, "hard", seat)
            assert col in game.get_valid_moves()

    _watch(lambda: game.board, hard)


@pytest.mark.asyncio
async def test_bot_move_leaves_the_board_as_it_found_it() -> None:
    ttt = _ttt()
    before = list(ttt.board)
    move = await ttt.bot_move(BotRequest(seat=0, difficulty="hard", sources=None))
    assert list(ttt.board) == before
    assert move.source.startswith("tile_")

    c4 = _c4()
    before_c4 = list(c4.board)
    drop = await c4.bot_move(BotRequest(seat=0, difficulty="hard", sources=None))
    assert list(c4.board) == before_c4
    assert drop.source.startswith("col_")
