"""Regressions for chess timeouts, notation and clocks, plus the engine log paths
chess relies on (record/replay args, bot move validation, replay of a forfeit,
interactive MockContext). Pure logic: no Discord, no database.
"""

from __future__ import annotations

import logging
import random
from datetime import UTC, datetime
from pathlib import Path

import chess
import pytest

from strife.config.emoji import load_emoji_config
from strife.engine import (
    BotRequest,
    BotSpec,
    Game,
    GameContext,
    GameOutcome,
    PlayerCount,
    game_metadata_from,
)
from strife.engine.inputs import InvalidBotMove, validate_bot_move
from strife.engine.log import LogEntryKind
from strife.engine.log_cursor import ReplayDivergence
from strife.engine.match_log import MatchLog
from strife.engine.players import Move, Player, Result
from strife.engine.replay import run_replay
from strife.engine.testing import (
    BOT_TIMEOUT_RUN_LIMIT,
    MatchStalled,
    MockContext,
    ScriptExhausted,
)
from strife.games.chess.game import Chess, parse_user_move
from strife.games.tictactoe.game import TicTacToe
from strife.presentation.components import ActionRow, Button, LayoutView

ROOT = Path(__file__).resolve().parents[2]
_RESOLVER_CONFIG = load_emoji_config(ROOT / "config" / "emoji.yaml")


def _emoji(game_key: str):
    from strife.presentation.emoji import EmojiResolver

    return EmojiResolver(_RESOLVER_CONFIG).bind_game(game_key)


EMOJI = _emoji("chess")

# Black to move with exactly one legal move (...d2); then Re8 is mate.
ONE_REPLY_THEN_MATE = "k7/P6p/1K5P/8/8/3p4/8/4R3 b - - 0 1"


def _players() -> list[Player]:
    return [
        Player(seat=0, user_id=101, display_name="Alice"),
        Player(seat=1, user_id=202, display_name="Bob"),
    ]


def _game(settings: dict | None = None, *, seed: int = 1) -> Chess:
    return Chess(
        _players(),
        settings or {"color": "white", "creator_id": 101},
        random.Random(seed),
    )


def _timeout(seat: int) -> tuple:
    return (seat, "timeout", {}, LogEntryKind.SYSTEM)


def _game_end(after: list[Move]) -> Move:
    return Move(
        actor_seat=None,
        source="game_end",
        args={"reason": "cancelled", "cancelled": True},
        kind=LogEntryKind.SYSTEM,
        turn_index=len(after),
    )


def _view_text(view) -> str:
    parts: list[str] = []

    def walk(node) -> None:
        content = getattr(node, "markdown_content", None)
        if content:
            parts.append(str(content))
        for child in list(getattr(node, "children", []) or []):
            walk(child)
        for item in list(getattr(node, "items", []) or []):
            walk(item)

    for child in view.children:
        walk(child)
    return "\n".join(parts)


async def _run(game: Chess, script: list) -> tuple[GameOutcome | None, MockContext]:
    ctx = MockContext(game, emoji=EMOJI, script=script)
    try:
        outcome = await game.play(ctx)
    except ScriptExhausted:
        outcome = None
    return outcome, ctx


# ---------------------------------------------------------------------------
# Untimed timeout keeps seats and colours together
# ---------------------------------------------------------------------------


async def test_untimed_timeout_plays_a_move_for_the_seat_and_keeps_colours() -> None:
    game = _game()
    # Black can always answer ...e5 whatever White's first move was.
    outcome, ctx = await _run(game, [_timeout(0), (1, "move", {"move": "e5"})])
    assert outcome is None
    assert len(game.board.move_stack) == 2, [m.uci() for m in game.board.move_stack]
    assert game.board.move_stack[1] == chess.Move.from_uci("e7e5")
    assert game.board.turn == chess.WHITE
    assert game.current == game.white_seat == 0
    forced = [m for m in ctx.recorded if m.source == "timeout_move"]
    assert len(forced) == 1 and forced[0].args["seat"] == 0
    assert forced[0].actor_seat is None and forced[0].is_game
    shown = _view_text(ctx.updates[1])
    assert "timed out" in shown and "Black (Bob) to act" in shown, shown


