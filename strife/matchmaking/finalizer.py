from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from strife.logging import get_logger
from strife.matchmaking.registries import SessionRegistries
from strife.persistence.pool import is_retryable_db_failure
from strife.persistence.repositories import (
    FinishedMatch,
    GuildRepository,
    LiveMatchStart,
    MatchRepository,
    UserRepository,
)
from strife.session import GameSession

log = get_logger("matchmaking.finalizer")

# A final save that outlasted the session's own retry window is retried here
# until the database is back: backoff from 5s doubling to a minute.
_PENDING_SAVE_FIRST_DELAY_SECONDS = 5.0
_PENDING_SAVE_MAX_DELAY_SECONDS = 60.0
# Shutdown makes one last attempt at each pending save, bounded by this.
_PENDING_SAVE_SHUTDOWN_SECONDS = 5.0

SavedCallback = Callable[[tuple[int, str]], Awaitable[None]]


class InstanceLockNotHeld(ConnectionError):
    """The single-instance lock is lost for now; another process may own the rows.

    A ``ConnectionError``, so the final-save retries wait it out like an outage.
    """


@dataclass
class _PendingSave:
    finished: FinishedMatch
    outcome: object
    on_saved: SavedCallback | None
    task: asyncio.Task | None = None


class SessionFinalizer:
    def __init__(
        self,
        *,
        registries: SessionRegistries,
        matches: MatchRepository,
        users: UserRepository,
        guilds: GuildRepository,
        lifecycle=None,
        may_write: Callable[[], bool] | None = None,
    ) -> None:
        self.registries = registries
        self.matches = matches
        self.users = users
        self.guilds = guilds
        self.lifecycle = lifecycle
        # False while this process must not write (single-instance lock not held).
        self._may_write = may_write or (lambda: True)
        self._pending: dict[int, _PendingSave] = {}
        self._closed = False

    async def finish(self, finished: FinishedMatch, outcome) -> tuple[int, str]:
        # finish() only checks that the row is still live, and a match another
        # process resumed is live too: write only while the lock is ours.
        if not self._may_write():
            raise InstanceLockNotHeld("the single-instance lock is not held")
        return await self.matches.finish(finished)

    def defer_finish(
        self,
        finished: FinishedMatch,
        outcome,
        *,
        on_saved: SavedCallback | None = None,
    ) -> bool:
        """Keep retrying a final save in the background until the database is back.

        *finished* carries the whole log, so the moves the live writer could
        not store land with the result. False when this process is shutting
        down or the match already has a pending save.
        """
        match_id = finished.match_id
        if self._closed or match_id is None or match_id in self._pending:
            return False
        pending = _PendingSave(finished, outcome, on_saved)
        pending.task = asyncio.create_task(
            self._retry_pending(match_id, pending),
            name=f"strife-final-save-{match_id}",
        )
        self._pending[match_id] = pending
        return True

    def has_pending_save(self, match_id: int) -> bool:
        """True while *match_id* finished here and its result waits for the database."""
        return match_id in self._pending

    async def _retry_pending(self, match_id: int, pending: _PendingSave) -> None:
        delay = _PENDING_SAVE_FIRST_DELAY_SECONDS
        attempt = 0
        try:
            while True:
                await asyncio.sleep(delay)
                delay = min(delay * 2, _PENDING_SAVE_MAX_DELAY_SECONDS)
                attempt += 1
                if await self._attempt(match_id, pending, attempt):
                    return
        finally:
            if self._pending.get(match_id) is pending:
                del self._pending[match_id]

    async def _attempt(
        self, match_id: int, pending: _PendingSave, attempt: int
    ) -> bool:
        """One try at a pending save. True when it is settled (saved or hopeless)."""
        try:
            saved = await self.finish(pending.finished, pending.outcome)
        except Exception as exc:
            if is_retryable_db_failure(exc):
                log.warning(
                    "Final save of match %s still failing (attempt %s): %r",
                    match_id,
                    attempt,
                    exc,
                )
                return False
            # finish() refuses a row that is no longer live, so this is also
            # where a save that was overtaken by something else ends.
            log.error(
                "Final save of match %s failed for good (attempt %s); dropping it",
                match_id,
                attempt,
                exc_info=exc,
            )
            return True
        log.warning(
            "Saved match %s after the database came back (attempt %s)",
            match_id,
            attempt,
        )
        if pending.on_saved is not None:
            try:
                await pending.on_saved(saved)
            except Exception:
                log.exception(
                    "Failed to announce the saved result of match %s", match_id
                )
        return True

    async def close(self) -> None:
        """Stop retrying; make one last bounded attempt at each pending save."""
        self._closed = True
        pending = list(self._pending.items())
        self._pending.clear()
        if not pending:
            return
        tasks = [p.task for _, p in pending if p.task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        attempts = [
            asyncio.ensure_future(self._attempt(match_id, p, 0))
            for match_id, p in pending
        ]
        _done, late = await asyncio.wait(attempts, timeout=_PENDING_SAVE_SHUTDOWN_SECONDS)
        for task in late:
            task.cancel()
        settled = await asyncio.gather(*attempts, return_exceptions=True)
        lost = [match_id for (match_id, _), ok in zip(pending, settled) if ok is not True]
        if lost:
            log.error(
                "Shutting down with unsaved results for finished match(es) %s; "
                "the next boot resumes them from their last stored move",
                ", ".join(str(m) for m in lost),
            )

    def abort(self) -> None:
        """Drop pending saves without writing: another process owns the database."""
        self._closed = True
        pending, self._pending = self._pending, {}
        for p in pending.values():
            if p.task is not None:
                p.task.cancel()
        if pending:
            log.error(
                "Dropped unsaved results for finished match(es) %s",
                ", ".join(str(m) for m in pending),
            )

    async def start_live(self, record: LiveMatchStart) -> tuple[int, str]:
        return await self.matches.start_live(record)

    async def append_moves(self, match_id: int, moves) -> None:
        await self.matches.append_moves(match_id, moves)

    async def set_board_message(self, match_id: int, message_id: int) -> None:
        await self.matches.set_board_message(match_id, message_id)

    async def set_header_message(self, match_id: int, message_id: int) -> None:
        await self.matches.set_header_message(match_id, message_id)

    def notify_match_end(self, thread_id: int, match_id: int, outcome, players) -> None:
        if self.lifecycle is not None:
            self.lifecycle.register_session_end(thread_id, match_id, outcome, players)

    async def session_complete(self, session: GameSession) -> None:
        await self.registries.drop_game(session.thread_id)
        for player in session.players:
            if player.user_id:
                await self.registries.release_user(
                    player.user_id, thread_id=session.thread_id
                )
