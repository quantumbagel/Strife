"""Chess rule and engine checks that do not need Discord.

Assertions describe the correct behavior. Failures are product bugs.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from pathlib import Path

import chess
import chess.variant
import pytest

from strife.config.emoji import load_emoji_config
from strife.engine.context import noop_turn_deadline
from strife.engine.players import Move, Player, Result
from strife.engine.replay import run_replay
from strife.engine.requests import BotRequest
from strife.engine.testing import MockContext, ScriptExhausted
from strife.games.chess.game import Chess, parse_user_move
from strife.presentation.compiler import Compiler
from strife.presentation.emoji import EmojiResolver
from strife.routing.cache import InMemoryPayloadCache
from strife.routing.custom_id import CustomIdEncoder

ROOT = Path(__file__).resolve().parents[2]
EMOJI = EmojiResolver(load_emoji_config(ROOT / "config" / "emoji.yaml")).bind_game(
    "chess"
)

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)

ITALIAN = ("e4", "e5", "Nf3", "Nc6", "Bc4", "Bc5")
KNIGHT_DANCE = ("Nf3", "Nf6", "Ng1", "Ng8", "Nf3", "Nf6", "Ng1", "Ng8")
FOOLS = ("f3", "e5", "g4", "Qh4")

VARIANTS = (
    "standard",
    "crazyhouse",
    "king of the hill",
    "three-check",
    "atomic",
    "antichess",
    "horde",
    "racing kings",
)


def _players() -> list[Player]:
    return [
        Player(seat=0, user_id=101, display_name="Alice"),
        Player(seat=1, user_id=202, display_name="Bob"),
    ]


def _game(settings: dict | None = None, *, seed: int = 1) -> Chess:
    return Chess(_players(), settings or {"color": "white", "creator_id": 101}, random.Random(seed))


def _script(sans: tuple[str, ...] | list[str], white_seat: int = 0) -> list[tuple]:
    black = 1 - white_seat
    return [
        (white_seat if i % 2 == 0 else black, "move", {"move": san})
        for i, san in enumerate(sans)
    ]


async def _play(game: Chess, sans: tuple[str, ...] | list[str]):
    ctx = MockContext(game, emoji=EMOJI, script=_script(sans, game.white_seat))
    try:
        outcome = await game.play(ctx)
    except ScriptExhausted:
        outcome = None
    return outcome, ctx


def _line(sans: tuple[str, ...], board: chess.Board | None = None) -> chess.Board:
    board = board or chess.Board()
    for san in sans:
        board.push_san(san)
    return board


class _ClockFeed:
    """Scripted moves with explicit timestamps. started_at is visible to Chess.play."""

    def __init__(self, started_at: datetime, stamps: list[tuple[int, str, datetime]]):
        self.started_at = started_at
        self._stamps = list(stamps)
        self.emoji = EMOJI
        self.budgets: list[float | None] = []
        self.is_replay = False
        self.turn_timeout_seconds = None

    def turn_deadline(self, seconds: float | None = None):
        self.budgets.append(seconds)
        return noop_turn_deadline(seconds)

    def paused_seconds(self, start: datetime, end: datetime) -> float:
        return 0.0

    def is_bot(self, seat: int) -> bool:
        return False

    async def update(self, view) -> None:
        return None

    async def send_private(self, seat: int, view) -> None:
        return None

    async def respond_query(self, view) -> None:
        return None

    async def record_event(self, source: str, arguments: dict) -> None:
        return None

    async def request_input(self, view, *, actor: int, sources=None, **kwargs) -> Move:
        if not self._stamps:
            raise ScriptExhausted(f"no stamp for seat {actor}")
        seat, text, when = self._stamps.pop(0)
        assert seat == actor, (seat, actor, text)
        return Move(
            actor_seat=seat,
            source="move",
            args={"move": text},
            created_at=when,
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


def _compile(view) -> None:
    encoder = CustomIdEncoder(InMemoryPayloadCache(), signing_key=b"k" * 32)
    Compiler(EMOJI, encoder).compile(view, resource_id=1, prefix="g")


# ---------------------------------------------------------------------------
# Notation
# ---------------------------------------------------------------------------


def test_lowercase_bishop_move_does_not_push_the_b_pawn() -> None:
    board = _line(ITALIAN)
    move = parse_user_move(board, "bb3")
    assert move is not None
    piece = board.piece_at(move.from_square)
    assert piece is not None and piece.piece_type == chess.BISHOP, (
        f"bb3 played {board.san(move)} from {chess.square_name(move.from_square)}"
    )
    assert move.to_square == chess.B3


def test_uppercase_bishop_capture_does_not_fall_through_to_the_pawn() -> None:
    board = chess.Board("4k3/8/8/2p5/1P6/8/8/B3K3 w - - 0 1")
    assert any(board.san(m) == "bxc5" for m in board.legal_moves)
    assert not any(board.san(m) == "Bxc5" for m in board.legal_moves)
    move = parse_user_move(board, "Bxc5")
    assert move is None, (
        f"Bxc5 was accepted as {board.san(move)} from {chess.square_name(move.from_square)}"
    )


def test_lowercase_bishop_works_when_the_pawn_move_is_illegal() -> None:
    board = _line(ITALIAN + ("b4", "a6"))
    move = parse_user_move(board, "bb3")
    assert move is not None
    assert board.piece_at(move.from_square).piece_type == chess.BISHOP


def test_lowercase_castling_is_accepted() -> None:
    board = _line(ITALIAN)
    assert parse_user_move(board, "O-O") is not None
    assert parse_user_move(board, "0-0") is not None
    queenside = _line(("d4", "d5", "Nc3", "Nc6", "Bf4", "Bf5", "Qd2", "Qd7"))
    assert parse_user_move(queenside, "O-O-O") is not None
    kingside = parse_user_move(board, "o-o")
    queen = parse_user_move(queenside, "o-o-o")
    assert kingside is not None and board.is_kingside_castling(kingside), "o-o"
    assert queen is not None and queenside.is_queenside_castling(queen), "o-o-o"


def test_castling_is_illegal_through_into_and_out_of_check() -> None:
    through = chess.Board("k4r2/8/8/8/8/8/8/4K2R w K - 0 1")
    assert not through.is_check()
    assert through.is_attacked_by(chess.BLACK, chess.F1)
    assert parse_user_move(through, "O-O") is None

    into = chess.Board("k5r1/8/8/8/8/8/8/4K2R w K - 0 1")
    assert not into.is_check()
    assert into.is_attacked_by(chess.BLACK, chess.G1)
    assert parse_user_move(into, "O-O") is None

    out = chess.Board("k3r3/8/8/8/8/8/8/4K2R w K - 0 1")
    assert out.is_check()
    assert parse_user_move(out, "O-O") is None
    assert all(out.piece_type_at(m.from_square) == chess.KING for m in out.legal_moves)

    lost = chess.Board("4k3/8/8/8/8/8/8/4K2R w - - 0 1")
    assert parse_user_move(lost, "O-O") is None
    assert parse_user_move(lost, "e1g1") is None


def test_en_passant_only_on_the_immediate_reply_and_not_into_a_pin() -> None:
    live = _line(("e4", "a6", "e5", "d5"))
    move = parse_user_move(live, "exd6")
    assert move is not None and live.is_en_passant(move)
    expired = _line(("Nf3", "Nc6"), live.copy())
    assert parse_user_move(expired, "exd6") is None

    pinned = chess.Board("4r2k/8/8/3pP3/8/8/8/4K3 w - d6 0 1")
    assert parse_user_move(pinned, "exd6") is None
    assert any(pinned.san(m) == "e6" for m in pinned.legal_moves)


def test_promotion_accepts_every_piece_including_lowercase() -> None:
    fen = "8/P7/8/8/8/8/8/4K2k w - - 0 1"
    for text, piece in (
        ("a8=Q", chess.QUEEN),
        ("a8=R", chess.ROOK),
        ("a8=B", chess.BISHOP),
        ("a8=N", chess.KNIGHT),
        ("a8=q", chess.QUEEN),
        ("a7a8n", chess.KNIGHT),
    ):
        board = chess.Board(fen)
        move = parse_user_move(board, text)
        assert move is not None, text
        assert move.promotion == piece, text
    bare = chess.Board(fen)
    assert parse_user_move(bare, "a7a8") is None


def test_exact_san_and_uci_roundtrip_every_variant() -> None:
    rng = random.Random(7)
    for name in VARIANTS:
        cls = chess.variant.find_variant(name)
        for seed in range(4):
            board = cls()
            local = random.Random(seed)
            for _ in range(12):
                legal = list(board.legal_moves)
                if not legal or board.is_game_over(claim_draw=False):
                    break
                move = local.choice(legal)
                san = board.san(move)
                uci = move.uci()
                assert parse_user_move(board, san) == move, (name, san)
                assert parse_user_move(board, uci) == move, (name, uci)
                board.push(move)
            assert parse_user_move(board, "not-a-move") is None
    # chess960 castling, both the king-to-rook UCI and O-O
    for pos in rng.sample(range(960), 40):
        board = chess.Board.from_chess960_pos(pos)
        for move in board.legal_moves:
            if not board.is_castling(move):
                continue
            assert parse_user_move(board, move.uci()) == move, (pos, move.uci())
            assert parse_user_move(board, board.san(move)) == move, (pos, board.san(move))


def test_moving_out_of_check_is_required() -> None:
    board = chess.Board("4r2k/8/8/8/8/8/8/4K3 w - - 0 1")
    assert board.is_check()
    assert parse_user_move(board, "Kf1") is not None
    assert parse_user_move(board, "a3") is None


# ---------------------------------------------------------------------------
# Draws, mates, variants
# ---------------------------------------------------------------------------


async def test_fifty_move_claim_does_not_override_mate() -> None:
    game = _game()
    game.board = chess.Board("k7/8/KQ6/8/8/8/8/8 w - - 99 80")
    game.current = game.white_seat
    outcome, ctx = await _play(game, ("Qd8#",))
    assert outcome is not None
    assert outcome.summary["reason"] == "checkmate", outcome.summary
    assert outcome.summary["winner"] == game.white_seat
    assert ctx.recorded, "the mating move was never accepted"


async def test_fifty_move_at_98_still_allows_mate() -> None:
    game = _game()
    game.board = chess.Board("k7/8/KQ6/8/8/8/8/8 w - - 98 80")
    game.current = game.white_seat
    outcome, _ctx = await _play(game, ("Qd8#",))
    assert outcome is not None
    assert outcome.summary["reason"] == "checkmate", outcome.summary
    assert outcome.summary["winner"] == game.white_seat


async def test_threefold_not_declared_before_the_repetition() -> None:
    game = _game()
    outcome, _ctx = await _play(game, KNIGHT_DANCE[:-1])
    assert not game.board.is_repetition(3)
    assert outcome is None, outcome.summary if outcome else None


async def test_checkmate_stalemate_and_insufficient_material() -> None:
    game = _game()
    outcome, _ctx = await _play(game, FOOLS)
    assert outcome is not None
    assert outcome.summary["reason"] == "checkmate"
    assert outcome.summary["winner"] == 1 - game.white_seat
    assert outcome.results[outcome.summary["winner"]] == Result.WIN

    stale = _game()
    stale.board = chess.Board("7k/5Q2/6K1/8/8/8/8/8 b - - 0 1")
    stale.current = 1 - stale.white_seat
    assert stale.board.is_stalemate()
    outcome, _ctx = await _play(stale, ())
    assert outcome is not None and outcome.summary["reason"] == "stalemate"
    assert outcome.summary["winner"] is None

    for fen, reason in (
        ("4k3/8/8/8/8/8/8/4K3 w - - 0 1", "insufficient material"),
        ("4k3/8/8/8/8/8/8/3NK3 w - - 0 1", "insufficient material"),
        ("4k3/8/8/8/8/8/8/3BK3 w - - 0 1", "insufficient material"),
        ("4k3/8/8/8/8/8/5b2/4K1B1 w - - 0 1", "insufficient material"),
    ):
        drawn = _game()
        drawn.board = chess.Board(fen)
        drawn.current = drawn.white_seat
        outcome, _ctx = await _play(drawn, ())
        assert outcome is not None and outcome.summary["reason"] == reason, fen

    live = _game()
    live.board = chess.Board("4k3/8/8/8/8/8/8/3RK3 w - - 0 1")
    live.current = live.white_seat
    outcome, _ctx = await _play(live, ())
    assert outcome is None
    two_knights = _game()
    two_knights.board = chess.Board("4k3/8/8/8/8/8/8/2NNK3 w - - 0 1")
    two_knights.current = two_knights.white_seat
    outcome, _ctx = await _play(two_knights, ())
    assert outcome is None


async def test_creator_black_wins_fools_mate() -> None:
    players = _players()
    game = Chess(
        players,
        {"color": "black", "creator_id": players[0].user_id},
        random.Random(1),
    )
    assert game.white_seat == 1
    outcome, _ctx = await _play(game, FOOLS)
    assert outcome is not None
    assert outcome.summary["reason"] == "checkmate"
    assert outcome.summary["winner"] == 0
    assert outcome.results[0] == Result.WIN
    assert outcome.results[1] == Result.LOSS


async def test_variant_endings() -> None:
    atomic = _game({"variant": "atomic", "color": "white", "creator_id": 101})
    atomic.board = chess.variant.AtomicBoard("k7/p7/8/8/8/8/8/R6K w - - 0 1")
    atomic.current = atomic.white_seat
    outcome, _ctx = await _play(atomic, ("Rxa7",))
    assert outcome is not None
    assert outcome.summary == {"winner": 0, "reason": "explosion"}

    hill = _game({"variant": "king of the hill", "color": "white", "creator_id": 101})
    hill.board = chess.variant.KingOfTheHillBoard("8/8/8/8/8/3K4/8/4k3 w - - 0 1")
    hill.current = hill.white_seat
    outcome, _ctx = await _play(hill, ("Kd4",))
    assert outcome is not None
    assert outcome.summary == {"winner": 0, "reason": "king of the hill"}

    race = _game({"variant": "racing kings", "color": "white", "creator_id": 101})
    race.board = chess.variant.RacingKingsBoard("8/6K1/8/8/8/8/8/k7 w - - 0 1")
    race.current = race.white_seat
    outcome, _ctx = await _play(race, ("Kh8",))
    assert outcome is not None
    assert outcome.summary == {"winner": 0, "reason": "reaching the eighth rank"}

    catch = _game({"variant": "racing kings", "color": "white", "creator_id": 101})
    catch.board = chess.variant.RacingKingsBoard("8/K6k/8/8/8/8/8/8 w - - 0 1")
    catch.current = catch.white_seat
    outcome, _ctx = await _play(catch, ("Ka8", "Kh8"))
    assert outcome is not None
    assert outcome.summary["winner"] is None
    assert outcome.summary["reason"] == "variant draw"

    horde = _game({"variant": "horde", "color": "white", "creator_id": 101})
    horde.board = chess.variant.HordeBoard("8/8/8/8/8/7k/6p1/7P b - - 0 1")
    horde.current = 1 - horde.white_seat
    ctx = MockContext(
        horde, emoji=EMOJI, script=[(horde.current, "move", {"move": "gxh1=Q"})]
    )
    try:
        outcome = await horde.play(ctx)
    except ScriptExhausted:
        outcome = None
    assert outcome is not None
    assert outcome.summary == {"winner": 1, "reason": "destroying the horde"}

    checks = _game({"variant": "three-check", "color": "white", "creator_id": 101})
    outcome, ctx = await _play(
        checks, ("e4", "d6", "Bb5+", "c6", "Bxc6+", "Nxc6", "Qh5", "Nf6", "Qxf7+")
    )
    assert outcome is not None
    assert outcome.summary == {"winner": 0, "reason": "three checks"}
    assert ctx.updates
    shown = _view_text(ctx.updates[3])
    assert "White 2" in shown and "Black 3" in shown, shown


def test_antichess_must_capture_and_may_promote_to_king() -> None:
    board = chess.variant.AntichessBoard()
    board.push_san("e4")
    board.push_san("d5")
    assert parse_user_move(board, "Nf3") is None
    capture = parse_user_move(board, "exd5")
    assert capture is not None and board.is_capture(capture)
    promo = chess.variant.AntichessBoard("8/P7/8/8/8/8/8/k6K w - - 0 1")
    move = parse_user_move(promo, "a8=K")
    assert move is not None and move.promotion == chess.KING


async def test_crazyhouse_capture_fills_the_pocket_and_drops() -> None:
    game = _game({"variant": "crazyhouse", "color": "white", "creator_id": 101})
    outcome, ctx = await _play(game, ("e4", "d5", "exd5", "Nf6"))
    assert outcome is None
    assert game.board.pockets[chess.WHITE].count(chess.PAWN) == 1
    drop = parse_user_move(game.board, "P@e4")
    assert drop is not None and drop.drop == chess.PAWN
    assert parse_user_move(game.board, "N@e4") is None
    shown = _view_text(ctx.updates[-1])
    assert "White `P`" in shown, shown


async def test_checkmate_render_and_replay_include_the_final_position() -> None:
    rendered: list[str] = []
    real = Chess.render

    def spy(self, ctx, **kwargs):
        rendered.append(self.board.fen())
        return real(self, ctx, **kwargs)

    monkey = pytest.MonkeyPatch()
    monkey.setattr(Chess, "render", spy)
    try:
        game = _game()
        outcome, ctx = await _play(game, FOOLS)
        assert outcome is not None and outcome.summary["reason"] == "checkmate"
        assert rendered, "play never rendered"
        live_ok = rendered[-1] == game.board.fen()
        live_name = ctx.updates[-1].files[0].filename

        rendered.clear()
        replay = _game()
        frames = await run_replay(
            replay, list(ctx.recorded), emoji=EMOJI, started_at=None
        )
        replay_ok = bool(rendered) and rendered[-1] == replay.board.fen()
        replay_name = frames[-1].view.files[0].filename if frames else None
        assert live_ok and replay_ok, (
            f"live {live_name} fen_match={live_ok}; "
            f"replay {replay_name} fen_match={replay_ok}"
        )
        assert live_name == "board_4.png"
        assert replay_name == "board_4.png"
    finally:
        monkey.undo()


# ---------------------------------------------------------------------------
# Clocks, bots, layout
# ---------------------------------------------------------------------------


async def test_genuine_overtime_loses() -> None:
    game = _game({"clock_minutes": 1, "increment_seconds": 0, "color": "white", "creator_id": 101})
    feed = _ClockFeed(
        T0,
        [
            (0, "e4", T0 + timedelta(seconds=70)),
            (1, "e5", T0 + timedelta(seconds=72)),
        ],
    )
    outcome = await game.play(feed)
    assert outcome.summary["reason"] == "timeout"
    assert outcome.summary["winner"] == 1


async def test_resume_downtime_is_not_charged_to_the_player_to_move() -> None:
    game = _game({"clock_minutes": 1, "increment_seconds": 0, "color": "white", "creator_id": 101})
    feed = _ClockFeed(
        T0,
        [
            (0, "e4", T0 + timedelta(seconds=10)),
            (1, "e5", T0 + timedelta(hours=2)),
            (0, "Nf3", T0 + timedelta(hours=2, seconds=2)),
        ],
    )
    try:
        outcome = await game.play(feed)
    except ScriptExhausted:
        outcome = None
    assert 40 <= game.clocks[0] <= 55, game.clocks
    assert game.clocks[1] > 30, (
        game.clocks,
        feed.budgets,
        None if outcome is None else outcome.summary,
    )
    assert outcome is None or outcome.summary.get("reason") != "timeout"


def test_clock_display_follows_the_white_seat() -> None:
    game = _game({"color": "black", "creator_id": 101, "clock_minutes": 1})
    assert game.white_seat == 1
    game.time_control_active = True
    game.clocks = [100.0, 90.0]
    game.increment = 0
    text = game._format_clocks()
    assert "White: `01:30`" in text
    assert "Black: `01:40`" in text


async def test_long_illegal_move_still_compiles(monkeypatch) -> None:
    game = _game()
    blob = "A" * 4500
    ctx = MockContext(
        game,
        emoji=EMOJI,
        script=[(0, "move", {"move": blob}), (0, "move", {"move": "e4"})],
    )
    try:
        await game.play(ctx)
    except ScriptExhausted:
        pass
    assert game.board.piece_at(chess.E4).piece_type == chess.PAWN
    error_views = [view for view in ctx.updates if "Invalid" in _view_text(view)]
    assert error_views, "illegal move produced no error view"
    _compile(error_views[-1])


async def test_bots_only_return_legal_moves(monkeypatch) -> None:
    async def _no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr("strife.games.chess.game.asyncio.sleep", _no_sleep)

    class _Stop(Exception):
        pass

    real = Chess.apply_move

    def watch(self, move: Move) -> None:
        text = move.args.get("move") or move.source
        parsed = parse_user_move(self.board, str(text))
        assert parsed is not None and parsed in self.board.legal_moves, text
        real(self, move)
        if len(self.board.move_stack) >= 20:
            raise _Stop

    monkeypatch.setattr(Chess, "apply_move", watch)
    for name in VARIANTS:
        players = [
            Player(0, None, "White", is_bot=True, bot_difficulty="random"),
            Player(1, None, "Black", is_bot=True, bot_difficulty="capture-priority"),
        ]
        game = Chess(players, {"variant": name}, random.Random(3))
        # Bot choices come from bot_rng, which the game does not seed.
        game.bot_rng = random.Random(3)
        ctx = MockContext(game, emoji=EMOJI, script=[])
        try:
            await game.play(ctx)
        except _Stop:
            continue
        # Random play can legitimately finish early, e.g. an atomic explosion.
        assert game._outcome() is not None, name


async def test_capture_priority_bot_captures_when_it_can(monkeypatch) -> None:
    async def _no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr("strife.games.chess.game.asyncio.sleep", _no_sleep)
    game = _game()
    game.board = _line(("e4", "d5"))
    game.current = game.white_seat
    request = BotRequest(seat=0, difficulty="capture-priority", sources=None)
    seen: set[str] = set()
    for seed in range(15):
        game.bot_rng = random.Random(seed)
        move = await game.bot_move(request)
        parsed = parse_user_move(game.board, move.source)
        assert parsed is not None and parsed in game.board.legal_moves
        assert game.board.is_capture(parsed), move.source
        seen.add(move.source)
    assert seen
