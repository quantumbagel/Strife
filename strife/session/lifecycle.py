from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import discord

from strife.engine.log import LogEntryKind
from strife.engine.outcomes import forfeit_outcome
from strife.engine.players import GameOutcome, Result
from strife.lifecycle.results import build_results_view
from strife.persistence.pool import is_retryable_db_failure
from strife.persistence.repositories import FinishedMatch, MatchPlayer
from strife.session.header import build_game_thread_header_view
from strife.session.types import log

_PAUSE_TASK_TIMEOUT_SECONDS = 10.0
# Final save: a routine Postgres restart takes a few seconds to about half a
# minute, so connection-type failures are retried for a minute (backoff
# 0.5s doubling to 8s) before giving up. Players stay seated meanwhile.
_FINAL_SAVE_RETRY_SECONDS = 60.0
_FINAL_SAVE_FIRST_DELAY_SECONDS = 0.5
_FINAL_SAVE_MAX_DELAY_SECONDS = 8.0
# _finish_with_retry: the database is still away after the window, and the
# finalizer keeps the result to save once it is back.
_SAVE_PENDING = object()


class SessionLifecycleMixin:
    async def cancel(self, reason: str, forfeiter_seat: int | None = None) -> bool:
        """End the match now. False when it was already ending, finished or pausing.

        If the caller is cancelled (shutdown) before ``_finalize`` has claimed
        the match, the end is turned into a pause instead: ``_run`` already
        returned without finalizing because ``_ending`` was set, and ``pause``
        refuses an ending match, so nothing else would store the log. Once
        ``_finalize`` has claimed it, ``_finalize`` handles the cancellation
        (the result is handed to the finalizer for its last attempt).
        """
        async with self.lock:
            if self._finalized or self._ending or self._pausing:
                return False
            self._ending = True
        try:
            await self._end_match(reason, forfeiter_seat)
        except asyncio.CancelledError:
            await self._abort_end()
            raise
        return True

    async def _abort_end(self) -> None:
        """A cancelled ``cancel()``: pause the match unless ``_finalize`` claimed it."""
        async with self.lock:
            if self._finalized or self._pausing or self._writer_failed:
                return
            # Atomically with the flag flip, so a game task still unwinding
            # sees ``_pausing`` and returns without finalizing.
            self._ending = False
            self._pausing = True
        log.warning(
            "Ending of the match in thread %s was cancelled before its result "
            "was saved; pausing it so the next boot resumes it",
            self.thread_id,
        )
        await self._stop_for_pause()

    async def _end_match(self, reason: str, forfeiter_seat: int | None) -> None:
        task = self.task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
            await asyncio.wait({task}, timeout=10.0)
        end_status = "abandoned"
        if forfeiter_seat is not None:
            # Quitters are only in the log while play() is blocked, so the
            # game still counts them as active until those rows are applied.
            self.ctx._sync(None)
            removed = set(self._removed_seats)
            others = {player.seat for player in self.players} - {forfeiter_seat}
            # active_seats() may be only the current turn. Someone is the last
            # player when everyone else has already been removed.
            last_standing = bool(others) and others <= removed
            outcome = self.game.forfeit_end_outcome(forfeiter_seat, reason)
            if last_standing and outcome.results.get(forfeiter_seat) != Result.WIN:
                outcome = forfeit_outcome(
                    self.players,
                    forfeiter_seat,
                    alive_seats={forfeiter_seat},
                    reason=reason,
                    must_end=True,
                    last_standing=True,
                )
                assert outcome is not None
            if last_standing:
                end_status = "completed"
        elif reason == "restart":
            await self._notify_thread(self.text.get("match.session_restarted"))
            outcome = GameOutcome(
                results={},
                summary={"reason": reason},
                description=self.text.get("match.session_restarted_description"),
                player_descriptions={
                    player.seat: "Abandoned (bot restart)" for player in self.players
                },
            )
        elif reason == "stalled":
            await self._notify_thread(self.text.get("match.session_stalled"))
            outcome = GameOutcome(
                results={},
                summary={"reason": reason},
                description=self.text.get("match.session_stalled_description"),
                player_descriptions={
                    player.seat: "Abandoned" for player in self.players
                },
            )
        else:
            outcome = GameOutcome(
                results={},
                summary={"reason": reason},
                description=reason.capitalize(),
                player_descriptions={
                    player.seat: "Abandoned" for player in self.players
                },
            )

        # The game_end row is logged by _finalize under the same lock that
        # claims the match, so a cancellation before that leaves no end row.
        await self._finalize(
            outcome,
            status=end_status,
            end_row={"reason": reason, "cancelled": True},
        )

    async def pause(self) -> bool:
        """Stop play without ending the match so the next boot can resume it."""
        async with self.lock:
            if self._finalized or self._ending or self._pausing:
                return False
            self._pausing = True
        await self._stop_for_pause()
        return True

    async def _stop_for_pause(self) -> None:
        """Stop the game task and store the whole log. Caller set ``_pausing``."""
        task = self.task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
            done, _pending = await asyncio.wait(
                {task}, timeout=_PAUSE_TASK_TIMEOUT_SECONDS
            )
            if not done:
                log.warning(
                    "Session task did not finish within %s seconds on pause "
                    "(thread %s); continuing",
                    _PAUSE_TASK_TIMEOUT_SECONDS,
                    self.thread_id,
                )
        await self._stop_writer()
        match_id = self._match_id
        if match_id is not None:
            try:
                await self._finalizer.append_moves(match_id, list(self.log.entries))
            except Exception:  # noqa: BLE001
                log.exception(
                    "Failed to re-append in-memory log for thread %s on pause",
                    self.thread_id,
                )
        try:
            await self._notify_thread(self.text.get("match.session_paused"))
        except Exception:  # noqa: BLE001
            log.exception("Failed to post pause notice in thread %s", self.thread_id)

    async def _finish_with_retry(
        self, finished: FinishedMatch, outcome: GameOutcome
    ) -> tuple[int, str] | object | None:
        """Save the result, riding out a short database outage.

        Failures ``is_retryable_db_failure`` accepts are retried with backoff
        for ``_FINAL_SAVE_RETRY_SECONDS``; anything else gives up at once.
        A longer outage hands the result to the finalizer, which keeps trying
        after the players are released, and returns ``_SAVE_PENDING``.
        Returns None when the result could not be saved.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _FINAL_SAVE_RETRY_SECONDS
        delay = _FINAL_SAVE_FIRST_DELAY_SECONDS
        attempt = 0
        try:
            while True:
                attempt += 1
                try:
                    return await self._finalizer.finish(finished, outcome)
                except Exception as exc:  # noqa: BLE001
                    remaining = deadline - loop.time()
                    retryable = is_retryable_db_failure(exc)
                    if (
                        retryable
                        and remaining <= 0
                        and self._defer_final_save(finished, outcome)
                    ):
                        log.warning(
                            "Failed to persist match for thread %s (attempt %s): %r; "
                            "saving it in the background once the database is back",
                            self.thread_id,
                            attempt,
                            exc,
                        )
                        return _SAVE_PENDING
                    if not retryable or remaining <= 0:
                        log.exception(
                            "Failed to persist match for thread %s (attempt %s); "
                            "giving up",
                            self.thread_id,
                            attempt,
                        )
                        return None
                    wait = min(delay, remaining)
                    log.warning(
                        "Failed to persist match for thread %s (attempt %s): %r; "
                        "retrying in %.1fs",
                        self.thread_id,
                        attempt,
                        exc,
                        wait,
                    )
                    await asyncio.sleep(wait)
                    delay = min(delay * 2, _FINAL_SAVE_MAX_DELAY_SECONDS)
        except asyncio.CancelledError:
            # Shutdown cut the window short: the finalizer makes the last attempt.
            self._defer_final_save(finished, outcome)
            raise

    def _defer_final_save(self, finished: FinishedMatch, outcome: GameOutcome) -> bool:
        try:
            return self._finalizer.defer_finish(
                finished, outcome, on_saved=self._announce_late_save
            )
        except Exception:  # noqa: BLE001
            log.exception(
                "Failed to keep the result of thread %s for a later save",
                self.thread_id,
            )
            return False

    async def _announce_late_save(self, saved: tuple[int, str]) -> None:
        await self._notify_thread(self.text.get("match.save_recovered"))

    def _finished_record(
        self,
        outcome: GameOutcome,
        *,
        status: str,
        moves: list,
        played: list | None = None,
    ) -> FinishedMatch:
        """The final row for this match. ``played`` (default ``moves``) counts turns."""
        counted = moves if played is None else played
        return FinishedMatch(
            code=self._match_code,
            game_key=self.game_key,
            guild_id=self.guild_id,
            thread_id=self.thread_id,
            seed=self.seed,
            settings=self.settings,
            status=status,
            outcome={
                "summary": outcome.summary,
                "description": outcome.description,
                "player_descriptions": {
                    str(k): v for k, v in outcome.player_descriptions.items()
                }
                if outcome.player_descriptions
                else {},
            },
            total_turns=sum(
                1
                for m in counted
                if m.kind == LogEntryKind.GAME and m.actor_seat is not None
            ),
            started_at=self._started_at,
            ended_at=datetime.now(UTC),
            match_id=self._match_id,
            game_version=self.game_version,
            board_message_id=self.surface.message_id,
            header_message_id=(
                self.header_surface.message_id
                if self.header_surface is not None
                else None
            ),
            lobby_channel_id=self.lobby_channel_id,
            lobby_message_id=self.lobby_message_id,
            turn_timeout_seconds=self.turn_timeout_seconds,
            turn_timeout_max_strikes=self.turn_timeout_max_strikes,
            turn_timeout_consequence=self.turn_timeout_consequence.value,
            lobby_private=self.lobby_private,
            lobby_creator_id=self.lobby_creator_id,
            players=[
                MatchPlayer(
                    seat_index=p.seat,
                    user_id=p.user_id,
                    is_bot=p.is_bot and p.seat not in self.taken_over,
                    bot_difficulty=p.bot_difficulty,
                    display_name=p.display_name,
                    role_key=self.game.players[p.seat].role_key,
                    # A bot finished an AFK player's seat; its result isn't theirs.
                    result=(
                        Result.LOSS
                        if p.seat in self.taken_over and outcome.results.get(p.seat)
                        else outcome.results.get(p.seat)
                    ),
                )
                for p in self.players
            ],
            moves=moves,
        )

    async def _finalize(
        self,
        outcome: GameOutcome,
        *,
        status: str,
        end_row: dict | None = None,
    ) -> None:
        async with self.lock:
            if self._finalized or self._writer_failed:
                return
            self._ending = True
            self._finalized = True
            if end_row is not None:
                self.log.system("game_end", end_row)
            moves = list(self.recorded_moves)
        match_id = 0
        persist_ok = False
        released = False
        try:
            for seat, value in outcome.results.items():
                try:
                    Result(value)
                except ValueError, TypeError:
                    log.error(
                        "Invalid GameOutcome result %r for seat %s (thread %s)",
                        value,
                        seat,
                        self.thread_id,
                    )
            finished = self._finished_record(outcome, status=status, moves=moves)

            try:
                await self._stop_writer()
            except asyncio.CancelledError:
                # Shutdown before the save started: *finished* carries the
                # whole log, so the finalizer's last attempt stores it all.
                self._defer_final_save(finished, outcome)
                raise
            except Exception:  # noqa: BLE001
                log.exception("Failed to flush moves for thread %s", self.thread_id)
            match_id, code = 0, self._match_code or ""
            saved = await self._finish_with_retry(finished, outcome)
            if isinstance(saved, tuple):
                match_id, code = saved
                persist_ok = True
            elif saved is _SAVE_PENDING:
                await self._notify_thread(self.text.get("match.save_pending"))
            else:
                await self._notify_thread(self.text.get("match.save_failed"))
            # Rematch offers snapshot the code for subsequent result-card edits.
            self._match_id = match_id
            self._match_code = code
            if persist_ok and not self._guild_gone:
                try:
                    self._finalizer.notify_match_end(
                        self.thread_id, match_id, outcome, self.players
                    )
                except Exception:  # noqa: BLE001
                    log.exception(
                        "Failed to register rematch offer for thread %s", self.thread_id
                    )

            await self._finalizer.session_complete(self)
            released = True
            if self._guild_gone:
                return

            try:
                final = await asyncio.wait_for(
                    self.game.final_view(self.ctx, outcome),
                    timeout=5.0,
                )
                if final is not None:
                    await self._update_surface(final)
                else:
                    await self.surface.disable_all()
            except Exception:  # noqa: BLE001
                log.exception("Failed to update game surface on finalize")

            if self.header_surface is not None:
                try:
                    finished_view = build_game_thread_header_view(
                        players=self.players,
                        text=self.text,
                        emoji=self.header_surface.compiler.emoji,
                        finished=True,
                        owner_ids=self._owner_ids(),
                    )
                    await self.header_surface.update(finished_view)
                except Exception:  # noqa: BLE001
                    log.exception(
                        "Failed to update game thread header message to finished"
                    )

            try:
                results_view = build_results_view(
                    game_name=self.game.metadata.name,
                    game_key=self.game_key,
                    outcome=outcome,
                    players=self.players,
                    thread_id=self.thread_id,
                    match_id=match_id,
                    match_code=code,
                    text=self.text,
                    emoji=self.surface.compiler.emoji,
                    rematch_expires_at=getattr(self, "rematch_expires_at", None),
                    rematch_disabled=not persist_ok,
                    replay_disabled=not persist_ok,
                    match_status=status,
                    removed_seats=frozenset(getattr(self, "_removed_seats", ())),
                    taken_over_seats=frozenset(self.taken_over),
                    role_keys={
                        p.seat: self.game.players[p.seat].role_key for p in self.players
                    },
                )
                if hasattr(self, "lobby_surface") and self.lobby_surface is not None:
                    await self.lobby_surface.update(results_view)
            except Exception:  # noqa: BLE001
                log.exception("Failed to update results view on finalize")

            if persist_ok and self._bot:
                thread = self._bot.get_channel(self.thread_id)
                if not thread:
                    try:
                        thread = await self._bot.fetch_channel(self.thread_id)
                    except Exception:  # noqa: BLE001, S110
                        pass
                if isinstance(thread, discord.Thread):
                    try:
                        await thread.edit(locked=True)
                    except Exception:  # noqa: BLE001
                        log.exception("Failed to lock game thread %s", self.thread_id)
        finally:
            encoder = getattr(self.surface.compiler, "encoder", None)
            if encoder is not None:
                encoder.invalidate_resource(self.thread_id)
            if not released:
                await self._finalizer.session_complete(self)
