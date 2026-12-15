from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass
from datetime import UTC, timedelta
from functools import lru_cache

import chess
import chess.svg
import chess.variant
import resvg_py

from strife.engine import (
    BotRequest,
    BotSpec,
    GameContext,
    GameOutcome,
    Interrupt,
    Move,
    MoveParam,
    OptionType,
    ParamType,
    Player,
    PlayerCount,
    PlayerOrder,
    Result,
    SettingOption,
    SlashMove,
    TimeoutConsequence,
    TurnBasedGame,
    game_metadata_from,
    run_cpu,
)
from strife.presentation.components import (
    Container,
    DeferredViewFile,
    LayoutView,
    MediaGallery,
    MediaGalleryItem,
    ViewFile,
)
from strife.presentation.game_ui import game_container
from strife.presentation.style import add_body, add_meta

BOARD_COLORS = {
    "square light": "#f0d9b5",
    "square dark": "#b58863",
    "square light lastmove": "#f6f58b",
    "square dark lastmove": "#c8cb58",
    "margin": "#26282e",
}

VARIANT_STANDARD = "standard"
VARIANT_CHESS960 = "chess960"
VARIANT_CHOICES = (
    VARIANT_STANDARD,
    VARIANT_CHESS960,
    "crazyhouse",
    "king of the hill",
    "three-check",
    "atomic",
    "antichess",
    "horde",
    "racing kings",
)

_VARIANT_BOARDS: dict[str, type[chess.Board]] = {
    VARIANT_STANDARD: chess.Board,
    "crazyhouse": chess.variant.CrazyhouseBoard,
    "king of the hill": chess.variant.KingOfTheHillBoard,
    "three-check": chess.variant.ThreeCheckBoard,
    "atomic": chess.variant.AtomicBoard,
    "antichess": chess.variant.AntichessBoard,
    "horde": chess.variant.HordeBoard,
    "racing kings": chess.variant.RacingKingsBoard,
}

_TERMINATION_LABELS = {
    chess.Termination.CHECKMATE: "checkmate",
    chess.Termination.STALEMATE: "stalemate",
    chess.Termination.INSUFFICIENT_MATERIAL: "insufficient material",
    chess.Termination.SEVENTYFIVE_MOVES: "seventy-five-move rule",
    chess.Termination.FIVEFOLD_REPETITION: "fivefold repetition",
    chess.Termination.FIFTY_MOVES: "fifty-move rule",
    chess.Termination.THREEFOLD_REPETITION: "threefold repetition",
    chess.Termination.VARIANT_DRAW: "variant draw",
}

_VARIANT_WIN_LABELS = {
    "king of the hill": "king of the hill",
    "three-check": "three checks",
    "atomic": "explosion",
    "antichess": "losing all pieces",
    "horde": "destroying the horde",
    "racing kings": "reaching the eighth rank",
}


_UPPER_PIECES = frozenset("NBRQK")
_LOWER_PIECES = frozenset("nbrqk")
# The refusal is quoted on the board. Discord text displays die at 4000
# characters, and a slash string can be far longer than a legal move.
_MOVE_ECHO_LIMIT = 80
# A submit this far past zero still loses on time. A larger gap is not
# thinking time: resume rewinds the previous timestamp, and the host
# re-arms the deadline from the moment the match goes live again. Gateway
# outages are logged and credited before this check (``_credit_pauses``);
# a restart writes no such row, so its downtime still relies on this.
_LATE_FLAG_GRACE = 30.0


@dataclass(frozen=True, slots=True)
class _BoardImage:
    # Only these three values affect chess.svg's pixels. In particular, never
    # retain a Board (and its growing undo stack) in a replay frame or cache.
    placement: str
    last_move: str | None
    check: int | None

    def __call__(self) -> bytes:
        return _board_png(self)


@lru_cache(maxsize=16)
def _board_png(image: _BoardImage) -> bytes:
    svg = chess.svg.board(
        chess.BaseBoard(image.placement),
        lastmove=chess.Move.from_uci(image.last_move) if image.last_move else None,
        check=image.check,
        colors=BOARD_COLORS,
    )
    return resvg_py.svg_to_bytes(svg_string=svg, width=450, height=450)


