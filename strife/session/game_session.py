from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from strife.config.text import TextConfig
from strife.engine.game import Game
from strife.engine.log import PAUSE_SOURCE, LogEntryKind
from strife.engine.match_log import MatchLog
from strife.engine.pauses import pause_args
from strife.engine.players import GameOutcome, Move, Player
from strife.engine.requests import TimeoutConsequence
from strife.persistence.repositories import (
    FinishedMatch,
    LiveMatchStart,
    MatchNotLive,
    MoveConflict,
)
from strife.presentation.message import ViewSurface
from strife.session.context import LiveContext
from strife.session.input import SessionInputMixin
from strife.session.io import SessionIOMixin
from strife.session.lifecycle import SessionLifecycleMixin
from strife.session.types import (
    BOT_MOVE_TIMEOUT_SECONDS,
    BOT_TIMEOUT_RUN_LIMIT,
    QUERY_TIMEOUT_SECONDS,
    PendingInput,
    guard_bot_move,
    log,
)
from strife.session.writer import MoveWriter

__all__ = [
    "BOT_MOVE_TIMEOUT_SECONDS",
    "QUERY_TIMEOUT_SECONDS",
    "GameSession",
    "MatchFinalizer",
    "PendingInput",
]


class MatchFinalizer(Protocol):
    async def finish(
        self, finished: FinishedMatch, outcome: GameOutcome
    ) -> tuple[int, str]: ...

    async def start_live(self, record: LiveMatchStart) -> tuple[int, str]: ...

    async def append_moves(self, match_id: int, moves: list[Move]) -> None: ...

    def defer_finish(
        self,
        finished: FinishedMatch,
        outcome: GameOutcome,
        *,
        on_saved: Callable[[tuple[int, str]], Awaitable[None]] | None = None,
    ) -> bool: ...

    async def set_board_message(self, match_id: int, message_id: int) -> None: ...

    async def set_header_message(self, match_id: int, message_id: int) -> None: ...

    def notify_match_end(
        self,
        thread_id: int,
        match_id: int,
        outcome: GameOutcome,
        players: list[Player],
    ) -> None: ...

    async def session_complete(self, session: GameSession) -> None: ...


