from __future__ import annotations

import asyncio
import time

import discord

from strife.config.text import TextConfig
from strife.engine.inputs import timeout_auto_passes
from strife.engine.log import LogEntryKind
from strife.engine.players import Move
from strife.engine.registry import GameRegistry
from strife.engine.requests import BotRequest, FormSpec, TimeoutConsequence
from strife.lifecycle.rematch import RematchManager
from strife.lifecycle.timeout import (
    ResolvedTimeoutConsequence,
    determine_consequence,
    will_removal_end_game,
)
from strife.logging import get_logger
from strife.matchmaking.registries import SessionRegistries
from strife.matchmaking.service import LobbyService
from strife.session.errors import SessionError

log = get_logger("lifecycle.service")

# How often the AFK scheduler checks deadlines.
_TICK_SECONDS = 5.0
# A warning shorter than two ticks would land with the timeout.
_MIN_WARNING_SECONDS = 2 * _TICK_SECONDS
# stop() gives per-match scheduler work this long to unwind after cancelling it
# (an end cut short turns into a pause, which stores the log).
_STOP_SESSION_TASKS_SECONDS = 10.0
# A forfeit during resume catch-up waits this long for the game to be rebuilt.
_FORFEIT_CATCHUP_WAIT_SECONDS = 20.0
_FORFEIT_CATCHUP_POLL_SECONDS = 0.05


def _warning_window(timeout: float, configured: float | None) -> float | None:
    """Seconds before the deadline to warn, or None when there's no room to.

    The configured warning is clamped to half the timeout so 60s turns with the
    default 30s warning still get one.
    """
    if not configured or configured <= 0 or timeout <= 0:
        return None
    warning = min(float(configured), timeout / 2)
    return warning if warning >= _MIN_WARNING_SECONDS else None


def _system_timeout_move(seat: int) -> Move:
    return Move(
        actor_seat=seat,
        source="timeout",
        args={},
        kind=LogEntryKind.SYSTEM,
    )