def _without_ep_suffix(text: str) -> str:
    """Drop a trailing en-passant note (``e.p.`` / ``ep``) python-chess rejects."""
    lowered = text.lower()
    for suffix in (" e.p.", " e.p", " ep", "e.p.", "e.p"):
        if lowered.endswith(suffix):
            return text[: -len(suffix)].strip()
    return text


def _canonical_castling(text: str) -> str | None:
    """``o-o`` / ``0-0`` (and queenside, with check marks) as python-chess SAN."""
    body = text.lower().replace("0", "o")
    suffix = ""
    if body.endswith(("+", "#")):
        suffix = body[-1]
        body = body[:-1]
    if body == "o-o":
        return "O-O" + suffix
    if body == "o-o-o":
        return "O-O-O" + suffix
    return None


def _legal_san(board: chess.Board, text: str) -> chess.Move | None:
    try:
        move = board.parse_san(text)
    except ValueError:
        return None
    if move in board.legal_moves:
        return move
    return None


def _legal_uci(board: chess.Board, text: str) -> chess.Move | None:
    try:
        move = board.parse_uci(text)
    except ValueError:
        return None
    if move in board.legal_moves:
        return move
    return None


def _quoted_move(text: str) -> str:
    flat = " ".join(text.split())
    if len(flat) <= _MOVE_ECHO_LIMIT:
        return flat
    return flat[:_MOVE_ECHO_LIMIT] + "..."


def _is_b_pawn_capture(text: str) -> bool:
    """``bxc3`` / ``bxa8=Q``: SAN for a b-pawn capture, not a bishop move."""
    return (
        len(text) >= 4
        and text[0] == "b"
        and text[1] in "xX"
        and text[2] in "abcdefgh"
        and text[3] in "12345678"
    )


def parse_user_move(board: chess.Board, text: str) -> chess.Move | None:
    text = _without_ep_suffix(text.strip())
    if not text:
        return None

    # Castling is case-insensitive. ``o-o`` is not a UCI move and not a pawn.
    castling = _canonical_castling(text)
    if castling is not None:
        return _legal_san(board, castling)

    uci = _legal_uci(board, text.lower())
    if uci is not None:
        return uci

    # An explicit uppercase piece is that piece. Lowercasing it would turn an
    # illegal bishop capture (``Bxc5``) into the b-pawn capture.
    if text[0] in _UPPER_PIECES:
        exact = _legal_san(board, text)
        if exact is not None:
            return exact
        folded = text[0] + text[1:].lower()
        if folded != text:
            return _legal_san(board, folded)
        return None

    # Lowercase piece letters are a convenience (``nf3``, ``bb3``). Prefer the
    # piece when it is legal so ``bb3`` is the bishop, not the b-pawn. A ``b``
    # capturing onto a square (``bxc3``) is SAN for the b-pawn, so that one is
    # the pawn when it is legal and only falls back to the bishop.
    if text[0] in _LOWER_PIECES:
        if _is_b_pawn_capture(text):
            pawn = _legal_san(board, text)
            if pawn is not None:
                return pawn
        piece = _legal_san(board, text[0].upper() + text[1:])
        if piece is not None:
            return piece

    pawn = _legal_san(board, text)
    if pawn is not None:
        return pawn
    lowered = text.lower()
    if lowered != text:
        return _legal_san(board, lowered)
    return None


def _termination_label(termination: chess.Termination, variant: str) -> str:
    if termination in (chess.Termination.VARIANT_WIN, chess.Termination.VARIANT_LOSS):
        return _VARIANT_WIN_LABELS.get(variant, "variant rule")
    return _TERMINATION_LABELS.get(
        termination, termination.name.replace("_", " ").lower()
    )


def _pocket_text(pocket: chess.variant.CrazyhousePocket) -> str:
    letters: list[str] = []
    for piece_type, letter in (
        (chess.QUEEN, "Q"),
        (chess.ROOK, "R"),
        (chess.BISHOP, "B"),
        (chess.KNIGHT, "N"),
        (chess.PAWN, "P"),
    ):
        letters.extend([letter] * pocket.count(piece_type))
    return " ".join(letters) if letters else "—"