class GameSession(SessionInputMixin, SessionIOMixin, SessionLifecycleMixin):
    def __init__(
        self,
        *,
        thread_id: int,
        guild_id: int,
        game: Game,
        players: list[Player],
        settings: dict,
        seed: int,
        surface: ViewSurface,
        text: TextConfig,
        finalizer: MatchFinalizer,
        game_key: str,
        header_surface: ViewSurface | None = None,
        turn_timeout_seconds: int = 90,
        turn_timeout_max_strikes: int = 3,
        turn_timeout_consequence: TimeoutConsequence = TimeoutConsequence.ABANDON,
    ) -> None:
        self.id = thread_id
        self.thread_id = thread_id
        self.guild_id = guild_id
        self.game = game
        self.players = players
        self.settings = settings
        self.seed = seed
        self.surface = surface
        self.header_surface = header_surface
        self.text = text
        self.turn_timeout_seconds = turn_timeout_seconds
        self.turn_timeout_max_strikes = turn_timeout_max_strikes
        self.turn_timeout_consequence = turn_timeout_consequence
        self._host_rng = random.Random()
        self._finalizer = finalizer
        self.game_key = game_key
        guard_bot_move(game)
        self.ctx = LiveContext(self)
        self.lock = asyncio.Lock()
        self.pending: dict[int, PendingInput] = {}
        # Select choices from a DM/query sent before the next request_input(s)
        # creates ``pending``. Bound onto that seat's pending input, then dropped.
        self._staged_selects: dict[int, dict] = {}
        self.log = MatchLog(on_append=self._on_log_append)
        now = time.monotonic()
        self.last_move_at = now
        self.last_progress_at = now
        # A run of failed bot moves. A real move clears both. The count
        # stops a tight loop; the stamp is what the hang watchdog measures
        # when the run is slower than that.
        self._bot_stall_since: float | None = None
        self._bot_timeout_run = 0
        self.task: asyncio.Task | None = None
        self._started_at = datetime.now(UTC)
        self._match_id: int | None = None
        self._match_code: str | None = None
        self._bot = None
        self._finalized = False
        self._ending = False
        self._pausing = False
        self._writer_failed = False
        self._resuming = False
        self._timeout_warned: dict[int, float] = {}
        self._timeout_inflight: set[int] = set()
        self._timeout_generation: dict[int, int] = {}
        self.lobby_surface = None
        self.lobby_private = False
        self.lobby_creator_id: int | None = None
        self.lobby_channel_id: int | None = None
        self.lobby_message_id: int | None = None
        self._dm_failure_notified: set[int] = set()
        self._last_interaction: dict[int, Any] = {}
        # DM message ids per user. A newer DM retires the previous one.
        self._private_messages: dict[int, set[int]] = {}
        self._latest_private_message: dict[int, int] = {}
        # Seats that forfeited or timed out of a still-running match.
        self._removed_seats: set[int] = set()
        self.timeout_strikes: dict[int, int] = {}
        self.taken_over: set[int] = set()
        self._phase_timeout_index: int | None = None
        self._move_writer: MoveWriter | None = None
        self._board_message_saved = False
        self._header_refreshing = False
        self._header_dirty = False
        self.game_version: str | None = None

    @property
    def started_at(self) -> datetime:
        return self._started_at

    @property
    def recorded_moves(self) -> list[Move]:
        return self.log.entries

    def mark_progress(self) -> None:
        self.last_progress_at = time.monotonic()

    def credit_outage(self, down: float, up: float) -> None:
        """Hand back clock time lost while the gateway was down from ``down`` to ``up``.

        Each clock is paused for the part of the outage it was running: one
        started at ``t`` gets ``up - max(t, down)``. A deadline that had
        already passed before ``down`` gets nothing. Synchronous, so the
        scheduler never sees a half-credited session.

        The outage is also logged as a system ``outage`` row (wall-clock UTC)
        so games that time turns from ``Move.created_at`` can give the same
        time back, identically on catch-up and replay.
        """

        def lost(since: float) -> float:
            return max(0.0, up - max(since, down))

        self.last_move_at += lost(self.last_move_at)
        self.last_progress_at += lost(self.last_progress_at)
        if self._bot_stall_since is not None:
            self._bot_stall_since += lost(self._bot_stall_since)
        for pending in self.pending.values():
            if pending.deadline_at is None or pending.deadline_at <= down:
                continue
            armed = pending.armed_at if pending.armed_at is not None else down
            pending.deadline_at += lost(armed)
        self.ctx._credit_outage(down, up)
        if self._move_writer is None:
            # Not started: no clock has run, and the row would not be stored.
            return
        mono, wall = time.monotonic(), datetime.now(UTC)

        def at(moment: float) -> datetime:
            return wall - timedelta(seconds=mono - moment)

        # A host row is not a move; keep the turn clock where the credit put it.
        last_move_at = self.last_move_at
        self.log.system(PAUSE_SOURCE, pause_args(at(down), at(up)))
        self.last_move_at = last_move_at

    async def _wait_for_gateway(self) -> bool:
        """Wait out a gateway outage on this match's shard. True if there was one."""
        lifecycle = getattr(self._bot, "lifecycle", None) if self._bot else None
        if lifecycle is None or not lifecycle.gateway_down(self.guild_id):
            return False
        await lifecycle.wait_gateway_up(self.guild_id)
        return True

    def note_bot_timeout(self) -> bool:
        """Count one failed bot move. Caller holds ``self.lock``.

        Returns True when the run should end the match now. A real move
        clears it from ``_on_log_append``. One timeout is still just that
        turn. A human who can still act keeps the match going; the hang
        watchdog abandons a slower run once it outlasts ``play_hang_seconds``.
        """
        if self._bot_stall_since is None:
            self._bot_stall_since = time.monotonic()
        self._bot_timeout_run += 1
        if self._bot_timeout_run < BOT_TIMEOUT_RUN_LIMIT:
            return False
        return not any(not self.players[seat].is_bot for seat in self.pending)

    def _on_log_append(self, move: Move) -> None:
        self.last_move_at = time.monotonic()
        # A seat actually acted. System timeouts must not look like progress.
        if move.is_game and move.actor_seat is not None:
            self._bot_stall_since = None
            self._bot_timeout_run = 0
        if self._move_writer is not None:
            self._move_writer.submit(move)

    def _owner_ids(self) -> frozenset[int]:
        settings = (
            getattr(self._bot, "settings", None) if self._bot is not None else None
        )
        if settings is None:
            return frozenset()
        return frozenset(getattr(settings, "owner_ids", ()) or ())

    def _start_writer(self) -> None:
        match_id = self._match_id
        assert match_id is not None
        self._move_writer = MoveWriter(
            self._finalizer.append_moves,
            match_id,
            on_fatal=self._on_writer_fatal,
        )
        self._move_writer.start()

    async def _on_writer_fatal(self, exc: BaseException) -> None:
        """Moves can no longer be stored; stop play without the normal finish().

        ``MatchNotLive`` / ``MoveConflict``: another process finished or owns
        the row, so it is left alone. Any other permanent failure (a move the
        database refuses) would leave the row ``live`` with no owner, so it is
        closed as abandoned at the last stored move.
        """
        writer = self._move_writer
        failed_from = writer.failed_from if writer is not None else None
        log.error(
            "Live match %s lost move persistence (%s); stopping without finish",
            self._match_id,
            exc,
        )
        if isinstance(exc, MoveConflict):
            log.error(
                "Stored log diverged for live match %s at turn %s",
                self._match_id,
                exc.turn_index,
            )
        self._move_writer = None
        async with self.lock:
            if self._finalized or self._ending or self._writer_failed:
                return
            self._writer_failed = True
            self._ending = True
        try:
            task = self.task
            current = asyncio.current_task()
            if task is not None and not task.done() and task is not current:
                task.cancel()
                await asyncio.wait({task}, timeout=10.0)
            if not isinstance(exc, (MatchNotLive, MoveConflict)):
                await self._abandon_unwritable(failed_from)
            await self._notify_thread(self.text.get("match.interrupted"))
        finally:
            try:
                await self._finalizer.session_complete(self)
            except Exception:  # noqa: BLE001
                log.exception(
                    "Failed to release occupancy after writer failure (thread %s)",
                    self.thread_id,
                )

    async def _abandon_unwritable(self, failed_from: int | None) -> None:
        """Close a row whose live writer failed for good as ``abandoned``.

        Only a ``game_end`` row is written, at the first turn that never got
        stored, so the refused move is not sent again and the stored log stays
        gap-free and replayable.
        """
        if self._match_id is None or failed_from is None:
            return
        stored = [m for m in self.log.entries if m.turn_index < failed_from]
        end = Move(
            actor_seat=None,
            source="game_end",
            args={"reason": "error", "cancelled": True},
            kind=LogEntryKind.SYSTEM,
            turn_index=failed_from,
            created_at=datetime.now(UTC),
        )
        outcome = GameOutcome(
            results={},
            summary={"reason": "error"},
            description=self.text.get("match.interrupted"),
            player_descriptions={player.seat: "Abandoned" for player in self.players},
        )
        try:
            finished = self._finished_record(
                outcome, status="abandoned", moves=[end], played=stored
            )
            saved = await self._finish_with_retry(finished, outcome)
        except Exception:  # noqa: BLE001
            log.exception(
                "Failed to close live match %s after its writer failed", self._match_id
            )
            return
        if saved is None:
            log.error(
                "Live match %s stays live after its writer failed; "
                "the next boot resumes it",
                self._match_id,
            )

    async def _stop_writer(self) -> None:
        writer = self._move_writer
        self._move_writer = None
        if writer is None:
            return
        try:
            await writer.stop()
        except Exception:  # noqa: BLE001
            log.exception("Failed to flush move writer for thread %s", self.thread_id)

    async def start(self, *, resume: bool = False) -> None:
        self._start_writer()
        if resume:
            self._resuming = True
            self._board_message_saved = self.surface.message is not None
            self.ctx.begin_catchup(list(self.log.entries))
        self.task = asyncio.create_task(self._run())
        if resume:
            # The match is running now; a lost notice must not undo that.
            try:
                await self._notify_thread(self.text.get("match.session_resumed"))
            except Exception:  # noqa: BLE001
                log.exception(
                    "Failed to post resume notice in thread %s", self.thread_id
                )

    async def discard(self) -> None:
        """Stop a session that never properly started, writing nothing more.

        Used when a resume fails after the session may have been started:
        the caller then marks the row itself. ``_pausing`` makes ``_run``
        return without finalizing.
        """
        async with self.lock:
            if self._finalized:
                return
            self._pausing = True
        task = self.task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
            await asyncio.wait({task}, timeout=10.0)
        await self._stop_writer()

    async def _run(self) -> None:
        from strife.presentation.emoji_context import bind_emoji, reset_emoji

        token = bind_emoji(self.surface.compiler.emoji)
        try:
            try:
                outcome = await self.game.play(self.ctx)
                await self._finalize(outcome, status="completed")
            except asyncio.CancelledError:
                if self._pausing:
                    return
                if not self._finalized and not self._ending:
                    self.log.system(
                        "game_end",
                        {"reason": "cancelled", "cancelled": True},
                    )
                    await self._finalize(
                        GameOutcome(
                            results={},
                            summary={"reason": "cancelled"},
                            description=self.text.get(
                                "match.session_cancelled_description"
                            ),
                            player_descriptions={
                                player.seat: "Abandoned" for player in self.players
                            },
                        ),
                        status="abandoned",
                    )
                return
            except Exception:  # noqa: BLE001
                catching_up = self._resuming and self.ctx._catching_up
                if catching_up:
                    log.exception(
                        "Catch-up failed for session %s",
                        self.id,
                        extra={"match_id": self.id},
                    )
                    await self._notify_thread(self.text.get("match.interrupted"))
                    if not self._finalized and not self._ending:
                        self.log.system(
                            "game_end",
                            {"reason": "interrupted", "cancelled": True},
                        )
                        await self._finalize(
                            GameOutcome(
                                results={},
                                summary={"reason": "interrupted"},
                                description=self.text.get("match.interrupted"),
                                player_descriptions={
                                    player.seat: "Abandoned" for player in self.players
                                },
                            ),
                            status="abandoned",
                        )
                    return
                log.exception("Game session crashed", extra={"match_id": self.id})
                await self._notify_thread(self.text.get("match.session_crashed"))
                if not self._finalized and not self._ending:
                    async with self.lock:
                        self.log.system(
                            "game_end",
                            {"reason": "error", "cancelled": True},
                        )
                    await self._finalize(
                        GameOutcome(
                            results={},
                            summary={"error": True},
                            description=self.text.get(
                                "match.session_crashed_description"
                            ),
                            player_descriptions={
                                player.seat: "Abandoned" for player in self.players
                            },
                        ),
                        status="abandoned",
                    )
        finally:
            reset_emoji(token)