async def test_untimed_timeout_seat_cannot_play_the_other_colour() -> None:
    game = _game()
    # Before the fix Bob was asked next while White was still to move, so
    # his "e4" moved White's pawn.
    # No black piece can reach e4 on Black's first move.
    outcome, ctx = await _run(game, [_timeout(0), (1, "move", {"move": "e4"})])
    assert outcome is None
    assert len(game.board.move_stack) == 1, "Bob's e4 must be refused for Black"
    assert game.current == 1
    assert "Invalid or illegal move" in _view_text(ctx.updates[-1])


async def test_untimed_timeout_then_mate_credits_the_right_seat() -> None:
    game = _game()
    game.board = chess.Board(ONE_REPLY_THEN_MATE)
    assert game.current == 1
    outcome, ctx = await _run(game, [_timeout(1), (0, "move", {"move": "Re8"})])
    assert outcome is not None
    assert outcome.summary == {"winner": 0, "reason": "checkmate"}
    assert outcome.results == {0: Result.WIN, 1: Result.LOSS}
    assert any(
        m.source == "timeout_move" and m.args["move"] == "d3d2" for m in ctx.recorded
    )


async def test_untimed_timeout_never_pushes_a_null_move_in_check() -> None:
    game = _game()
    # Black king in check from the rook; every forced reply must be legal.
    game.board = chess.Board("4k3/8/8/8/8/8/8/K3R3 b - - 0 1")
    assert game.board.is_check()
    outcome, _ctx = await _run(game, [_timeout(1)])
    assert outcome is None
    assert game.board.move_stack[-1] != chess.Move.null()
    assert game.board.is_valid()
    assert game.current == 0


async def test_timeout_moves_replay_deterministically() -> None:
    live = _game(seed=7)
    _outcome, ctx = await _run(
        live, [_timeout(0), (1, "move", {"move": "e5"}), _timeout(0), _timeout(1)]
    )
    assert len(live.board.move_stack) == 4
    stored = [*ctx.recorded, _game_end(ctx.recorded)]

    replay = _game(seed=7)
    frames = await run_replay(replay, stored, emoji=EMOJI, started_at=None)
    assert frames
    assert replay.board.fen() == live.board.fen()

    # A different seed would pick other moves; the checkpoint row catches it.
    with pytest.raises(ReplayDivergence):
        await run_replay(_game(seed=8), stored, emoji=EMOJI, started_at=None)


async def test_failed_bot_turn_is_played_and_the_human_is_asked_next() -> None:
    players = _players()
    players[1].is_bot = True
    players[1].bot_difficulty = "random"
    game = Chess(players, {"color": "white", "creator_id": 101}, random.Random(3))

    async def _broken(request: BotRequest) -> Move:
        raise RuntimeError("bot crashed")

    game.bot_move = _broken  # type: ignore[method-assign]
    logger = logging.getLogger("strife.engine.testing")
    previous = logger.level
    logger.setLevel(logging.CRITICAL)
    try:
        outcome, ctx = await _run(game, [(0, "move", {"move": "e4"})])
    finally:
        logger.setLevel(previous)
    assert outcome is None
    # The bot's failed turn was still played, so White is asked next.
    assert len(game.board.move_stack) == 2
    assert game.current == 0
    assert [m.source for m in ctx.recorded][-2:] == ["timeout", "timeout_move"]


# ---------------------------------------------------------------------------
# Notation
# ---------------------------------------------------------------------------


def test_lowercase_b_capture_is_the_b_pawn_when_both_are_legal() -> None:
    board = chess.Board("4k3/8/8/8/8/2n5/1P1B4/4K3 w - - 0 1")
    move = parse_user_move(board, "bxc3")
    assert move == chess.Move.from_uci("b2c3")
    assert parse_user_move(board, "Bxc3") == chess.Move.from_uci("d2c3")


def test_lowercase_b_capture_falls_back_to_the_bishop() -> None:
    board = chess.Board("4k3/8/8/8/8/2n5/3B4/4K3 w - - 0 1")
    assert parse_user_move(board, "bxc3") == chess.Move.from_uci("d2c3")


def test_lowercase_b_pawn_capture_promotion() -> None:
    board = chess.Board("2n1k3/1P6/8/8/8/8/8/4K3 w - - 0 1")
    move = parse_user_move(board, "bxc8=q")
    assert move == chess.Move.from_uci("b7c8q")


def test_bb3_is_still_the_bishop() -> None:
    board = chess.Board()
    for san in ("e4", "e5", "Nf3", "Nc6", "Bc4", "Bc5"):
        board.push_san(san)
    move = parse_user_move(board, "bb3")
    assert (
        move is not None and board.piece_at(move.from_square).piece_type == chess.BISHOP
    )