class LifecycleService:
    def __init__(
        self,
        bot: discord.Client,
        registries: SessionRegistries,
        registry: GameRegistry,
        lobby: LobbyService,
        text: TextConfig,
        config,
        emoji,
    ) -> None:
        self.bot = bot
        self.registries = registries
        self.registry = registry
        self.lobby = lobby
        self.text = text
        self.config = config
        self.emoji = emoji
        self.rematch = RematchManager(registries, lobby, text)
        self._task: asyncio.Task | None = None
        # session -> its in-flight scheduler work. At most one per match, so a
        # slow end (finalize, DB retries, Discord edits) or a takeover bot
        # search holds up only that match, never the loop.
        self._session_tasks: dict[object, asyncio.Task] = {}
        # shard id -> monotonic start of its current gateway outage.
        self._gateway_down_since: dict[int, float] = {}
        self._gateway_up: dict[int, asyncio.Event] = {}

    def register_session_end(
        self, thread_id: int, match_id: int, outcome, players
    ) -> None:
        self.rematch.start_offer(thread_id, match_id, outcome)

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        # No new per-match work can start now; cancel what is running. A
        # cancelled end that _finalize has not claimed becomes a pause
        # (SessionLifecycleMixin.cancel), so each match ends up finalized or
        # paused with its log stored.
        running = [task for task in self._session_tasks.values() if not task.done()]
        for task in running:
            task.cancel()
        if not running:
            return
        _done, late = await asyncio.wait(running, timeout=_STOP_SESSION_TASKS_SECONDS)
        if late:
            log.warning(
                "%s match scheduler task(s) still unwinding after %ss at shutdown",
                len(late),
                _STOP_SESSION_TASKS_SECONDS,
            )

    def _shard_for(self, guild_id: int) -> int:
        count = getattr(self.bot, "shard_count", None) or 1
        return (int(guild_id) >> 22) % count

    def _gateway_event(self, shard_id: int) -> asyncio.Event:
        event = self._gateway_up.get(shard_id)
        if event is None:
            event = self._gateway_up[shard_id] = asyncio.Event()
            if shard_id not in self._gateway_down_since:
                event.set()
        return event

    def gateway_down(self, guild_id: int) -> bool:
        """True while the shard serving ``guild_id`` has no gateway connection."""
        return self._shard_for(guild_id) in self._gateway_down_since

    async def wait_gateway_up(self, guild_id: int) -> None:
        shard_id = self._shard_for(guild_id)
        while shard_id in self._gateway_down_since:
            await self._gateway_event(shard_id).wait()

    def gateway_disconnected(self, shard_id: int) -> None:
        """Start an outage on ``shard_id``. Players there cannot click or run commands.

        discord.py dispatches a disconnect for every failed reconnect attempt;
        only the first one of an outage counts.
        """
        if shard_id in self._gateway_down_since:
            return
        self._gateway_down_since[shard_id] = time.monotonic()
        self._gateway_event(shard_id).clear()
        log.warning("Gateway shard %s disconnected; pausing its turn clocks", shard_id)

    async def gateway_connected(self, shard_id: int) -> None:
        """End an outage on ``shard_id`` (READY or RESUMED) and credit the lost time.

        A connect with no open outage (the first READY at boot, or a RESUMED
        after a READY already ended it) changes nothing.
        """
        down = self._gateway_down_since.pop(shard_id, None)
        if down is None:
            return
        up = time.monotonic()
        credited = []
        for session in list(self.registries.active_games.values()):
            if (
                self._session_blocked(session)
                or self._shard_for(session.guild_id) != shard_id
            ):
                continue
            session.credit_outage(down, up)
            credited.append(session)
        self._gateway_event(shard_id).set()
        log.warning(
            "Gateway shard %s reconnected after %.1fs; credited %s match(es)",
            shard_id,
            up - down,
            len(credited),
        )
        # The header shows the deadline as a wall-clock timestamp.
        await asyncio.gather(
            *(
                session.refresh_header()
                for session in credited
                if any(not session.players[seat].is_bot for seat in session.pending)
            ),
            return_exceptions=True,
        )

    async def _loop(self) -> None:
        while True:
            try:
                await self._tick()
            except Exception:
                log.exception("AFK scheduler tick failed")
            await asyncio.sleep(_TICK_SECONDS)

    @staticmethod
    def _session_blocked(session) -> bool:
        return bool(session._finalized or session._ending or session._pausing)

    @staticmethod
    def _can_cancel(session) -> bool:
        if session._finalized or session._ending or session._pausing:
            return False
        task = session.task
        return not (task is not None and task.done())

    @staticmethod
    def _timeout_pending_matches(session, seat: int, generation: int) -> bool:
        current = session.pending.get(seat)
        return (
            current is not None
            and current.timeout_generation == generation
            and not current.future.done()
            and not session.players[seat].is_bot
        )

    async def _cancel_session(
        self, session, reason: str, forfeiter_seat: int | None = None
    ) -> bool:
        async with session.lock:
            if not self._can_cancel(session):
                return False
        return await session.cancel(reason, forfeiter_seat=forfeiter_seat)

    async def _tick(self) -> None:
        await self.rematch.expire_stale()
        warning_limits: dict[str, float] = {}
        due = []
        # No awaits or task starts during this scan; snapshot only the work.
        for session in self.registries.active_games.values():
            # Nobody on a disconnected shard can act, and play() may be stuck
            # on Discord calls. Warnings, timeouts and the hang/stall watchdog
            # wait; ``gateway_connected`` credits the time back.
            if self.gateway_down(session.guild_id):
                continue
            if self._session_blocked(session):
                continue
            running = self._session_tasks.get(session)
            if running is not None and not running.done():
                # Still working on this match (e.g. ending it); its next
                # check waits so nothing for it runs twice at once.
                continue
            # A warning can never start earlier than the configured window.
            # Read without yielding, only to rule out work; the locked path
            # still handles missing deadlines, stall credit and all actions.
            if (
                session.pending
                and session._bot_stall_since is None
                and not session.lock.locked()
            ):
                key = session.game_key
                if key not in warning_limits:
                    cfg = self.config.games.for_game(key)
                    warning_limits[key] = max(0, cfg.turn_warning_seconds or 0)
                cutoff = time.monotonic() + warning_limits[key]
                for pending in session.pending.values():
                    if pending.deadline_at is None or pending.deadline_at <= cutoff:
                        break
                else:
                    continue
            due.append(session)
        for session in due:
            task = asyncio.create_task(
                self._tick_session(session),
                name=f"strife-afk-{session.thread_id}",
            )
            self._session_tasks[session] = task
            task.add_done_callback(
                lambda done, session=session: self._session_task_done(session, done)
            )

    def _session_task_done(self, session, task: asyncio.Task) -> None:
        if self._session_tasks.get(session) is task:
            del self._session_tasks[session]
        if not task.cancelled() and task.exception() is not None:
            log.error(
                "AFK scheduler work for session %s failed",
                session.id,
                exc_info=task.exception(),
            )

    async def _tick_session(self, session) -> None:
        """One scheduler pass over one match: warnings, timeouts, hang watchdog.

        Runs in its own task (see ``_tick``); every consequence re-checks the
        match under ``session.lock`` before it acts, exactly as when the loop
        ran them inline.
        """
        try:
            await self._check_session(session)
        except Exception:
            log.exception("AFK scheduler tick failed for session %s", session.id)

    async def _check_session(self, session) -> None:
        now = time.monotonic()
        async with session.lock:
            finalized = session._finalized
            pausing = session._pausing
            pending_snapshot = list(session.pending.items())
            last_move_at = session.last_move_at
            last_progress_at = session.last_progress_at
            # A human can still act. Don't let their think time burn the
            # stall clock; it measures only the stretch with no one pending.
            if pending_snapshot and session._bot_stall_since is not None:
                session._bot_stall_since = now
            stall_since = session._bot_stall_since
            task_done = session.task is not None and session.task.done()
        if finalized or pausing:
            return
        game_cfg = self.config.games.for_game(session.game_key)
        if not pending_snapshot:
            hang = game_cfg.play_hang_seconds
            # Failed bot moves log a timeout and touch the context, so the
            # ordinary clocks keep moving. The stall clock does not.
            if stall_since is not None:
                last = stall_since
                stalled = True
            else:
                last = max(last_progress_at, last_move_at)
                stalled = False
            if hang and hang > 0 and now - last >= hang:
                if task_done or session._finalized:
                    return
                try:
                    if stalled:
                        log.error(
                            "Play stalled for session %s (only bot timeouts for %ss)",
                            session.id,
                            hang,
                        )
                        await self._cancel_session(session, "stalled")
                    else:
                        log.error(
                            "Play hung for session %s (no GameContext progress for %ss)",
                            session.id,
                            hang,
                        )
                        await session._notify_thread(
                            self.text.get("match.session_crashed")
                        )
                        await self._cancel_session(session, "error")
                except Exception:
                    log.exception("Failed to cancel stuck session %s", session.id)
            return
        for seat, pending in pending_snapshot:
            if session.players[seat].is_bot:
                continue
            timeout = (
                pending.timeout_seconds
                if pending.timeout_seconds is not None
                else game_cfg.turn_timeout_seconds
            )
            deadline = (
                pending.deadline_at
                if pending.deadline_at is not None
                else last_move_at + timeout
            )
            remaining = deadline - now
            # First-to-act windows just close on timeout; nobody needs a ping.
            warning = (
                None
                if pending.until == "any"
                else _warning_window(timeout, game_cfg.turn_warning_seconds)
            )
            if (
                warning is not None
                and remaining <= warning
                and remaining > 0
                and session._timeout_warned.get(seat) != pending.timeout_generation
            ):
                async with session.lock:
                    session._timeout_warned[seat] = pending.timeout_generation
                await self._send_turn_warning(
                    session,
                    seat,
                    remaining,
                    concealed=pending.concealed,
                )
            if remaining <= 0:
                async with session.lock:
                    if seat in session._timeout_inflight:
                        continue
                    current = session.pending.get(seat)
                    if (
                        current is None
                        or current.timeout_generation != pending.timeout_generation
                        or current.future.done()
                    ):
                        continue
                    session._timeout_inflight.add(seat)
                try:
                    await self._resolve_timeout(
                        session,
                        seat,
                        pending.timeout_generation,
                        pending.phase_timeout,
                    )
                except Exception as e:
                    log.exception(
                        "Error resolving timeout for session %s (seat %s)",
                        session.id,
                        seat,
                        exc_info=e,
                    )
                    try:
                        await self._cancel_session(session, "error")
                    except Exception:
                        log.exception(
                            "Failed to cancel session %s after timeout crash",
                            session.id,
                        )
                finally:
                    session._timeout_inflight.discard(seat)

    async def _send_turn_warning(
        self,
        session,
        seat: int,
        remaining: float,
        *,
        concealed: bool = False,
    ) -> None:
        player = session.players[seat]
        seconds = max(1, int(remaining))
        content = self.text.get(
            "match.turn_warning",
            player=player.mention,
            seconds=seconds,
        )
        if concealed:
            await session._send_seat_dm(seat, content)
            return
        thread = self.bot.get_channel(session.thread_id)
        if not thread:
            try:
                thread = await self.bot.fetch_channel(session.thread_id)
            except Exception:  # noqa: BLE001
                thread = None
        if thread is None:
            return
        try:
            await thread.send(content)
        except Exception:
            log.exception("Failed to send turn warning for session %s", session.id)

    async def _resolve_timeout(
        self,
        session,
        seat: int,
        timeout_generation: int,
        phase_timeout: asyncio.Future[None] | None = None,
    ) -> None:
        consequence = determine_consequence(session, seat, reason="timeout")
        await self._execute_consequence(
            session,
            seat,
            consequence,
            reason="timeout",
            timeout_generation=timeout_generation,
            phase_timeout=phase_timeout,
        )

    async def forfeit(self, thread_id: int, user_id: int) -> None:
        """Forfeit ``user_id``'s seat.

        Raises ``SessionError("game_ending")`` when the match was already
        ending (or the forfeit otherwise changed nothing), so callers don't
        report a forfeit that didn't happen.
        """
        session = self.registries.get_game(thread_id)
        if session is None:
            raise SessionError("no_session")
        await self._wait_for_catchup(session)
        async with session.lock:
            if self._session_blocked(session):
                raise SessionError("game_ending")
            seat = session._seat_for_user(user_id)
            if seat is None or seat in session._removed_seats:
                raise PermissionError
            consequence = determine_consequence(session, seat, reason="forfeit")
        applied = await self._execute_consequence(
            session, seat, consequence, reason="forfeit"
        )
        if not applied:
            raise SessionError("game_ending")

    async def _wait_for_catchup(self, session) -> None:
        """Hold a forfeit until a resumed match has replayed its stored log.

        Mid catch-up the game is only partly rebuilt, so ``active_seats()``
        and ``forfeit_end_outcome`` would score the wrong position. Raises
        ``SessionError("match_resuming")`` if catch-up outlasts the wait.
        Catch-up never restarts once it is over, so no re-check is needed
        under the lock afterwards.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _FORFEIT_CATCHUP_WAIT_SECONDS
        while session._resuming or session.ctx._catching_up:
            if self._session_blocked(session):
                raise SessionError("game_ending")
            if self.registries.get_game(session.thread_id) is not session:
                raise SessionError("no_session")
            if loop.time() >= deadline:
                raise SessionError("match_resuming")
            await asyncio.sleep(_FORFEIT_CATCHUP_POLL_SECONDS)

    async def _execute_consequence(
        self,
        session,
        seat: int,
        consequence: ResolvedTimeoutConsequence,
        reason: str,
        timeout_generation: int | None = None,
        phase_timeout: asyncio.Future[None] | None = None,
    ) -> bool:
        """Apply ``consequence``. Returns False when the match was already ending."""
        async with session.lock:
            if self._session_blocked(session):
                return False
            if reason == "timeout":
                current = session.pending.get(seat)
                if (
                    current is None
                    or current.future.done()
                    or session.players[seat].is_bot
                    or current.timeout_generation != timeout_generation
                ):
                    return False
                generation = timeout_generation
                # Recompute under the lock so until=any vs skip is current.
                consequence = determine_consequence(session, seat, reason=reason)
            else:
                current = session.pending.get(seat)
                generation = current.timeout_generation if current is not None else -1
                if seat in session._removed_seats:
                    return False
                consequence = determine_consequence(session, seat, reason=reason)
                if consequence == ResolvedTimeoutConsequence.REMOVED:
                    session._removed_seats.add(seat)
            player = session.players[seat]
            pending = session.pending.get(seat)
            allowed_sources = pending.allowed_sources if pending else None

        if consequence == ResolvedTimeoutConsequence.PHASE_ENDS:
            return await session.expire_phase(seat, phase_timeout)

        if consequence == ResolvedTimeoutConsequence.SKIP:
            async with session.lock:
                if self._session_blocked(session):
                    return False
                if reason == "timeout" and not self._timeout_pending_matches(
                    session, seat, generation
                ):
                    return False
                session._accept_move(seat, _system_timeout_move(seat))
            await session.refresh_header()

        elif consequence == ResolvedTimeoutConsequence.AUTO_PASS:
            concealed = False
            async with session.lock:
                if self._session_blocked(session):
                    return False
                if reason == "timeout" and not self._timeout_pending_matches(
                    session, seat, generation
                ):
                    return False
                current = session.pending.get(seat)
                concealed = bool(
                    current is not None and getattr(current, "concealed", False)
                )
                sources = (
                    current.allowed_sources if current is not None else allowed_sources
                )
                if timeout_auto_passes(TimeoutConsequence.AUTO_PASS, sources):
                    session._accept_move(
                        seat, Move(actor_seat=seat, source="pass", args={})
                    )
                else:
                    session._accept_move(seat, _system_timeout_move(seat))
            await session.refresh_header()
            if concealed and reason == "timeout":
                await session._send_seat_dm(
                    seat,
                    self.text.get("match.hidden_action_timed_out"),
                )

        elif consequence == ResolvedTimeoutConsequence.STRIKE:
            async with session.lock:
                if self._session_blocked(session):
                    return False
                if reason == "timeout" and not self._timeout_pending_matches(
                    session, seat, generation
                ):
                    return False
                session.timeout_strikes[seat] = session.timeout_strikes.get(seat, 0) + 1
                session.log.system(
                    "timeout_strike",
                    {"seat": seat, "count": session.timeout_strikes[seat]},
                )
                current = session.pending.get(seat)
                sources = (
                    current.allowed_sources if current is not None else allowed_sources
                )
                if sources is not None and "pass" not in sources:
                    session._accept_move(seat, _system_timeout_move(seat))
                else:
                    session._accept_move(
                        seat, Move(actor_seat=seat, source="pass", args={})
                    )
            max_strikes = getattr(session, "turn_timeout_max_strikes", 3)

            thread = self.bot.get_channel(session.thread_id)
            if not thread:
                try:
                    thread = await self.bot.fetch_channel(session.thread_id)
                except Exception:  # noqa: BLE001
                    thread = None

            if thread is not None:
                try:
                    from strife.presentation.feedback import build_feedback_view

                    view = build_feedback_view(
                        icon=self.emoji.get("timer"),
                        title=self.text.get(
                            "match.strike_title", player=player.mention
                        ),
                        body=self.text.get(
                            "match.strike_body",
                            current=session.timeout_strikes[seat],
                            max=max_strikes,
                        ),
                        text=self.text,
                    )
                    compiled = session.surface.compiler.compile(
                        view,
                        resource_id=session.thread_id,
                        prefix=session.surface.prefix,
                    )
                    await thread.send(view=compiled)
                except Exception:
                    log.exception("Failed to send strike warning message")

            await session.refresh_header()

        elif consequence == ResolvedTimeoutConsequence.BOT_TAKEOVER:
            difficulty = getattr(
                session.game.metadata, "bot_takeover_difficulty", "hard"
            )
            async with session.lock:
                if self._session_blocked(session):
                    return False
                if reason == "timeout" and not self._timeout_pending_matches(
                    session, seat, generation
                ):
                    return False
                session.taken_over.add(seat)
                player.is_bot = True
                player.bot_difficulty = difficulty
                active = session.game.active_seats() - session._removed_seats
                humans_left = any(
                    not p.is_bot and p.seat in active for p in session.players
                )
                takeover_pending = session.pending.get(seat)
                if humans_left:
                    session.log.system(
                        "bot_takeover",
                        {
                            "seat": seat,
                            "reason": reason,
                            "user_id": player.user_id,
                            "display_name": player.display_name,
                            "bot_difficulty": difficulty,
                        },
                    )
            # Occupancy stays "game" until persist finishes on GAME_ENDS.
            if player.user_id:
                await self.registries.release_user(
                    player.user_id, thread_id=session.thread_id
                )
            if not humans_left:
                # Nobody is left to play against; don't let bots finish it alone.
                return await self._cancel_session(session, reason, forfeiter_seat=seat)
            try:
                allowed = takeover_pending.allowed_sources if takeover_pending else None
                sources = frozenset(allowed) if allowed is not None else None
                form = {}
                form_specs = {}
                description = None
                if takeover_pending is not None:
                    # Same as resolve_description() for a normal bot request:
                    # the seat's own prompt wins over the shared description.
                    description = (
                        takeover_pending.line_description
                        if takeover_pending.line_description is not None
                        else takeover_pending.description
                    )
                    form = {
                        name: field.choices
                        for name, field in takeover_pending.form.items()
                    }
                    form_specs = {
                        name: FormSpec(
                            choices=field.choices,
                            multi=field.multi,
                            min_values=field.min_values,
                            max_values=field.max_values,
                            default=field.default,
                        )
                        for name, field in takeover_pending.form.items()
                    }
                request = BotRequest(
                    seat=seat,
                    difficulty=difficulty,
                    sources=sources,
                    description=description,
                    form=form,
                    form_fields=form_specs,
                )
                move = await session.game.bot_move(request)
                await session.force_move(seat, move)
            except Exception as e:
                log.exception(
                    "Bot takeover move failed for session %s (seat %s); skipping the turn",
                    session.id,
                    seat,
                    exc_info=e,
                )
                # Same as any failed bot move: a system timeout for that turn, play goes on.
                try:
                    await session.force_move(seat, _system_timeout_move(seat))
                except Exception:
                    log.exception(
                        "Couldn't skip the turn after a failed takeover; ending game"
                    )
                    await self._cancel_session(session, "timeout", forfeiter_seat=seat)

        elif consequence == ResolvedTimeoutConsequence.REMOVED:
            try:
                async with session.lock:
                    if self._session_blocked(session):
                        if reason == "forfeit":
                            session._removed_seats.discard(seat)
                        return False
                    if reason == "timeout":
                        if not self._timeout_pending_matches(session, seat, generation):
                            return False
                        if seat in session._removed_seats:
                            return False
                        if will_removal_end_game(session, seat):
                            end_instead = True
                        else:
                            session._removed_seats.add(seat)
                            end_instead = False
                    else:
                        end_instead = False
                if end_instead:
                    return await self._cancel_session(
                        session, reason, forfeiter_seat=seat
                    )
                applied = await session.force_forfeit(seat, reason)
                if not applied:
                    return False
                if player.user_id:
                    await self.registries.release_user(
                        player.user_id, thread_id=session.thread_id
                    )
            except Exception as e:
                log.exception(
                    "Error removing player for session %s (seat %s). Ending game.",
                    session.id,
                    seat,
                    exc_info=e,
                )
                await self._cancel_session(session, "error", forfeiter_seat=seat)
            else:
                async with session.lock:
                    active = session.game.active_seats() - session._removed_seats
                    humans_left = any(
                        not p.is_bot and p.seat in active for p in session.players
                    )
                if not humans_left:
                    await self._cancel_session(session, reason, forfeiter_seat=seat)

        elif consequence == ResolvedTimeoutConsequence.GAME_ENDS:
            async with session.lock:
                if not self._can_cancel(session):
                    return False
                if reason == "timeout" and not self._timeout_pending_matches(
                    session, seat, generation
                ):
                    return False
            return await session.cancel(reason, forfeiter_seat=seat)

        return True

    async def register_rematch_vote(self, thread_id: int, user: discord.User) -> None:
        await self.rematch.vote(thread_id, user.id)
