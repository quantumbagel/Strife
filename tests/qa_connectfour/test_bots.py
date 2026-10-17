"""Bot legality, immediate tactics, and in-place search isolation."""

from __future__ import annotations

import random
import threading

import pytest

from strife.engine.players import Player
from strife.engine.requests import BotRequest
from strife.games.connectfour.bot import choose_move
from strife.games.connectfour.game import ConnectFour
from tests.qa_connectfour.test_rules import (
    _build_threat,
    _cell,
    _drop,
    _format,
    _game,
    _gravity_ok,
    _has_win,
    _immediate,
)

pytestmark = pytest.mark.timeout(60)


def _windows() -> list[list[tuple[int, int]]]:
    windows: list[list[tuple[int, int]]] = []
    for row in range(6):
        for col in range(4):
            windows.append([(row, col + step) for step in range(4)])
    for col in range(7):
        for row in range(3):
            windows.append([(row + step, col) for step in range(4)])
    for row in range(3):
        for col in range(4):
            windows.append([(row + step, col + step) for step in range(4)])
    for row in range(3, 6):
        for col in range(4):
            windows.append([(row - step, col + step) for step in range(4)])
    return windows


def _snapshot(game: ConnectFour) -> tuple:
    return (tuple(game.board), game.current)


def _savers(board: list[int | None], seat: int) -> list[int] | None:
    """Columns that win now, or that stop an immediate loss. None if any move loses."""
    wins = _immediate(board, seat)
    if wins:
        return wins
    opponent = 1 - seat
    if not _immediate(board, opponent):
        return None
    saved: list[int] = []
    for col in range(7):
        if board[col] is not None:
            continue
        row = next(r for r in range(5, -1, -1) if board[_cell(r, col)] is None)
        board[_cell(row, col)] = seat
        still = _has_win(board, opponent) or bool(_immediate(board, opponent))
        board[_cell(row, col)] = None
        if not still:
            saved.append(col)
    return saved or None


def test_medium_and_hard_take_constructed_wins_and_real_blocks() -> None:
    wins = 0
    blocks = 0
    for window in _windows():
        for missing in range(4):
            built = _build_threat(window, missing, threat=0, other=1)
            if built is None:
                continue
            board, drop_col = built
            game = _game(0, 0)
            game.board = list(board)
            game.current = 0
            for difficulty in ("medium", "hard"):
                before = _snapshot(game)
                chosen = choose_move(game, difficulty, 0)
                assert chosen == drop_col, (difficulty, chosen, drop_col, _format(game.board))
                assert _snapshot(game) == before
            wins += 1

            game.current = 1
            saving = _savers(game.board, 1)
            if saving is None:
                continue
            assert drop_col in saving
            for difficulty in ("medium", "hard"):
                before = _snapshot(game)
                chosen = choose_move(game, difficulty, 1)
                assert chosen in saving, (
                    difficulty,
                    chosen,
                    saving,
                    _format(game.board),
                )
                assert _snapshot(game) == before
            blocks += 1
    assert wins >= 30, wins
    assert blocks >= 20, blocks


def test_winning_move_beats_a_block() -> None:
    game = _game(0, 0)
    _drop(game, 0, 0)
    _drop(game, 1, 6)
    _drop(game, 0, 1)
    _drop(game, 1, 6)
    _drop(game, 0, 2)
    _drop(game, 1, 6)
    assert _immediate(game.board, 0) == [3]
    assert _immediate(game.board, 1) == [6]
    for difficulty in ("medium", "hard"):
        before = _snapshot(game)
        assert choose_move(game, difficulty, 0) == 3
        assert _snapshot(game) == before


def test_only_open_column_is_played_on_a_quiet_fill() -> None:
    # Columns 1-6 are full and neither color has four in a row.
    columns = (
        [1, 1, 0, 1, 1, 0],
        [0, 1, 1, 0, 1, 0],
        [1, 1, 0, 0, 1, 0],
        [0, 0, 1, 1, 0, 1],
        [1, 0, 0, 1, 0, 0],
        [0, 1, 1, 1, 0, 0],
    )
    game = _game(0, 0)
    for offset, column in enumerate(columns, start=1):
        for height, seat in enumerate(column):
            game.board[_cell(5 - height, offset)] = seat
    assert game.get_valid_moves() == [0]
    assert not _has_win(game.board, 0)
    assert not _has_win(game.board, 1)
    assert _gravity_ok(game.board)
    for difficulty in ("easy", "medium", "hard"):
        for seat in (0, 1):
            before = _snapshot(game)
            assert choose_move(game, difficulty, seat) == 0
            assert _snapshot(game) == before


def test_easy_stays_legal_and_hard_is_deterministic() -> None:
    rng = random.Random(4)
    for seed in range(30):
        game = _game(seed)
        for _ in range(rng.randint(0, 10)):
            if not game.get_valid_moves() or _has_win(game.board, 0) or _has_win(game.board, 1):
                break
            _drop(game, game.current, rng.choice(game.get_valid_moves()))
        if not game.get_valid_moves() or _has_win(game.board, 0) or _has_win(game.board, 1):
            continue
        seat = game.current
        before = _snapshot(game)
        for _ in range(8):
            assert choose_move(game, "easy", seat) in game.get_valid_moves()
            assert _snapshot(game) == before
        assert choose_move(game, "hard", seat) == choose_move(game, "hard", seat)
        assert choose_move(game, "medium", seat) in game.get_valid_moves()
    opening = _game(0, 1)
    assert choose_move(opening, "medium", 1) == 3
    assert choose_move(opening, "hard", 1) in opening.get_valid_moves()