@game_metadata_from(
    key="chess",
    name="Chess",
    summary="Chess with variants and optional clocks.",
    description="Two players. Use /chess move: e4, Nf3, or e2e4. Variants and clocks are lobby settings.",
    tags=("classic", "strategy", "2p"),
    author="Strife",
    author_link=None,
    source_link=None,
    how_to_play_link="https://en.wikipedia.org/wiki/Rules_of_chess",
    time_estimate="15m",
    difficulty=4,
    player_count=PlayerCount(fixed=2),
    player_order=PlayerOrder.RANDOM,
    bots=(
        BotSpec("random", "Random legal move"),
        BotSpec("capture-priority", "Prioritizes captures, then random"),
    ),
    bot_takeover_difficulty="capture-priority",
    settings=(
        SettingOption(
            key="variant",
            title="Ruleset",
            description="Standard, Chess960, Crazyhouse, and other variants",
            type=OptionType.CHOICE,
            default=VARIANT_STANDARD,
            choices=VARIANT_CHOICES,
            emoji="game",
        ),
        SettingOption(
            key="clock_minutes",
            title="Clock (minutes)",
            description="Minutes on each clock. 0 means no clock.",
            type=OptionType.INT,
            default=0,
            minimum=0,
            maximum=180,
            emoji="timer",
        ),
        SettingOption(
            key="increment_seconds",
            title="Increment (seconds)",
            description="Seconds added after each move.",
            type=OptionType.INT,
            default=0,
            minimum=0,
            maximum=60,
            emoji="time",
        ),
        SettingOption(
            key="color",
            title="Creator Color",
            description="White, black, or random.",
            type=OptionType.CHOICE,
            default="random",
            choices=("random", "white", "black"),
            emoji="first_move",
            choice_emojis=(
                ("random", "restart"),
                ("white", "user"),
                ("black", "user"),
            ),
        ),
    ),
    slash_moves=(
        SlashMove(
            name="move",
            description="Make a chess move (e.g. e4, Nf3, e2e4)",
            params=(
                MoveParam(
                    name="move",
                    description="The move to play in SAN or UCI notation",
                    type=ParamType.STRING,
                    required=True,
                ),
            ),
        ),
    ),
)
class Chess(TurnBasedGame):
    def __init__(self, players: list[Player], settings, rng: random.Random):
        super().__init__(players, settings, rng)
        self._chess960_pos: int | None = None
        self.white_seat = 0
        self._apply_creator_color()
        self.reset()

    def _variant(self) -> str:
        value = str(self.setting("variant", VARIANT_STANDARD)).lower()
        if value == VARIANT_CHESS960 or value in _VARIANT_BOARDS:
            return value
        return VARIANT_STANDARD

    def _apply_creator_color(self) -> None:
        self.white_seat = 0
        mode = str(self.setting("color", "random")).lower()
        if mode not in ("white", "black") or len(self.players) != 2:
            return
        creator_id = self.settings.get("creator_id")
        if creator_id is None:
            return
        creator = next((p for p in self.players if p.user_id == creator_id), None)
        if creator is None:
            return
        if mode == "white":
            self.white_seat = creator.seat
        else:
            self.white_seat = 1 - creator.seat

    def _new_board(self) -> chess.Board:
        variant = self._variant()
        if variant == VARIANT_CHESS960:
            if self._chess960_pos is None:
                self._chess960_pos = self.rng.randint(0, 959)
            return chess.Board.from_chess960_pos(self._chess960_pos)
        return _VARIANT_BOARDS.get(variant, chess.Board)()

    def _clock_config(self) -> tuple[bool, list[float], float]:
        if "time_control" in self.settings and "clock_minutes" not in self.settings:
            time_control = str(self.settings.get("time_control") or "none")
            if time_control == "none":
                return False, [0.0, 0.0], 0.0
            try:
                base_str, inc_str = time_control.split("+", 1)
                base = float(base_str) * 60.0
                return True, [base, base], float(inc_str)
            except ValueError:
                return False, [0.0, 0.0], 0.0
        minutes = int(self.setting("clock_minutes", 0))
        increment = int(self.setting("increment_seconds", 0))
        if minutes <= 0:
            return False, [0.0, 0.0], 0.0
        base = float(minutes) * 60.0
        return True, [base, base], float(max(0, increment))

    def _seat_for(self, color: chess.Color) -> int:
        return self.white_seat if color == chess.WHITE else 1 - self.white_seat

    @property
    def current(self) -> int:
        """The seat to move, read from ``board.turn``.

        Derived rather than stored, so a seat can never end up playing the
        other colour's pieces (labels and ``white_seat`` credit stay right).
        """
        return self._seat_for(self.board.turn)

    @current.setter
    def current(self, seat: int) -> None:
        if seat != self.current:
            raise ValueError(
                f"seat {seat} cannot be current: the board has "
                f"{'White' if self.board.turn == chess.WHITE else 'Black'} to move"
            )

    def reset(self) -> None:
        self.board = self._new_board()
        active, clocks, increment = self._clock_config()
        self.time_control_active = active
        self.clocks = clocks
        self.increment = increment
        self.last_move_time = None

    def _format_time(self, seconds: float) -> str:
        seconds = max(seconds, 0)
        mins = int(seconds // 60)
        secs = int(seconds % 60)
        return f"{mins:02d}:{secs:02d}"

    def _format_clocks(self) -> str:
        clocks = (
            f"White: `{self._format_time(self.clocks[self.white_seat])}` · "
            f"Black: `{self._format_time(self.clocks[1 - self.white_seat])}`"
        )
        if self.increment:
            clocks += f" (+{int(self.increment)}s)"
        return clocks

    def _ruleset_label(self) -> str:
        variant = self._variant()
        if variant == VARIANT_CHESS960:
            pos = f" · #{self._chess960_pos}" if self._chess960_pos is not None else ""
            return f"Chess960{pos}"
        return variant.capitalize()

    def _naive_utc(self, moment):
        if moment.tzinfo is not None:
            return moment.astimezone(UTC).replace(tzinfo=None)
        return moment

    def _elapsed_seconds(self, move: Move) -> float | None:
        if (
            not self.time_control_active
            or move.actor_seat is None
            or self.last_move_time is None
            or move.created_at is None
        ):
            return None
        return (
            self._naive_utc(move.created_at) - self._naive_utc(self.last_move_time)
        ).total_seconds()

    def _credit_pauses(self, ctx: GameContext, move: Move) -> None:
        """Start the mover's clock later by the time the host was paused.

        The host logs each gateway outage; the part inside this stretch of
        the turn is not thinking time.
        """
        if (
            not self.time_control_active
            or self.last_move_time is None
            or move.created_at is None
        ):
            return
        paused = ctx.paused_seconds(
            self.last_move_time, self._naive_utc(move.created_at)
        )
        if paused > 0:
            self.last_move_time += timedelta(seconds=paused)

    def _is_past_flag(self, move: Move) -> bool:
        """True when this move arrived after the mover's clock hit zero.

        A gap longer than the remaining time plus ``_LATE_FLAG_GRACE`` is
        downtime from a restart, not a late move. The host re-arms the
        deadline, so that gap is not charged and the move still counts.
        """
        elapsed = self._elapsed_seconds(move)
        if elapsed is None or move.actor_seat is None:
            return False
        remaining = self.clocks[move.actor_seat]
        if remaining <= 0 < elapsed:
            return True
        if elapsed <= remaining:
            return False
        return elapsed <= remaining + _LATE_FLAG_GRACE

    def _consume_thinking_time(self, move: Move) -> None:
        """Subtract elapsed clock time without applying increment."""
        if not self.time_control_active or move.actor_seat is None:
            return
        elapsed = self._elapsed_seconds(move)
        if elapsed is not None:
            remaining = self.clocks[move.actor_seat]
            if elapsed < 0 or elapsed > remaining + _LATE_FLAG_GRACE:
                elapsed = 0.0
            self.clocks[move.actor_seat] = max(0.0, remaining - elapsed)
        if move.created_at is not None:
            self.last_move_time = self._naive_utc(move.created_at)

    def _tick_clock(self, move: Move) -> None:
        self._consume_thinking_time(move)
        if self.time_control_active and move.actor_seat is not None:
            self.clocks[move.actor_seat] += self.increment

    def apply_move(self, move: Move) -> None:
        if move.source == "move":
            move_text = move.args.get("move") or ""
        else:
            move_text = move.source
        m = parse_user_move(self.board, move_text)
        if m is None:
            return
        if self._is_past_flag(move):
            self._consume_thinking_time(move)
            return
        self._tick_clock(move)
        self.board.push(m)

    def replay_label(self) -> str | None:
        n = len(self.board.move_stack)
        return "Start" if n == 0 else f"Move {n}"

    def _action_status(self, ctx: GameContext, seat: int) -> str:
        player = self.players[seat]
        color = "White" if seat == self.white_seat else "Black"
        check_str = " · In check" if self.board.is_check() else ""
        if player.is_bot:
            return f"{color} to move · {player.mention}{check_str}"
        return f"{color} ({player.mention}) to act{check_str}"

    def _last_move_label(self) -> str | None:
        if not self.board.move_stack:
            return None
        # SAN needs the position before the move. Never pop the live board.
        previous = self.board.copy(stack=1)
        move = previous.pop()
        return previous.variation_san([move])

    def _clock_loss_outcome(self, loser_seat: int) -> GameOutcome:
        """``loser_seat`` ran out of time.

        FIDE 6.9: that is a draw, not a loss, when the opponent cannot
        checkmate by any series of legal moves.
        """
        winner = 1 - loser_seat
        winner_mention = str(self.players[winner])
        winner_color = chess.WHITE if winner == self.white_seat else chess.BLACK
        if self.board.has_insufficient_material(winner_color):
            reason = "timeout vs insufficient material"
            loser_mention = str(self.players[loser_seat])
            return GameOutcome(
                results={winner: Result.DRAW, loser_seat: Result.DRAW},
                summary={"winner": None, "reason": reason},
                description=(
                    f"Draw: {loser_mention} ran out of time, but "
                    f"{winner_mention} cannot checkmate"
                ),
                player_descriptions={
                    winner: "Draw (opponent out of time, no mating material)",
                    loser_seat: "Draw (out of time, opponent cannot mate)",
                },
            )
        return GameOutcome(
            results={winner: Result.WIN, loser_seat: Result.LOSS},
            summary={"winner": winner, "reason": "timeout"},
            description=f"{winner_mention} won on time",
            player_descriptions={winner: "Won on time", loser_seat: "Lost on time"},
        )

    def forfeit_end_outcome(
        self, forfeiter_seat: int, reason: str = "forfeit"
    ) -> GameOutcome:
        if reason == "timeout" and self.time_control_active:
            return self._clock_loss_outcome(forfeiter_seat)
        return super().forfeit_end_outcome(forfeiter_seat, reason=reason)

    def _outcome(self) -> GameOutcome | None:
        # claim_draw treats a draw as already available when the next legal
        # move would create it, which takes a mate and ends a repetition one
        # ply early. Automatic draws are the ones that already hold: checkmate
        # and the library's other endings, then fifty moves and threefold once
        # the position itself has reached them. Seventy-five and fivefold stay
        # ahead of those, since outcome() reports them first.
        result = self.board.outcome(claim_draw=False)
        if result is None and self.board.is_fifty_moves():
            result = chess.Outcome(chess.Termination.FIFTY_MOVES, None)
        elif result is None and self.board.is_repetition(3):
            result = chess.Outcome(chess.Termination.THREEFOLD_REPETITION, None)
        if result is None:
            return None

        reason = _termination_label(result.termination, self._variant())
        if result.winner is None:
            return GameOutcome(
                results={0: Result.DRAW, 1: Result.DRAW},
                summary={"winner": None, "reason": reason},
                description=f"Draw by {reason}",
                player_descriptions={0: f"Draw ({reason})", 1: f"Draw ({reason})"},
            )

        winner = (
            self.white_seat if result.winner == chess.WHITE else 1 - self.white_seat
        )
        loser = 1 - winner
        winner_mention = str(self.players[winner])
        return GameOutcome(
            results={winner: Result.WIN, loser: Result.LOSS},
            summary={"winner": winner, "reason": reason},
            description=f"{winner_mention} won by {reason}",
            player_descriptions={winner: f"Won by {reason}", loser: "Lost"},
        )

    def _outcome_emoji(self, outcome: GameOutcome) -> str:
        summary = outcome.summary or {}
        if summary.get("winner") is None:
            return "hmm"
        if summary.get("reason") == "timeout":
            return "timer"
        return "success"

    async def _show_outcome(
        self, ctx: GameContext, outcome: GameOutcome
    ) -> GameOutcome:
        view = await self.final_view(ctx, outcome)
        if view is not None:
            await ctx.update(view)
        return outcome

    async def final_view(
        self, ctx: GameContext, outcome: GameOutcome
    ) -> LayoutView | None:
        return await self._render_turn(
            ctx, outcome.description, self._outcome_emoji(outcome), finished=True
        )

    async def _render_turn(
        self,
        ctx: GameContext,
        lead: str,
        status_emoji: str,
        *,
        notice: str | None = None,
        finished: bool = False,
    ) -> LayoutView:
        if ctx.is_replay:
            # Replay is already on a worker. Keep the rebuild timeout cancellable.
            await asyncio.sleep(0)
            return self.render(
                ctx,
                lead=lead,
                status_emoji=status_emoji,
                notice=notice,
                finished=finished,
            )
        return await run_cpu(
            self.render,
            ctx,
            lead=lead,
            status_emoji=status_emoji,
            notice=notice,
            finished=finished,
        )

    async def _play_for_timed_out(self, ctx: GameContext, seat: int) -> str | None:
        """Untimed timeout: play a random legal move for ``seat``.

        Chess has no pass, and handing the turn over without a move would let
        the opponent move this seat's pieces. Asking the same seat again
        would make skip-on-timeout wait forever on an AFK player, so the
        turn is played for them instead and the game always moves on.
        The pick uses the seeded ``self.rng`` over a sorted list, so replay
        and resume choose the same move; the checkpoint row makes any
        mismatch a ``ReplayDivergence`` instead of a silently different game.
        """
        legal = sorted(self.board.legal_moves, key=lambda m: m.uci())
        if not legal:
            return None
        chosen = self.rng.choice(legal)
        san = self.board.san(chosen)
        self.board.push(chosen)
        await ctx.record_event("timeout_move", {"seat": seat, "move": chosen.uci()})
        color = "White" if seat == self.white_seat else "Black"
        return f"{color} ({self.players[seat].mention}) timed out; {san} was played for them."

    async def play(self, ctx: GameContext) -> GameOutcome:
        error_msg = None
        if (
            self.time_control_active
            and self.last_move_time is None
            and ctx.started_at is not None
        ):
            self.last_move_time = self._naive_utc(ctx.started_at)

        while True:
            outcome = self._outcome()
            if outcome is not None:
                return await self._show_outcome(ctx, outcome)

            seat = self.current
            if self.time_control_active and self.clocks[seat] <= 0:
                return await self._show_outcome(ctx, self._clock_loss_outcome(seat))

            timeout_consequence = (
                TimeoutConsequence.GAME_ENDS if self.time_control_active else None
            )
            budget = self.clocks[seat] if self.time_control_active else None

            async with ctx.turn_deadline(budget):
                while True:
                    lead = self._action_status(ctx, seat)
                    view = await self._render_turn(ctx, lead, "game", notice=error_msg)

                    # Replay consumes the logged answer directly. Only live routing
                    # needs the full UCI/SAN offer; both paths still parse the move.
                    sources = None
                    if not ctx.is_replay:
                        sources = {"move"}
                        for legal in self.board.legal_moves:
                            sources.add(legal.uci())
                            sources.add(self.board.san(legal))

                    move = await ctx.request_input(
                        view,
                        actor=seat,
                        sources=sources,
                        timeout_consequence=timeout_consequence,
                    )

                    if move.interrupt is Interrupt.TIMEOUT:
                        # A crashed bot arrives as a system timeout. The host's
                        # GAME_ENDS consequence never runs for that path, so a
                        # clock still has to lose here. Untimed, a move is
                        # played for the seat (see ``_play_for_timed_out``).
                        if self.time_control_active:
                            self.clocks[seat] = 0.0
                            return await self._show_outcome(
                                ctx, self._clock_loss_outcome(seat)
                            )
                        error_msg = await self._play_for_timed_out(ctx, seat)
                        break
                    if move.is_system:
                        break
                    self._credit_pauses(ctx, move)

                    if move.source == "move":
                        move_text = move.args.get("move", "")
                    else:
                        move_text = move.source

                    m = parse_user_move(self.board, move_text)
                    if m is not None:
                        before = len(self.board.move_stack)
                        self.apply_move(move)
                        if len(self.board.move_stack) == before:
                            if self.time_control_active and self.clocks[seat] <= 0:
                                return await self._show_outcome(
                                    ctx, self._clock_loss_outcome(seat)
                                )
                            error_msg = (
                                "Invalid or illegal move: "
                                f"'{_quoted_move(move_text)}'. Try again."
                            )
                            continue
                        # The host already logged this input. The extra
                        # checkpoint row stays: every stored chess log has
                        # one after each move, and replay/resume consume rows
                        # in order, so dropping it would break those logs.
                        await ctx.record_event(move.source, dict(move.args))
                        error_msg = None
                        break
                    error_msg = (
                        f"Invalid or illegal move: '{_quoted_move(move_text)}'. "
                        "Try again."
                    )
                    if self.time_control_active:
                        self._consume_thinking_time(move)
                        if self.clocks[seat] <= 0:
                            return await self._show_outcome(
                                ctx, self._clock_loss_outcome(seat)
                            )

    def _render_base(
        self,
        ctx: GameContext,
        *,
        title: str | None = None,
        status: str | None = None,
        status_emoji: str | None = None,
        lead: str | None = None,
        notice: str | None = None,
    ) -> tuple[LayoutView, Container]:
        view = LayoutView()

        image = _BoardImage(
            self.board.board_fen(promoted=False),
            self.board.peek().uci() if self.board.move_stack else None,
            self.board.king(self.board.turn) if self.board.is_check() else None,
        )
        filename = f"board_{len(self.board.move_stack)}.png"
        last_move = self._last_move_label()
        alt = f"Chess board after {last_move}" if last_move else "Chess board"
        if ctx.is_replay:
            view.files.append(DeferredViewFile(image, filename, alt))
        else:
            view.files.append(ViewFile(image(), filename, alt))

        container = game_container(
            ctx, lead=lead or status or title, prefix_emoji=status_emoji or "game"
        )
        if notice:
            add_body(container, f"{ctx.emoji.get('error', base=True)} {notice}")
        details = []
        if self._variant() != VARIANT_STANDARD:
            details.append(self._ruleset_label())
        if last_move:
            details.append(f"Last move: `{last_move}`")
        if details:
            add_meta(container, " · ".join(details))
        if self.time_control_active:
            add_meta(
                container,
                f"{ctx.emoji.get('timer', base=True)} Clocks: {self._format_clocks()}",
            )
        if isinstance(self.board, chess.variant.CrazyhouseBoard):
            white_pocket = _pocket_text(self.board.pockets[chess.WHITE])
            black_pocket = _pocket_text(self.board.pockets[chess.BLACK])
            add_meta(
                container,
                f"{ctx.emoji.get('game', base=True)} Pockets: White `{white_pocket}` · Black `{black_pocket}`",
            )
        if isinstance(self.board, chess.variant.ThreeCheckBoard):
            add_meta(
                container,
                (
                    f"{ctx.emoji.get('explosion', base=True)} Checks left: "
                    f"White {self.board.remaining_checks[chess.WHITE]} · "
                    f"Black {self.board.remaining_checks[chess.BLACK]}"
                ),
            )

        gallery = MediaGallery()
        gallery.add_item(
            MediaGalleryItem(media_url=f"attachment://{filename}", description=alt)
        )
        container.set_gallery(gallery)

        return view, container

    def render(
        self,
        ctx: GameContext,
        *,
        lead: str | None = None,
        prefix_emoji: str | None = None,
        title: str | None = None,
        status: str | None = None,
        status_emoji: str | None = None,
        notice: str | None = None,
        finished: bool = False,
    ) -> LayoutView:
        view, container = self._render_base(
            ctx,
            title=title,
            status=status,
            status_emoji=status_emoji or prefix_emoji,
            lead=lead,
            notice=notice,
        )
        if not finished and not ctx.is_replay:
            hint = "`/chess move` · SAN `Nf3` or UCI `g1f3`"
            if isinstance(self.board, chess.variant.CrazyhouseBoard):
                hint += " · Piece drops like `N@f3`"
            add_meta(container, hint)
        view.add_container(container)
        return view

    async def bot_move(self, request: BotRequest) -> Move:
        await asyncio.sleep(0.5)
        legal = list(self.board.legal_moves)

        if request.difficulty == "capture-priority":
            captures = [m for m in legal if self.board.is_capture(m)]
            if captures:
                chosen = self.bot_rng.choice(captures)
            else:
                chosen = self.bot_rng.choice(legal)
        else:
            chosen = self.bot_rng.choice(legal)

        return Move(actor_seat=request.seat, source=chosen.uci(), args={})