# ---------------------------------------------------------------------------
# Flag with no mating material (FIDE 6.9)
# ---------------------------------------------------------------------------


def _clocked(fen: str) -> Chess:
    game = _game({"color": "white", "creator_id": 101, "clock_minutes": 1})
    game.board = chess.Board(fen)
    return game


def test_flag_against_a_bare_king_is_a_draw() -> None:
    game = _clocked("4k3/8/8/8/8/8/8/R3K3 w - - 0 1")
    out = game.forfeit_end_outcome(0, "timeout")
    assert out.results == {0: Result.DRAW, 1: Result.DRAW}
    assert out.summary["winner"] is None
    assert "Draw" in out.description and "Alice" in out.description
    assert game._outcome_emoji(out) == "hmm"


def test_flag_against_mating_material_still_loses() -> None:
    game = _clocked("4k3/8/8/8/8/8/8/R3K3 w - - 0 1")
    out = game.forfeit_end_outcome(1, "timeout")
    assert out.results == {0: Result.WIN, 1: Result.LOSS}
    assert out.summary == {"winner": 0, "reason": "timeout"}


def test_flag_against_a_lone_knight_follows_python_chess() -> None:
    # K+N cannot mate a bare king or K+Q, so White flagging is a draw.
    game = _clocked("3nk3/8/8/8/8/8/8/Q3K3 w - - 0 1")
    out = game.forfeit_end_outcome(0, "timeout")
    assert out.results == {0: Result.DRAW, 1: Result.DRAW}
    # Against a rook a mate exists (the rook can block its own king): a loss.
    game = _clocked("3nk3/8/8/8/8/8/8/R3K3 w - - 0 1")
    out = game.forfeit_end_outcome(0, "timeout")
    assert out.results == {0: Result.LOSS, 1: Result.WIN}


async def test_play_flag_with_no_mating_material_renders_a_draw() -> None:
    game = _clocked("4k3/8/8/8/8/8/8/R3K3 w - - 0 1")
    game.clocks = [0.0, 60.0]
    ctx = MockContext(game, emoji=EMOJI, script=[])
    outcome = await game.play(ctx)
    assert outcome.results == {0: Result.DRAW, 1: Result.DRAW}
    assert "Draw" in _view_text(ctx.updates[-1])


# ---------------------------------------------------------------------------
# Move checkpoint rows stay (stored logs have them)
# ---------------------------------------------------------------------------


async def test_stored_logs_with_move_checkpoints_still_replay() -> None:
    game = _game()
    _outcome, ctx = await _run(
        game, [(0, "move", {"move": "e4"}), (1, "move", {"move": "e5"})]
    )
    sources = [(m.actor_seat, m.source) for m in ctx.recorded]
    assert sources == [(0, "move"), (None, "move"), (1, "move"), (None, "move")]
    stored = [*ctx.recorded, _game_end(ctx.recorded)]
    replay = _game()
    await run_replay(replay, stored, emoji=EMOJI, started_at=None)
    assert replay.board.fen() == game.board.fen()


# ---------------------------------------------------------------------------
# Engine: replay of a forfeit by the seat to move
# ---------------------------------------------------------------------------


async def test_replay_of_a_forfeit_by_the_seat_to_move_shows_the_result() -> None:
    rows = [
        Move(0, "tile_00", {}, LogEntryKind.GAME, 0, datetime(2026, 1, 1, tzinfo=UTC)),
        Move(1, "forfeit", {"reason": "forfeit"}, LogEntryKind.SYSTEM, 1),
    ]
    game = TicTacToe(_players(), {}, random.Random(1))
    frames = await run_replay(game, rows, emoji=_emoji("tictactoe"), started_at=None)
    final = _view_text(frames[-1].view)
    assert frames[-1].turn_label == "Final"
    assert "Bob forfeited" in final, final
    assert "to act" not in final, final


# ---------------------------------------------------------------------------
# Engine: log args must survive the canonical (sorted-key) form
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [{1: "a", "b": 2}, {"x": float("nan")}, {"x": float("inf")}, {"s": {1, 2}}],
)
def test_record_event_rejects_args_replay_cannot_match(args: dict) -> None:
    with pytest.raises(TypeError):
        MatchLog().event("checkpoint", args)