def test_hard_accepts_any_forced_reply_to_a_double_threat() -> None:
    rng = random.Random(0)
    checked = 0
    for seed in range(40):
        game = _game(seed)
        for _ in range(24):
            if not game.get_valid_moves() or _has_win(game.board, 0) or _has_win(game.board, 1):
                break
            seat = game.current
            if _immediate(game.board, seat) or _immediate(game.board, 1 - seat):
                wins = _immediate(game.board, seat)
                blocks = _savers(game.board, seat)
                _drop(game, seat, wins[0] if wins else (blocks or game.get_valid_moves())[0])
                continue
            forcing = []
            opponent = 1 - seat
            for col in game.get_valid_moves():
                row = game.get_next_open_row(col)
                assert row is not None
                game.board[_cell(row, col)] = seat
                created = _immediate(game.board, seat)
                answered = _immediate(game.board, opponent)
                game.board[_cell(row, col)] = None
                if len(created) >= 2 and not answered:
                    forcing.append(col)
            if not forcing:
                _drop(game, seat, rng.choice(game.get_valid_moves()))
                continue
            chosen = choose_move(game, "hard", seat)
            row = game.get_next_open_row(chosen)
            assert row is not None
            game.board[_cell(row, chosen)] = seat
            won_now = _has_win(game.board, seat)
            replies = _immediate(game.board, opponent)
            threats = _immediate(game.board, seat)
            game.board[_cell(row, chosen)] = None
            # A double threat is a forced win. An immediate win or another
            # move that leaves the opponent with no safe reply is too.
            assert won_now or (not replies and threats), (
                chosen,
                forcing,
                won_now,
                replies,
                threats,
                _format(game.board),
            )
            checked += 1
            _drop(game, seat, chosen)
            break
    assert checked >= 5, checked


def test_bot_search_does_not_publish_phantom_discs() -> None:
    """choose_move must not expose half-finished placements on the live board."""
    rng = random.Random(2)
    game = _game(0, 0)
    for _ in range(12):
        if not game.get_valid_moves() or _has_win(game.board, 0) or _has_win(game.board, 1):
            break
        _drop(game, game.current, rng.choice(game.get_valid_moves()))
    expected = tuple(game.board)
    expected_count = sum(value is not None for value in expected)
    phantom: list[tuple[str, int, str]] = []
    stop = False

    def watch() -> None:
        while not stop:
            snap = tuple(game.board)
            if snap == expected:
                continue
            count = sum(value is not None for value in snap)
            phantom.append(("hard", count, _format(list(snap))))
            return

    seat = game.current
    watcher = threading.Thread(target=watch)
    watcher.start()
    for _ in range(6):
        choose_move(game, "hard", seat)
        if phantom:
            break
    stop = True
    watcher.join()
    assert tuple(game.board) == expected
    assert not phantom, phantom[0]


def test_medium_heuristic_does_not_publish_a_phantom_disc() -> None:
    game = _game(0, 0)
    expected = tuple(game.board)
    phantom: list[int] = []
    stop = False

    def watch() -> None:
        while not stop:
            count = sum(value is not None for value in game.board)
            if count != 0:
                phantom.append(count)
                return

    watcher = threading.Thread(target=watch)
    watcher.start()
    for _ in range(400):
        choose_move(game, "medium", 0)
        if phantom:
            break
    stop = True
    watcher.join()
    assert tuple(game.board) == expected
    assert not phantom, phantom


@pytest.mark.asyncio
async def test_bot_move_wrapper_and_full_games() -> None:
    for difficulty in ("easy", "medium", "hard"):
        games = 2 if difficulty == "hard" else 4
        for seed in range(games):
            players = [
                Player(
                    seat=0,
                    user_id=None,
                    display_name="Bot A",
                    is_bot=True,
                    bot_difficulty=difficulty,
                ),
                Player(
                    seat=1,
                    user_id=None,
                    display_name="Bot B",
                    is_bot=True,
                    bot_difficulty=difficulty,
                ),
            ]
            game = ConnectFour(players, {}, random.Random(seed))
            seen = 0
            while seen < 42 and game.get_valid_moves():
                if _has_win(game.board, 0) or _has_win(game.board, 1):
                    break
                seat = game.current
                request = BotRequest(
                    seat=seat,
                    difficulty=difficulty,
                    sources=frozenset(f"col_{col}" for col in game.get_valid_moves()),
                )
                move = await game.bot_move(request)
                assert move.actor_seat == seat
                assert move.source in request.sources
                column = int(move.source.split("_")[1])
                _drop(game, seat, column)
                seen += 1
                if _has_win(game.board, seat):
                    break
            assert _gravity_ok(game.board)
            assert not (_has_win(game.board, 0) and _has_win(game.board, 1))
