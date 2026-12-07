from __future__ import annotations

import asyncio
import time
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any, Literal

import discord

from strife.engine.inputs import (
    check_timeout_consequence,
    make_bot_request,
    resolve_sources,
)
from strife.engine.log import LogEntryKind
from strife.engine.players import Move
from strife.engine.requests import SeatPrompt, TimeoutConsequence
from strife.presentation.components import (
    LayoutView,
    SelectOffer,
    default_form_values,
    form_fields,
    select_offers,
)
from strife.routing.router import InteractionInput
from strife.session.errors import SessionError
from strife.session.types import QUERY_TIMEOUT_SECONDS, PendingInput, log

_UNTIL_ANY_BOT_DELAY_SECONDS = 8.0


def _system_timeout_move(seat: int) -> Move:
    """AFK skip / failed-bot fallback. Same shape the watchdog injects for SKIP."""
    return Move(
        actor_seat=seat,
        source="timeout",
        args={},
        kind=LogEntryKind.SYSTEM,
    )


class SessionInputMixin:
    def _select_not_offered(self, offer: SelectOffer, inp: InteractionInput) -> bool:
        """True when ``inp`` is outside the choices rendered for this select."""
        values = self._select_values(inp)
        if len(values) < offer.min_values or len(values) > offer.max_values:
            return True
        return any(value not in offer.choices for value in values)

    def _remember_selects(self, seat: int, view: LayoutView) -> None:
        """Keep string-select choices rendered for ``seat``.

        Night targets and card picks are sent on a DM or a query panel, not on
        the view passed to ``request_input``. The next submit for that source
        has to use one of these values.
        """
        offered = select_offers(view)
        if not offered:
            return
        pending = self.pending.get(seat)
        if pending is not None:
            pending.selects.update(offered)
            return
        self._staged_selects.setdefault(seat, {}).update(offered)

    def _bind_selects(
        self, seat: int, rendered: dict[str, SelectOffer]
    ) -> dict[str, SelectOffer]:
        """Choices for a new pending input: staged DMs, then the request view."""
        staged = self._staged_selects.pop(seat, {})
        if not staged:
            return dict(rendered)
        staged.update(rendered)
        return staged

    def _clicked_stale_private(self, inp: InteractionInput) -> bool:
        """True when this click is an older DM than the latest one sent to the user."""
        message = getattr(inp.interaction, "message", None)
        message_id = getattr(message, "id", None)
        if message_id is None:
            return False
        known = self._private_messages.get(inp.actor.id)
        if not known or int(message_id) not in known:
            return False
        return int(message_id) != self._latest_private_message.get(inp.actor.id)

    def _select_values(self, inp: InteractionInput) -> list[str]:
        if inp.values:
            return [str(v) for v in inp.values]
        if inp.args.get("values"):
            return [str(v) for v in inp.args["values"]]
        if inp.args.get("value") is not None:
            return [str(inp.args["value"])]
        return []

    def _close_until_any_window(
        self,
        phase_timeout: asyncio.Future[None] | None,
        *,
        as_timeout: bool = False,
        seats: list[int] | None = None,
    ) -> None:
        """Drop every pending seat sharing ``phase_timeout``.

        Caller holds ``self.lock``.
        """
        if phase_timeout is None:
            return
        if as_timeout and phase_timeout.done():
            return
        if as_timeout:
            if seats is None:
                seats = sorted(
                    seat
                    for seat, pending in self.pending.items()
                    if pending.phase_timeout is phase_timeout
                )
            logged = self.log.system(
                "timeout",
                {"reason": "timeout", "until": "any", "seats": seats},
            )
            self._phase_timeout_index = logged.turn_index
        for seat, pending in list(self.pending.items()):
            if pending.phase_timeout is not phase_timeout:
                continue
            if not pending.future.done():
                pending.future.cancel()
            self.pending.pop(seat, None)
        if not phase_timeout.done():
            if as_timeout:
                phase_timeout.set_result(None)
            else:
                phase_timeout.cancel()

    def _abandon_pending_seats(self, seats: Iterable[int]) -> None:
        """Cancel unresolved futures and drop ``self.pending`` for ``seats``.

        Does not await. A cancelling task cannot take ``self.lock`` (acquire
        would raise ``CancelledError`` and skip the pops), and asyncio is
        cooperative so these dict ops cannot interleave with another task.
        """
        for seat in seats:
            pending = self.pending.pop(seat, None)
            if pending is not None and not pending.future.done():
                pending.future.cancel()

    def _accept_move(self, seat: int, move: Move) -> Move | None:
        """Record ``move`` as this seat's answer. Caller holds ``self.lock``."""
        if self._finalized or self._ending or self._pausing:
            return None
        pending = self.pending.get(seat)
        if pending is None or pending.future.done():
            return None
        recorded = self.log.record(move)
        pending.future.set_result(recorded)
        self.pending.pop(seat, None)
        if pending.until == "any":
            self._close_until_any_window(pending.phase_timeout)
        return recorded

    async def submit(self, inp: InteractionInput) -> bool:
        """Record a click. Returns True when other humans still have to act."""
        if self.ctx._catching_up:
            raise SessionError("match_resuming")
        self._last_interaction[inp.actor.id] = inp.interaction
        async with self.lock:
            seat = self._seat_for_user(inp.actor.id)
            if seat is None:
                raise SessionError("not_a_player")
            if self._clicked_stale_private(inp):
                raise SessionError("invalid_action")
            pending = self.pending.get(seat)
            if pending is None or seat not in pending.allowed_actors:
                raise SessionError("cannot_act")
            field = pending.form.get(inp.source)
            if field is not None:
                values = self._select_values(inp)
                if not values or any(value not in field.choices for value in values):
                    raise SessionError("invalid_action")
                pending.form_values[inp.source] = values if field.multi else values[0]
                return False
            if (
                pending.allowed_sources is not None
                and inp.source not in pending.allowed_sources
            ):
                raise SessionError("invalid_action")
            offer = pending.selects.get(inp.source)
            if offer is not None and self._select_not_offered(offer, inp):
                raise SessionError("invalid_action")
            move = Move(
                actor_seat=seat,
                source=inp.source,
                args={**pending.form_values, **inp.args},
                created_at=datetime.now(UTC),
            )
            until = pending.until
            if self._accept_move(seat, move) is None:
                raise SessionError("cannot_act")
            # until="any" resolves on this click, so only "all" phases keep waiting.
            waiting_on_others = until == "all" and any(
                not self.players[other].is_bot for other in self.pending
            )
        if waiting_on_others:
            # Simultaneous phase: show this seat as done instead of waiting for everyone.
            await self.refresh_header()
        return waiting_on_others

    async def attach_query_form(self, user_id: int, view: LayoutView) -> None:
        """Register form selects from a query panel on that seat's pending submit.

        The panel is not the view ``request_input`` is waiting on, but its form
        fields still ride on the next real move (Coup exchange ``keep``).
        """
        fields = form_fields(view)
        if not fields:
            return
        async with self.lock:
            seat = self._seat_for_user(user_id)
            if seat is None:
                return
            pending = self.pending.get(seat)
            if (
                pending is None
                or pending.future.done()
                or seat not in pending.allowed_actors
            ):
                return
            allowed = pending.allowed_sources
            for name, field in fields.items():
                if allowed is not None and name in allowed:
                    continue
                pending.form[name] = field

    async def handle_slash_command(
        self, user_id: int, command_name: str, args: dict[str, Any]
    ) -> None:
        if self.ctx._catching_up:
            raise SessionError("match_resuming")
        async with self.lock:
            seat = self._seat_for_user(user_id)
            if seat is None:
                raise SessionError("not_a_player")
            pending = self.pending.get(seat)
            if pending is None or seat not in pending.allowed_actors:
                raise SessionError("cannot_act")
            if command_name in pending.form:
                raise SessionError("invalid_action")

            source = command_name
            move_args = {**pending.form_values, **args}

            if (
                pending.allowed_sources is not None
                and source not in pending.allowed_sources
            ):
                raise SessionError("invalid_action")

            move = Move(
                actor_seat=seat,
                source=source,
                args=move_args,
                created_at=datetime.now(UTC),
            )
            if self._accept_move(seat, move) is None:
                raise SessionError("cannot_act")

    async def handle_query(self, source: str, interaction: discord.Interaction) -> bool:
        seat = self._seat_for_user(interaction.user.id)
        if seat is None or seat in self._removed_seats:
            raise SessionError("not_a_player")
        self._last_interaction[interaction.user.id] = interaction
        if self.ctx._catching_up:
            # play() is still rebuilding the game; its state isn't safe to show yet.
            raise SessionError("match_resuming")

        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=False)

        self.ctx._begin_query(interaction)
        try:
            handled = await asyncio.wait_for(
                self.game.handle_query(seat, source, self.ctx),
                timeout=QUERY_TIMEOUT_SECONDS,
            )
        except Exception:  # noqa: BLE001
            log.exception(
                "Error or timeout in handle_query for game %s (match_id: %s)",
                self.game_key,
                self.id,
            )
            raise SessionError("query_failed") from None
        finally:
            self.ctx._end_query()

        return handled

    async def _stop_if_bot_run_exhausted(self, stalled: bool) -> None:
        """Abandon a match whose only progress is failed bot moves.

        Called after the session lock is released. From the game task this
        raises ``CancelledError`` so ``play()`` unwinds; ``cancel`` does not
        cancel the task it is running on. From the scheduler it only cancels.
        """
        if not stalled:
            return
        log.error(
            "Play stalled for session %s (bot timeouts with no real move)",
            self.id,
        )
        await self.cancel("stalled")
        task = self.task
        if task is not None and task is asyncio.current_task():
            raise asyncio.CancelledError

    async def force_move(self, seat: int, move: Move) -> None:
        stalled = False
        async with self.lock:
            accepted = self._accept_move(seat, move)
            # Takeover is the only caller that injects a timeout here, and
            # that timeout is a failed bot move.
            if accepted is not None and move.is_system and move.source == "timeout":
                stalled = self.note_bot_timeout()
        await self.refresh_header()
        await self._stop_if_bot_run_exhausted(stalled)

    async def force_forfeit(self, seat: int, reason: str) -> bool:
        """Hand a removed seat's pending input a ``forfeit`` and log the removal.

        If the seat was still waiting, the system row is that seat's answer.
        If the seat already answered, the removal is a standalone metadata row
        after that answer (applied at its log position, not as a second answer).
        """
        args = {"reason": reason, "removed": True}
        async with self.lock:
            if self._finalized or self._ending or self._pausing:
                return False
            pending = self.pending.get(seat)
            if pending is not None and not pending.future.done():
                recorded = self.log.system("forfeit", dict(args), actor_seat=seat)
                pending.future.set_result(recorded)
                self.pending.pop(seat, None)
                if pending.until == "any":
                    self._close_until_any_window(pending.phase_timeout)
            else:
                self.log.system("forfeit", dict(args), actor_seat=seat)
        await self.refresh_header()
        return True

    async def expire_phase(
        self, seat: int, phase_timeout: asyncio.Future[None] | None
    ) -> bool:
        """Close an ``until="any"`` window whose shared deadline passed.

        Nobody is blamed: ``request_inputs`` returns ``{}`` and logs one system
        ``timeout`` row with no actor. Returns False if the window already closed.
        """
        async with self.lock:
            pending = self.pending.get(seat)
            if (
                pending is None
                or pending.phase_timeout is None
                or pending.phase_timeout is not phase_timeout
                or pending.phase_timeout.done()
            ):
                return False
            self._close_until_any_window(pending.phase_timeout, as_timeout=True)
        return True

    def _arm_pending_deadline(self, seconds: float | None, now: float) -> float | None:
        first_live = self.ctx._first_live_prompt
        if first_live:
            self.ctx._first_live_prompt = False
        if seconds is None:
            return None
        if seconds <= 0 and first_live:
            seconds = 5.0
        return now + seconds

    async def _request_input(
        self,
        view: LayoutView,
        *,
        actor: int,
        sources: set[str] | None,
        description: str | None = None,
        timeout_seconds: float | None = None,
        timeout_consequence: TimeoutConsequence | None = None,
        conceal_actors: bool = False,
    ) -> Move:
        if self._finalized or self._ending or self._pausing:
            raise asyncio.CancelledError
        allowed = resolve_sources(view, sources)
        check_timeout_consequence(timeout_consequence, allowed)
        if self.players[actor].is_bot:
            # A bot may answer without suspending and _update_surface is a
            # no-op without a thread, so yield once per bot turn: a loop of
            # only bot turns must stay cancellable and let heartbeats run.
            await asyncio.sleep(0)
            request = make_bot_request(
                self.players,
                view,
                actor,
                sources=sources,
                description=description,
            )
            try:
                move = await self.game.bot_move(request)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("Bot move failed for seat %s", actor)
                move = _system_timeout_move(actor)
            await self._update_surface(view)
            stalled = False
            async with self.lock:
                recorded = self.log.record(move)
                if move.is_system and move.source == "timeout":
                    stalled = self.note_bot_timeout()
            await self._stop_if_bot_run_exhausted(stalled)
            return recorded

        fields = form_fields(view)
        loop = asyncio.get_running_loop()
        now = time.monotonic()
        generation = self._timeout_generation.get(actor, 0) + 1
        self._timeout_generation[actor] = generation
        seconds = (
            timeout_seconds
            if timeout_seconds is not None
            else self.turn_timeout_seconds
        )
        deadline = self._arm_pending_deadline(seconds, now)
        async with self.lock:
            if self._finalized or self._ending or self._pausing:
                raise asyncio.CancelledError
            future: asyncio.Future[Move] = loop.create_future()
            self.pending[actor] = PendingInput(
                {actor},
                allowed,
                future,
                description=description,
                timeout_seconds=timeout_seconds,
                timeout_consequence=timeout_consequence,
                concealed=conceal_actors,
                deadline_at=deadline,
                armed_at=now,
                timeout_generation=generation,
                form=fields,
                form_values=default_form_values(fields),
                selects=self._bind_selects(actor, select_offers(view)),
            )
            self.last_move_at = now
            self._timeout_warned.pop(actor, None)
            self._timeout_inflight.discard(actor)
        try:
            await self._update_surface(view)
            await self.refresh_header()
            return await future
        finally:
            self._abandon_pending_seats((actor,))

    async def _request_inputs(
        self,
        view: LayoutView,
        *,
        actors: set[int],
        sources: set[str] | None,
        until: Literal["all", "any"],
        per_seat: Mapping[int, SeatPrompt] | None = None,
        description: str | None = None,
        timeout_seconds: float | None = None,
        timeout_consequence: TimeoutConsequence | None = None,
        conceal_actors: bool = False,
    ) -> dict[int, Move]:
        if self._finalized or self._ending or self._pausing:
            raise asyncio.CancelledError
        results: dict[int, Move] = {}
        self._phase_timeout_index = None
        humans = {seat for seat in actors if not self.players[seat].is_bot}
        bots = actors - humans
        fields = form_fields(view)
        rendered_selects = select_offers(view)

        allowed_by_seat = [
            resolve_sources(view, sources, per_seat=per_seat, seat=seat)
            for seat in actors
        ]
        if allowed_by_seat:
            check_timeout_consequence(timeout_consequence, *allowed_by_seat)
        else:
            check_timeout_consequence(timeout_consequence, None)

        if until == "any" and not humans:
            # All actors are bots: pick one at random and return only that move.
            # Nothing below need suspend, so yield once per bot turn.
            await asyncio.sleep(0)
            bot_seat = self._host_rng.choice(sorted(bots))
            request = make_bot_request(
                self.players,
                view,
                bot_seat,
                sources=sources,
                per_seat=per_seat,
                description=description,
            )
            try:
                move = await self.game.bot_move(request)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("until=any bot move failed")
                async with self.lock:
                    logged = self.log.system(
                        "timeout",
                        {
                            "reason": "timeout",
                            "until": "any",
                            "seats": sorted(actors),
                        },
                    )
                    self._phase_timeout_index = logged.turn_index
                    stalled = self.note_bot_timeout()
                await self._stop_if_bot_run_exhausted(stalled)
                return {}
            async with self.lock:
                return {bot_seat: self.log.record(move)}

        loop = asyncio.get_running_loop()
        futures: dict[int, asyncio.Future[Move]] = {}
        now = time.monotonic()
        seconds = (
            timeout_seconds
            if timeout_seconds is not None
            else self.turn_timeout_seconds
        )
        if humans:
            deadline = self._arm_pending_deadline(seconds, now)
        else:
            deadline = now + seconds if seconds is not None else None
        # One shared "window closed" signal for first-to-act phases.
        phase_timeout: asyncio.Future[None] | None = (
            loop.create_future() if until == "any" else None
        )
        async with self.lock:
            if self._finalized or self._ending or self._pausing:
                raise asyncio.CancelledError
            for seat in humans:
                future: asyncio.Future[Move] = loop.create_future()
                futures[seat] = future
                seat_sources = resolve_sources(
                    view, sources, per_seat=per_seat, seat=seat
                )
                generation = self._timeout_generation.get(seat, 0) + 1
                self._timeout_generation[seat] = generation
                prompt = per_seat.get(seat) if per_seat is not None else None
                self.pending[seat] = PendingInput(
                    {seat},
                    seat_sources,
                    future,
                    description=description,
                    line_description=prompt.description if prompt is not None else None,
                    timeout_seconds=timeout_seconds,
                    timeout_consequence=timeout_consequence,
                    concealed=conceal_actors,
                    deadline_at=deadline,
                    armed_at=now,
                    timeout_generation=generation,
                    until=until,
                    phase_timeout=phase_timeout,
                    form=fields,
                    form_values=default_form_values(fields),
                    selects=self._bind_selects(seat, rendered_selects),
                )
                self._timeout_inflight.discard(seat)
            self.last_move_at = now
            for seat in humans:
                self._timeout_warned.pop(seat, None)
        try:
            await self._update_surface(view)
            await self.refresh_header()

            if until == "any":
                bot_waiter: asyncio.Task | None = None
                try:
                    if bots:
                        budget = seconds if seconds is not None and seconds > 0 else 0.0
                        delay = min(
                            _UNTIL_ANY_BOT_DELAY_SECONDS,
                            max(2.0, budget * 0.2),
                        )

                        async def _bot_contender() -> tuple[int, Move]:
                            await asyncio.sleep(delay)
                            # The head start is for humans; they cannot click
                            # while the gateway is down, so restart it after.
                            while await self._wait_for_gateway():
                                await asyncio.sleep(delay)
                            bot_seat = self._host_rng.choice(sorted(bots))
                            request = make_bot_request(
                                self.players,
                                view,
                                bot_seat,
                                sources=sources,
                                per_seat=per_seat,
                                description=description,
                            )
                            move = await self.game.bot_move(request)
                            return bot_seat, move

                        bot_waiter = asyncio.create_task(_bot_contender())

                    waiters: list[asyncio.Future] = list(futures.values())
                    if bot_waiter is not None:
                        waiters.append(bot_waiter)
                    if not waiters:
                        return results
                    if phase_timeout is not None:
                        waiters.append(phase_timeout)
                    done, _pending = await asyncio.wait(
                        waiters, return_when=asyncio.FIRST_COMPLETED
                    )
                    stalled = False
                    async with self.lock:
                        for seat, future in futures.items():
                            # Not just `done`: a submit can land between the deadline
                            # firing and this lock, and was already accepted.
                            if future.done() and not future.cancelled():
                                results[seat] = future.result()
                            elif not future.done():
                                future.cancel()
                            self.pending.pop(seat, None)
                        window_open = (
                            phase_timeout is None or not phase_timeout.done()
                        ) and not results
                        if (
                            window_open
                            and bot_waiter is not None
                            and bot_waiter in done
                            and not bot_waiter.cancelled()
                        ):
                            exc = bot_waiter.exception()
                            if exc is None:
                                bot_seat, move = bot_waiter.result()
                                results[bot_seat] = self.log.record(move)
                                self._close_until_any_window(phase_timeout)
                            else:
                                log.exception(
                                    "until=any bot move failed",
                                    exc_info=exc,
                                )
                                self._close_until_any_window(
                                    phase_timeout,
                                    as_timeout=True,
                                    seats=sorted(humans),
                                )
                                stalled = self.note_bot_timeout()
                    await self._stop_if_bot_run_exhausted(stalled)
                finally:
                    if phase_timeout is not None and not phase_timeout.done():
                        phase_timeout.cancel()
                    # Drop pending before awaiting the cancelled bot task: that
                    # await can re-raise this task's own CancelledError.
                    self._abandon_pending_seats(futures)
                    if bot_waiter is not None and not bot_waiter.done():
                        bot_waiter.cancel()
                        try:
                            await bot_waiter
                        except asyncio.CancelledError:
                            if (t := asyncio.current_task()) is not None and t.cancelling():
                                raise
                await self.refresh_header()
                return results

            # until == "all": collect bot moves alongside human futures.
            for seat in bots:
                # Yield once per bot turn, as above.
                await asyncio.sleep(0)
                request = make_bot_request(
                    self.players,
                    view,
                    seat,
                    sources=sources,
                    per_seat=per_seat,
                    description=description,
                )
                try:
                    move = await self.game.bot_move(request)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001
                    log.exception("Bot move failed for seat %s", seat)
                    move = _system_timeout_move(seat)
                stalled = False
                async with self.lock:
                    results[seat] = self.log.record(move)
                    if move.is_system and move.source == "timeout":
                        stalled = self.note_bot_timeout()
                await self._stop_if_bot_run_exhausted(stalled)

            for seat, future in futures.items():
                results[seat] = await future
            await self.refresh_header()
            return results
        finally:
            if phase_timeout is not None and not phase_timeout.done():
                phase_timeout.cancel()
            self._abandon_pending_seats(futures)
