"""Execute Connect Four rules, rendering, replay, and timeout handling."""

from __future__ import annotations

import random
from pathlib import Path

import pytest

from strife.config.emoji import load_emoji_config
from strife.engine.log import SYSTEM_SOURCES, LogEntryKind
from strife.engine.players import Move, Player
from strife.engine.replay import run_replay
from strife.engine.testing import MockContext
from strife.games.connectfour.game import ConnectFour
from strife.presentation.compiler import Compiler
from strife.presentation.components import ActionRow, Button, LayoutView, TextDisplay
from strife.presentation.emoji import EmojiResolver
from strife.routing.cache import InMemoryPayloadCache
from strife.routing.custom_id import CustomIdEncoder

ROOT = Path(__file__).resolve().parents[2]
EMOJI = EmojiResolver(load_emoji_config(ROOT / "config" / "emoji.yaml")).bind_game(
    "connect_four"
)
RED = EMOJI.get("red")
YELLOW = EMOJI.get("yellow")
EMPTY = EMOJI.get("empty")
DIRS = ((0, 1), (1, 0), (1, 1), (1, -1))


def _players() -> list[Player]:
    return [
        Player(seat=0, user_id=101, display_name="Red"),
        Player(seat=1, user_id=102, display_name="Yellow"),
    ]


def _game(seed: int = 0, opening: int | None = None) -> ConnectFour:
    game = ConnectFour(_players(), {}, random.Random(seed))
    if opening is not None:
        game._opening_seat = opening
        game.current = opening
        game.board = [None] * 42
    return game


def _cell(row: int, col: int) -> int:
    return row * 7 + col