def test_record_event_still_accepts_plain_json() -> None:
    log = MatchLog()
    log.event("checkpoint", {"b": [1, 2], "a": {"3": None}})
    # All-int keys sort fine and store as strings.
    log.event("checkpoint", {"n": {2: "x", 1: "y"}})
    assert [m.source for m in log.entries] == ["checkpoint", "checkpoint"]


@pytest.mark.parametrize("args", [{"s": {1, 2}}, {1: "a", "b": 2}, {"x": float("nan")}])
def test_bot_move_with_unstorable_args_is_invalid(args: dict) -> None:
    request = BotRequest(seat=0, difficulty="easy", sources=None)
    with pytest.raises(InvalidBotMove):
        validate_bot_move(request, Move(actor_seat=0, source="go", args=args))


# ---------------------------------------------------------------------------
# Engine: interactive MockContext lets a human answer an until="any" window
# ---------------------------------------------------------------------------


def _go_view() -> LayoutView:
    view = LayoutView()
    row = ActionRow()
    row.add_button(Button(source="go", label="Go"))
    view.add_action_row(row)
    return view


@game_metadata_from(
    key="race",
    name="Race",
    summary="First to act.",
    description="until=any probe.",
    player_count=PlayerCount(fixed=2),
    bots=(BotSpec("easy", "Configurable"),),
)
class _Race(Game):
    def __init__(self, players, settings, rng):
        super().__init__(players, settings, rng)
        self.bad_args = bool(settings.get("bad_args"))
        self.fail = bool(settings.get("fail"))
        self.windows = 0

    async def bot_move(self, request: BotRequest) -> Move:
        if self.fail:
            raise RuntimeError("bot failed")
        args = {"s": {1}} if self.bad_args else {}
        return Move(actor_seat=request.seat, source="go", args=args)

    async def play(self, ctx: GameContext) -> GameOutcome:
        while True:
            self.windows += 1
            answered = await ctx.request_inputs(
                _go_view(), actors={0, 1}, sources={"go"}, until="any"
            )
            if 0 in answered:
                return GameOutcome(
                    results={0: Result.WIN, 1: Result.LOSS},
                    summary={"winner": 0},
                    description="human won",
                    player_descriptions={},
                )


def _race(**settings) -> _Race:
    players = _players()
    players[1].is_bot = True
    players[1].bot_difficulty = "easy"
    return _Race(players, settings, random.Random(1))


@pytest.fixture
def _quiet_bots():
    logger = logging.getLogger("strife.engine.testing")
    previous = logger.level
    logger.setLevel(logging.CRITICAL)
    yield
    logger.setLevel(previous)


async def test_interactive_any_window_lets_the_human_act(monkeypatch) -> None:
    answers = iter(["0", "go", ""])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    game = _race()
    ctx = MockContext(game, emoji=_emoji("race"), interactive=True)
    outcome = await game.play(ctx)
    assert outcome.description == "human won"
    assert [(m.actor_seat, m.source) for m in ctx.recorded] == [(0, "go")]


async def test_interactive_failed_bot_with_a_human_present_does_not_stall(
    monkeypatch, _quiet_bots
) -> None:
    picks = ["1"] * (BOT_TIMEOUT_RUN_LIMIT + 5) + ["0", "go", ""]
    answers = iter(picks)
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    game = _race(fail=True)
    ctx = MockContext(game, emoji=_emoji("race"), interactive=True)
    outcome = await game.play(ctx)
    assert outcome.description == "human won"
    timeouts = [m for m in ctx.recorded if m.source == "timeout"]
    assert len(timeouts) == BOT_TIMEOUT_RUN_LIMIT + 5


async def test_non_interactive_failing_bot_still_stalls(_quiet_bots) -> None:
    game = _race(fail=True)
    ctx = MockContext(game, emoji=_emoji("race"), script=[])
    with pytest.raises(MatchStalled):
        await game.play(ctx)


async def test_bot_with_unstorable_args_becomes_a_timeout(_quiet_bots) -> None:
    # Before the fix the set reached the log and only the database writer
    # failed. Now each such move is an invalid bot move: a timeout.
    game = _race(bad_args=True)
    ctx = MockContext(game, emoji=_emoji("race"), script=[])
    with pytest.raises(MatchStalled):
        await game.play(ctx)
    assert all(m.source == "timeout" for m in ctx.recorded)