def _has_win(board: list[int | None], seat: int) -> bool:
    owned = {
        (index // 7, index % 7)
        for index, value in enumerate(board)
        if value == seat
    }
    for row, col in owned:
        for d_row, d_col in DIRS:
            if all(
                (row + d_row * step, col + d_col * step) in owned for step in range(4)
            ):
                return True
    return False


def _wins_of(board: list[int | None], seat: int) -> list[list[int]]:
    found: list[list[int]] = []
    for row, col in (
        (index // 7, index % 7) for index, value in enumerate(board) if value == seat
    ):
        for d_row, d_col in DIRS:
            cells = [(row + d_row * step, col + d_col * step) for step in range(4)]
            if any(r < 0 or r > 5 or c < 0 or c > 6 for r, c in cells):
                continue
            indexes = [_cell(r, c) for r, c in cells]
            if all(board[index] == seat for index in indexes):
                found.append(indexes)
    return found


def _gravity_ok(board: list[int | None]) -> bool:
    for col in range(7):
        seen_empty = False
        for row in range(5, -1, -1):
            if board[_cell(row, col)] is None:
                seen_empty = True
            elif seen_empty:
                return False
    return True


def _drop(game: ConnectFour, seat: int, col: int) -> int:
    row = game.get_next_open_row(col)
    assert row is not None, (seat, col, _format(game.board))
    before = list(game.board)
    game.apply_move(Move(actor_seat=seat, source=f"col_{col}", args={}))
    assert game.board[_cell(row, col)] == seat
    assert sum(v is not None for v in game.board) == sum(v is not None for v in before) + 1
    assert game.current == 1 - seat
    assert _gravity_ok(game.board)
    return _cell(row, col)


def _format(board: list[int | None]) -> str:
    glyphs = {None: ".", 0: "X", 1: "O"}
    return "\n".join(
        "".join(glyphs[board[_cell(row, col)]] for col in range(7)) for row in range(6)
    )


def _texts(view: LayoutView) -> list[str]:
    found: list[str] = []

    def walk(node: object) -> None:
        if isinstance(node, TextDisplay):
            found.append(node.markdown_content)
        for child in getattr(node, "children", []) or []:
            walk(child)

    walk(view)
    return found


def _board_body(view: LayoutView) -> str:
    bodies = [text for text in _texts(view) if EMPTY in text or RED in text or YELLOW in text]
    assert bodies, _texts(view)
    return bodies[-1]


def _buttons(view: LayoutView) -> list[list[Button]]:
    rows: list[list[Button]] = []

    def walk(node: object) -> None:
        if isinstance(node, ActionRow):
            rows.append([item for item in node.items if isinstance(item, Button)])
        for child in getattr(node, "children", []) or []:
            walk(child)

    walk(view)
    return rows


def _opening(seed: int) -> int:
    return random.Random(seed).randint(0, 1)


class _Feed:
    def __init__(self, moves: list[tuple[int, str]]) -> None:
        self.moves = list(moves)
        self.actors: list[int] = []
        self.emoji = EMOJI
        self.is_replay = False
        self.turn_timeout_seconds = None

    def turn_deadline(self, seconds: float | None = None):
        from strife.engine.context import noop_turn_deadline

        return noop_turn_deadline(seconds)

    def is_bot(self, seat: int) -> bool:
        return False

    async def update(self, view: LayoutView) -> None:
        return None

    async def request_input(self, view, *, actor: int, sources, **kwargs):
        self.actors.append(actor)
        if not self.moves:
            raise RuntimeError("game asked for another move")
        seat, source = self.moves.pop(0)
        if seat != actor:
            raise AssertionError(f"game asked seat {actor}, script has {seat}")
        if source not in SYSTEM_SOURCES and sources is not None and source not in sources:
            raise AssertionError(f"{source} not in {sources}")
        kind = LogEntryKind.SYSTEM if source in SYSTEM_SOURCES else LogEntryKind.GAME
        return Move(actor_seat=seat, source=source, args={}, kind=kind)


async def _play_script(seed: int, columns: list[int], opening: int | None = None):
    game = _game(seed, opening)
    first = game.current
    script = [
        (first if index % 2 == 0 else 1 - first, f"col_{col}", {})
        for index, col in enumerate(columns)
    ]
    ctx = MockContext(game, emoji=EMOJI, script=script)
    outcome = await game.play(ctx)
    return game, ctx, outcome, first


def test_independent_win_checker_matches_game_on_random_boards() -> None:
    rng = random.Random(0)
    for _ in range(20000):
        board = [rng.choice((None, 0, 1)) for _ in range(42)]
        game = _game(1)
        game.board = board
        for seat in (0, 1):
            detected = game._winning_line(seat) is not None
            assert detected == _has_win(board, seat), (seat, _format(board))
            line = game._winning_line(seat)
            if line is not None:
                assert len(line) == 4
                assert all(board[index] == seat for index in line)
                assert set(line) in {frozenset(item) for item in _wins_of(board, seat)}


@pytest.mark.asyncio
async def test_every_window_completes_through_play() -> None:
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
    assert len(windows) == 69

    played = 0
    for window in windows:
        for missing in range(4):
            built = _build_threat(window, missing, threat=0, other=1)
            if built is None:
                continue
            board, drop_col = built
            game = _game(0, 0)
            game.board = list(board)
            game.current = 0
            assert not _has_win(game.board, 0)
            assert not _has_win(game.board, 1)
            row = game.get_next_open_row(drop_col)
            assert row is not None
            placed = _cell(row, drop_col)
            ctx = MockContext(game, emoji=EMOJI, script=[(0, f"col_{drop_col}", {})])
            outcome = await game.play(ctx)
            assert outcome.results[0].value == "win", _format(game.board)
            assert outcome.results[1].value == "loss"
            line = outcome.summary["line"]
            assert placed in line
            assert all(game.board[index] == 0 for index in line)
            assert _has_win(game.board, 0)
            assert not _has_win(game.board, 1)
            played += 1
    assert played >= 40, played


def _build_threat(
    window: list[tuple[int, int]], missing: int, *, threat: int, other: int
) -> tuple[list[int | None], int] | None:
    drop = window[missing]
    needed: dict[tuple[int, int], int | None] = {}
    for index, cell in enumerate(window):
        needed[cell] = None if index == missing else threat
    drop_row, drop_col = drop
    for row in range(drop_row + 1, 6):
        below = (row, drop_col)
        if needed.get(below) is None and below in needed:
            return None
        needed.setdefault(below, -1)
    for (row, col), owner in list(needed.items()):
        if owner is None:
            continue
        for lower in range(row + 1, 6):
            key = (lower, col)
            if needed.get(key) is None and key in needed:
                return None
            needed.setdefault(key, -1)
    for row in range(drop_row):
        if (row, drop_col) in needed and needed[(row, drop_col)] is not None:
            return None

    board: list[int | None] = [None] * 42
    for col in range(7):
        for row in range(5, -1, -1):
            owner = needed.get((row, col), "skip")
            if owner == "skip":
                continue
            if owner is None:
                break
            placed = False
            for candidate in (other, threat):
                board[_cell(row, col)] = candidate if owner == -1 else owner
                if owner != -1:
                    placed = True
                    break
                if not _has_win(board, 0) and not _has_win(board, 1):
                    placed = True
                    break
                board[_cell(row, col)] = None
            if not placed:
                return None
    if not _gravity_ok(board):
        return None
    if _has_win(board, threat) or _has_win(board, other):
        return None
    if _immediate(board, other):
        return None
    threats = _immediate(board, threat)
    if threats != [drop_col]:
        return None
    return board, drop_col


def _immediate(board: list[int | None], seat: int) -> list[int]:
    wins = []
    for col in range(7):
        if board[col] is not None:
            continue
        row = next(r for r in range(5, -1, -1) if board[_cell(r, col)] is None)
        board[_cell(row, col)] = seat
        if _has_win(board, seat):
            wins.append(col)
        board[_cell(row, col)] = None
    return wins


@pytest.mark.asyncio
async def test_scripted_directions_edges_draw_and_last_move_win() -> None:
    sequences = {
        "vertical_left": [0, 1, 0, 1, 0, 1, 0],
        "vertical_right": [6, 0, 6, 0, 6, 0, 6],
        "horizontal_bottom": [0, 6, 1, 6, 2, 6, 3],
        "horizontal_offset": [3, 0, 4, 0, 5, 0, 6],
        "diag_up": [0, 1, 1, 2, 6, 2, 2, 3, 6, 3, 6, 3, 3],
        "diag_down": [3, 2, 2, 1, 6, 1, 1, 0, 6, 0, 6, 0, 0],
    }
    await _assert_sequences(sequences)
    await _assert_draw_and_full_board_win()


async def _assert_sequences(sequences: dict[str, list[int]]) -> None:
    for opening in (0, 1):
        for name, columns in sequences.items():
            game, _ctx, outcome, first = await _play_script(1, columns, opening)
            assert outcome.results[first].value == "win", (name, opening, _format(game.board))
            assert outcome.results[1 - first].value == "loss"
            assert _has_win(game.board, first)
            assert not _has_win(game.board, 1 - first)
            assert sum(value is not None for value in game.board) == len(columns)
            # The position one ply earlier was not a win.
            heights = [0] * 7
            board = [None] * 42
            for index, col in enumerate(columns[:-1]):
                seat = first if index % 2 == 0 else 1 - first
                row = 5 - heights[col]
                board[_cell(row, col)] = seat
                heights[col] += 1
                assert not _has_win(board, seat), (name, index)
            last = columns[-1]
            row = 5 - heights[last]
            placed = _cell(row, last)
            assert placed in outcome.summary["line"]


async def _assert_draw_and_full_board_win() -> None:
    draw = (
        5, 4, 5, 0, 6, 2, 4, 5, 5, 0, 4, 1, 1, 0, 4, 5, 6, 5, 3, 1, 1, 2, 2, 6,
        2, 6, 6, 3, 6, 2, 0, 3, 0, 3, 3, 4, 3, 1, 4, 2, 1, 0,
    )
    assert len(draw) == 42
    game, _ctx, outcome, _first = await _play_script(2, list(draw), 0)
    assert outcome.results[0].value == "draw"
    assert outcome.results[1].value == "draw"
    assert all(value is not None for value in game.board)
    assert not _has_win(game.board, 0)
    assert not _has_win(game.board, 1)
    assert "draw" in outcome.description.lower()

    column, board = _full_board_win_leaving_top()
    game = _game(0, 1)
    game.board = list(board)
    game.current = 1
    assert sum(value is not None for value in game.board) == 41
    assert not _has_win(game.board, 0)
    assert not _has_win(game.board, 1)
    ctx = MockContext(game, emoji=EMOJI, script=[(1, f"col_{column}", {})])
    outcome = await game.play(ctx)
    assert outcome.results[1].value == "win", _format(game.board)
    assert outcome.results[0].value == "loss"
    assert all(value is not None for value in game.board)
    assert _has_win(game.board, 1)
    assert not _has_win(game.board, 0)
    assert game.board[_cell(0, column)] == 1
    assert _cell(0, column) in outcome.summary["line"]


def _full_board_win_leaving_top() -> tuple[int, list[int | None]]:
    """41 gravity-legal discs, no connect-four, and the last drop wins."""
    rng = random.Random(1)
    for _ in range(20000):
        column = rng.randrange(7)
        board: list[int | None] = [None] * 42
        for row in (1, 2, 3):
            board[_cell(row, column)] = 1
        rest = [
            (row, col)
            for row in range(6)
            for col in range(7)
            if board[_cell(row, col)] is None and not (row == 0 and col == column)
        ]
        seats = [1] * 17 + [0] * 21
        rng.shuffle(seats)
        for (row, col), seat in zip(rest, seats, strict=True):
            board[_cell(row, col)] = seat
        if not _gravity_ok(board):
            continue
        if _has_win(board, 0) or _has_win(board, 1):
            continue
        board[_cell(0, column)] = 1
        if _has_win(board, 1) and not _has_win(board, 0):
            board[_cell(0, column)] = None
            return column, board
    raise AssertionError("failed to build a last-cell win")


def test_three_in_a_row_and_broken_lines_do_not_win() -> None:
    game = _game(0, 0)
    for col in (0, 1, 2):
        _drop(game, 0 if col != 1 else 0, col)
    # Reset and place X X X . . . . on the bottom, opponent elsewhere.
    game = _game(0, 0)
    _drop(game, 0, 0)
    _drop(game, 1, 6)
    _drop(game, 0, 1)
    _drop(game, 1, 6)
    _drop(game, 0, 2)
    assert not _has_win(game.board, 0)
    assert game._winning_line(0) is None
    # Gap: X X . X is not a win.
    game = _game(0, 0)
    _drop(game, 0, 0)
    _drop(game, 1, 6)
    _drop(game, 0, 1)
    _drop(game, 1, 6)
    _drop(game, 0, 3)
    assert game._winning_line(0) is None
    # Opponent disc splits a column of four.
    game = _game(0, 0)
    _drop(game, 0, 0)
    _drop(game, 1, 0)
    _drop(game, 0, 0)
    _drop(game, 1, 1)
    _drop(game, 0, 0)
    assert game._winning_line(0) is None


def test_full_column_rejects_a_seventh_disc_and_disables_the_button() -> None:
    game = _game(0, 0)
    for index in range(6):
        _drop(game, index % 2, 0)
    assert 0 not in game.get_valid_moves()
    assert game.get_next_open_row(0) is None
    before = list(game.board)
    current = game.current
    game.apply_move(Move(actor_seat=current, source="col_0", args={}))
    assert game.board == before
    assert game.current == current
    view = game.render(_Feed([]))  # type: ignore[arg-type]
    rows = _buttons(view)
    flat = [button for row in rows for button in row]
    disabled = {button.source: button.disabled for button in flat}
    assert disabled["col_0"] is True
    assert disabled["col_1"] is False
    assert all(len(row) <= 5 for row in rows)
    assert [button.label for button in flat] == ["1", "2", "3", "4", "5", "6", "7"]


def test_out_of_range_column_corrupts_or_crashes() -> None:
    game = _game(0, 0)
    with pytest.raises(IndexError):
        game.apply_move(Move(actor_seat=0, source="col_7", args={}))
    game = _game(0, 0)
    game.apply_move(Move(actor_seat=0, source="col_-1", args={}))
    # Negative indexes land in another column instead of being rejected.
    assert any(value is not None for value in game.board)
    assert game.board[_cell(5, 0)] is None


@pytest.mark.asyncio
async def test_timeout_passes_the_turn_and_does_not_award_a_win() -> None:
    game = _game(0, 0)
    # Seat 0 has three on the bottom and times out instead of taking the win.
    _drop(game, 0, 0)
    _drop(game, 1, 6)
    _drop(game, 0, 1)
    _drop(game, 1, 6)
    _drop(game, 0, 2)
    assert game.current == 1
    # Give the turn back to seat 0, who can win in column 3.
    game.current = 0
    feed = _Feed([(0, "timeout"), (1, "col_3"), (0, "col_4")])
    with pytest.raises(RuntimeError, match="another move"):
        await game.play(feed)  # type: ignore[arg-type]
    assert game.board[_cell(5, 3)] == 1
    assert not _has_win(game.board, 0)
    assert feed.actors[:3] == [0, 1, 0]
    assert sum(value is not None for value in game.board) == 7


@pytest.mark.asyncio
async def test_double_timeout_returns_the_turn_without_discs() -> None:
    game = _game(5, 0)
    feed = _Feed([(0, "timeout"), (1, "timeout")])
    with pytest.raises(RuntimeError, match="another move"):
        await game.play(feed)  # type: ignore[arg-type]
    assert game.board == [None] * 42
    assert game.current == 0
    assert feed.actors == [0, 1, 0]


@pytest.mark.asyncio
async def test_replay_frames_show_every_disc_and_hide_controls() -> None:
    columns = [0, 1, 0, 1, 0, 1, 0]
    _game_played, ctx, outcome, first = await _play_script(8, columns, 0)
    replay = _game(8, 0)
    frames = await run_replay(replay, ctx.recorded, emoji=EMOJI, started_at=None)
    assert frames
    assert frames[0].turn_label == "Move 1"
    assert RED not in _board_body(frames[0].view)
    assert YELLOW not in _board_body(frames[0].view)
    final = frames[-1]
    assert final.turn_label == "Final"
    body = _board_body(final.view)
    rows = [line.split() for line in body.splitlines()]
    assert len(rows) == 6 and all(len(row) == 7 for row in rows)
    assert [row[0] for row in rows] == [EMPTY] * 2 + [
        EMOJI.get("success", base=True)
    ] * 4
    assert [row[1] for row in rows] == [EMPTY] * 3 + [YELLOW] * 3
    assert RED in _texts(final.view)[0]
    assert body.count(EMPTY) == 35
    assert "won" in "\n".join(_texts(final.view)).lower()
    assert _buttons(final.view) == []
    for frame in frames:
        for row in _buttons(frame.view):
            assert row == [] or all(button.disabled for button in row)
    assert str(first) in outcome.description or "Red" in outcome.description or "Yellow" in outcome.description


def test_winning_line_is_visually_distinct() -> None:
    game = _game(0, 0)
    for col in (0, 1, 2, 3):
        if game.current != 0:
            _drop(game, 1, 6)
        _drop(game, 0, col)
    line = game._winning_line(0)
    assert line is not None
    ctx = _Feed([])
    plain = game._board_view(ctx, lead="plain", highlight=None, controls=False)  # type: ignore[arg-type]
    marked = game._board_view(ctx, lead="plain", highlight=line, controls=False)  # type: ignore[arg-type]
    assert _board_body(plain) != _board_body(marked), (
        "final_view passes the winning line as highlight, but those cells "
        "render with the same emoji as every other disc"
    )


def test_render_obeys_discord_limits_and_gravity_is_visual() -> None:
    game = _game(0, 0)
    _drop(game, 0, 0)
    view = game.render(_Feed([]))  # type: ignore[arg-type]
    body = _board_body(view)
    lines = [line for line in body.split("\n") if line]
    assert len(lines) == 6
    assert lines[0].count(EMPTY) == 7
    assert lines[5].count(RED) == 1
    assert lines[5].startswith(RED)
    assert "❓" not in body
    rows = _buttons(view)
    assert [len(row) for row in rows] == [4, 3]
    labels = [button.label for row in rows for button in row]
    assert labels == ["1", "2", "3", "4", "5", "6", "7"]
    assert all(label and len(label) <= 80 for label in labels)
    assert all(len(button.source or "") <= 100 for row in rows for button in row)
    encoder = CustomIdEncoder(InMemoryPayloadCache(), signing_key=b"qa-connectfour")
    compiler = Compiler(EMOJI, encoder)
    compiler.compile(view, resource_id=123, prefix="g_move:")
    long = _game(0, 0)
    long.players[0].display_name = "N" * 80
    long_view = long.render(_Feed([]))  # type: ignore[arg-type]
    compiler.compile(long_view, resource_id=123, prefix="g_move:")
    blob = "\n".join(_texts(long_view))
    assert len(blob) < 4000


@pytest.mark.asyncio
async def test_random_legal_and_timeout_games_hold_invariants() -> None:
    rng = random.Random(11)
    for seed in range(60):
        game = _game(seed)
        feed_moves: list[tuple[int, str]] = []
        # Build a full playout, mixing skips, then replay it through play().
        sim = _game(seed)
        while True:
            if _has_win(sim.board, 0) or _has_win(sim.board, 1):
                break
            if not sim.get_valid_moves():
                break
            seat = sim.current
            if rng.random() < 0.15:
                feed_moves.append((seat, "timeout"))
                sim.current = 1 - sim.current
                continue
            col = rng.choice(sim.get_valid_moves())
            _drop(sim, seat, col)
            feed_moves.append((seat, f"col_{col}"))
            if _has_win(sim.board, seat) or not sim.get_valid_moves():
                break
        ctx = MockContext(
            game,
            emoji=EMOJI,
            script=[(seat, source, {}) for seat, source in feed_moves],
        )
        outcome = await game.play(ctx)
        discs = [move for move in ctx.recorded if str(move.source).startswith("col_")]
        assert len(discs) == sum(value is not None for value in game.board)
        assert _gravity_ok(game.board)
        if outcome.results[0].value == "draw":
            assert all(value is not None for value in game.board)
            assert not _has_win(game.board, 0)
            assert not _has_win(game.board, 1)
        else:
            winner = 0 if outcome.results[0].value == "win" else 1
            assert outcome.results[1 - winner].value == "loss"
            assert _has_win(game.board, winner)
            assert not _has_win(game.board, 1 - winner)
            assert all(game.board[index] == winner for index in outcome.summary["line"])


@pytest.mark.asyncio
async def test_second_player_horizontal_and_corner_diagonals() -> None:
    # Second player connects the bottom row while first dumps in column 6.
    columns = [6, 0, 6, 1, 6, 2, 5, 3]
    game, _ctx, outcome, first = await _play_script(1, columns, 0)
    second = 1 - first
    assert outcome.results[second].value == "win", _format(game.board)
    assert _has_win(game.board, second)
    # Rising diagonal into the bottom-right corner cell (row 5, column 6).
    corner = [6, 5, 5, 4, 0, 4, 4, 3, 0, 3, 0, 3, 3]
    game, _ctx, outcome, first = await _play_script(1, corner, 0)
    assert outcome.results[first].value == "win", _format(game.board)
    assert _cell(5, 6) in outcome.summary["line"]
    assert all(game.board[index] == first for index in outcome.summary["line"])
