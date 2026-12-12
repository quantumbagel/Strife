from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

import aiohttp
import discord

from strife.engine.log import LogEntryKind
from strife.engine.log_cursor import log_ends_match
from strife.engine.players import Move, Player
from strife.engine.requests import TimeoutConsequence
from strife.logging import get_logger
from strife.persistence.pool import is_retryable_db_failure
from strife.persistence.repositories import FinishedMatch, MatchDetail
from strife.presentation.message import ViewSurface
from strife.routing import prefixes as P
from strife.session import GameSession
from strife.session.header import build_game_thread_header_view

log = get_logger("session.resume")

# Read at call time so tests can shorten them.
# Tries per Discord/database call inside one resume attempt (discord.py has
# already retried 5xx responses itself by the time it raises).
_RETRY_ATTEMPTS = 3
_RETRY_INITIAL_SECONDS = 1.0
_RETRY_MAX_SECONDS = 5.0
# Lobbies open after this long even if some matches are still mid-resume.
_BOOT_PASS_BUDGET_SECONDS = 60.0
# Backoff between attempts for a match deferred to background retry.
_BACKGROUND_RETRY_INITIAL_SECONDS = 15.0
_BACKGROUND_RETRY_MAX_SECONDS = 300.0
# Matches resumed side by side. Each attempt is a few REST calls and one
# moves query; catch-up runs on the session's own task after start().
_RESUME_CONCURRENCY = 4


class TransientResumeError(Exception):
    """A resume step kept failing for a reason that may clear (5xx, 429, network, DB)."""


def is_transient_failure(exc: BaseException) -> bool:
    """True when *exc* says nothing definite about the match, so retrying may help."""
    if isinstance(exc, (discord.NotFound, discord.Forbidden)):
        return False
    if isinstance(exc, discord.RateLimited):
        return True
    if isinstance(exc, discord.HTTPException):
        return exc.status >= 500 or exc.status == 429
    if isinstance(exc, (aiohttp.ClientError, TimeoutError, OSError)):
        return True
    return is_retryable_db_failure(exc)


async def _retrying[T](what: str, call: Callable[[], Awaitable[T]]) -> T:
    """Run *call*, retrying transient failures with backoff.

    Definite failures propagate unchanged; transient ones that outlast the
    retries become ``TransientResumeError``.
    """
    delay = _RETRY_INITIAL_SECONDS
    attempt = 1
    while True:
        try:
            return await call()
        except Exception as exc:
            if not is_transient_failure(exc):
                raise
            if attempt >= _RETRY_ATTEMPTS:
                raise TransientResumeError(f"{what}: {exc!r}") from exc
            log.warning("%s failed (%r); retrying in %.2fs", what, exc, delay)
        await asyncio.sleep(delay)
        delay = min(delay * 2, _RETRY_MAX_SECONDS)
        attempt += 1


def _players_from_match(detail: MatchDetail) -> list[Player]:
    return [
        Player(
            seat=p.seat_index,
            user_id=p.user_id,
            display_name=p.display_name,
            is_bot=False if p.user_id is not None else p.is_bot,
            bot_difficulty=None if p.user_id is not None else p.bot_difficulty,
            role_key=p.role_key,
        )
        for p in detail.players
    ]


def _apply_host_bookkeeping(
    players: list[Player], moves: list[Move]
) -> tuple[set[int], set[int], dict[int, int]]:
    taken_over: set[int] = set()
    removed: set[int] = set()
    timeout_strikes: dict[int, int] = {}
    by_seat = {p.seat: p for p in players}
    for move in moves:
        if not move.is_system:
            continue
        if move.source == "bot_takeover":
            seat = move.args.get("seat")
            if seat is None:
                continue
            seat = int(seat)
            taken_over.add(seat)
            player = by_seat.get(seat)
            if player is not None:
                player.is_bot = True
                diff = move.args.get("bot_difficulty")
                if diff is not None:
                    player.bot_difficulty = str(diff)
        elif move.source == "forfeit" and move.args.get("removed"):
            seat = move.actor_seat
            if seat is not None:
                removed.add(int(seat))
        elif move.source == "timeout_strike":
            seat = move.args.get("seat")
            count = move.args.get("count")
            if seat is None or count is None:
                continue
            timeout_strikes[int(seat)] = int(count)
    return taken_over, removed, timeout_strikes


async def _fetch_thread(bot, thread_id: int) -> discord.Thread | None:
    """The thread, or None when it is gone. Raises ``TransientResumeError`` if unsure."""
    try:
        channel = bot.get_channel(thread_id) or await _retrying(
            f"Fetching live match thread {thread_id}",
            lambda: bot.fetch_channel(thread_id),
        )
    except discord.NotFound, discord.Forbidden:
        return None
    except TransientResumeError:
        raise
    except Exception:
        log.exception("Failed to fetch live match thread %s", thread_id)
        return None
    return channel if isinstance(channel, discord.Thread) else None


async def _fetch_message(channel, message_id: int | None) -> discord.Message | None:
    """The message, or None when it is gone. Raises ``TransientResumeError`` if unsure."""
    if channel is None or message_id is None:
        return None
    try:
        return await _retrying(
            f"Fetching message {message_id} in {getattr(channel, 'id', '?')}",
            lambda: channel.fetch_message(message_id),
        )
    except discord.NotFound, discord.Forbidden:
        return None
    except TransientResumeError:
        raise
    except Exception:
        log.exception(
            "Failed to fetch message %s in %s", message_id, getattr(channel, "id", "?")
        )
        return None


def _timeout_consequence(raw: str | None) -> TimeoutConsequence:
    if not raw:
        return TimeoutConsequence.ABANDON
    try:
        return TimeoutConsequence(raw)
    except ValueError:
        return TimeoutConsequence.ABANDON


async def abandon_unresumed(
    bot, matches, live: MatchDetail, moves: list[Move], *, thread=None
) -> None:
    notice = bot.config.text.get("match.interrupted")
    if isinstance(thread, discord.Thread):
        try:
            await thread.send(notice)
        except discord.HTTPException as exc:
            log.warning("Couldn't post interrupt notice in %s: %s", live.thread_id, exc)
        try:
            await thread.edit(locked=True, archived=True)
        except discord.HTTPException as exc:
            log.warning("Couldn't lock interrupted thread %s: %s", live.thread_id, exc)
    next_index = max((m.turn_index for m in moves), default=-1) + 1
    game_end = Move(
        actor_seat=None,
        source="game_end",
        args={"reason": "interrupted", "cancelled": True},
        kind=LogEntryKind.SYSTEM,
        turn_index=next_index,
        created_at=datetime.now(UTC),
    )
    finished = FinishedMatch(
        code=live.code,
        game_key=live.game_key,
        guild_id=live.guild_id,
        thread_id=live.thread_id,
        seed=live.seed,
        settings=live.settings,
        status="abandoned",
        outcome={
            "summary": {"reason": "interrupted"},
            "description": notice,
            "player_descriptions": {},
        },
        total_turns=sum(1 for m in moves if m.is_game and m.actor_seat is not None),
        players=list(live.players),
        moves=[*moves, game_end],
        started_at=live.started_at,
        ended_at=datetime.now(UTC),
        match_id=live.id,
        game_version=live.game_version,
        board_message_id=live.board_message_id,
        header_message_id=live.header_message_id,
        lobby_channel_id=live.lobby_channel_id,
        lobby_message_id=live.lobby_message_id,
        turn_timeout_seconds=live.turn_timeout_seconds,
        turn_timeout_max_strikes=live.turn_timeout_max_strikes,
        turn_timeout_consequence=live.turn_timeout_consequence,
        lobby_private=live.lobby_private,
        lobby_creator_id=live.lobby_creator_id,
    )
    try:
        await _retrying(
            f"Marking live match {live.id} abandoned",
            lambda: matches.finish(finished),
        )
    except Exception:
        log.exception("Failed to mark live match %s abandoned", live.id)


class LiveMatchResumer:
    """Resumes live matches after boot and keeps retrying the ones Discord or the DB blocked.

    Every match runs on its own task in ``bot._background_tasks`` (so
    ``StrifeBot.close`` cancels it). ``run`` returns once each match has
    resumed, been abandoned for a definite reason, or been deferred, or once
    ``_BOOT_PASS_BUDGET_SECONDS`` pass; deferred matches stay live in the
    database and are retried with backoff.
    """

    def __init__(self, bot) -> None:
        self._bot = bot
        self._slots = asyncio.Semaphore(max(1, _RESUME_CONCURRENCY))
        self._pending_threads: set[int] = set()
        # Humans seated in each pending match, so user-scoped commands can
        # tell "waiting to resume" from "not in a game".
        self._pending_users: dict[int, frozenset[int]] = {}
        self._listing = False
        self._unsettled = 0
        self._settled = asyncio.Event()

    def is_pending(self, thread_id: int) -> bool:
        """True while a match on *thread_id* may still resume (or live rows are unknown)."""
        return self._listing or thread_id in self._pending_threads

    def pending_thread_for_user(self, user_id: int) -> int | None:
        """The thread of a pending match *user_id* is seated in, if any.

        Unknown while live matches can't be listed yet: answers None then.
        """
        for thread_id, users in self._pending_users.items():
            if user_id in users:
                return thread_id
        return None

    def _spawn(self, coro) -> None:
        self._bot._background_tasks.append(asyncio.create_task(coro))

    async def run(self) -> None:
        budget = _BOOT_PASS_BUDGET_SECONDS
        deadline = asyncio.get_running_loop().time() + budget
        try:
            live_rows = await _retrying(
                "Listing live matches for resume", self._bot.matches.list_live
            )
        except TransientResumeError as exc:
            log.warning(
                "Couldn't list live matches (%s); retrying in the background", exc
            )
            self._listing = True
            self._spawn(self._list_in_background())
            return
        except Exception:
            log.exception("Failed to list live matches for resume")
            return
        if not live_rows:
            return
        self._start(live_rows)
        if self._unsettled:
            remaining = max(0.0, deadline - asyncio.get_running_loop().time())
            try:
                await asyncio.wait_for(self._settled.wait(), timeout=remaining)
            except TimeoutError:
                log.warning(
                    "%s live match(es) still resuming after %.0fs; opening lobbies "
                    "and finishing them in the background",
                    self._unsettled,
                    budget,
                )
                return
        deferred = sum(1 for live in live_rows if self.is_pending(live.thread_id or 0))
        log.info(
            "Finished resume pass for %s live match(es); %s deferred to background retry",
            len(live_rows),
            deferred,
        )

    async def _list_in_background(self) -> None:
        delay = _BACKGROUND_RETRY_INITIAL_SECONDS
        while True:
            await asyncio.sleep(delay)
            delay = min(delay * 2, _BACKGROUND_RETRY_MAX_SECONDS)
            try:
                live_rows = await _retrying(
                    "Listing live matches for resume", self._bot.matches.list_live
                )
            except TransientResumeError as exc:
                log.warning("Still couldn't list live matches: %s", exc)
                continue
            except Exception:
                log.exception("Failed to list live matches for resume")
                self._listing = False
                return
            self._start(live_rows)
            self._listing = False
            return

    def _start(self, live_rows: list[MatchDetail]) -> None:
        for live in live_rows:
            if live.thread_id is not None:
                self._pending_threads.add(live.thread_id)
                self._pending_users[live.thread_id] = frozenset(
                    p.user_id for p in live.players if p.user_id is not None
                )
            self._unsettled += 1
            self._spawn(self._drive(live))

    def _settle_one(self) -> None:
        self._unsettled -= 1
        if self._unsettled <= 0:
            self._settled.set()

    async def _drive(self, live: MatchDetail) -> None:
        """Resume *live*, retrying in the background until a definite outcome."""
        bot = self._bot
        thread_id = live.thread_id
        settled = False
        delay = _BACKGROUND_RETRY_INITIAL_SECONDS
        try:
            while True:
                finalizer = getattr(bot, "finalizer", None)
                if finalizer is not None and finalizer.has_pending_save(live.id):
                    # It finished in this process; its result is waiting for
                    # the database, and resuming would replay a shorter log.
                    log.info(
                        "Live match %s finished here and awaits its save; not resuming",
                        live.id,
                    )
                    return
                try:
                    async with self._slots:
                        await _resume_one(
                            bot, live, bot.matches, bot.moves, bot.game_registry
                        )
                    return
                except TransientResumeError as exc:
                    log.warning(
                        "Couldn't resume match %s (%s) yet: %s; retrying in %.1fs",
                        live.id,
                        live.game_key,
                        exc,
                        delay,
                    )
                if not settled:
                    settled = True
                    self._settle_one()
                await asyncio.sleep(delay)
                delay = min(delay * 2, _BACKGROUND_RETRY_MAX_SECONDS)
                try:
                    fresh = await _retrying(
                        f"Reloading live match {live.id}",
                        lambda match_id=live.id: bot.matches.get(
                            match_id, include_live=True
                        ),
                    )
                except TransientResumeError as exc:
                    log.warning("Couldn't reload live match %s: %s", live.id, exc)
                    continue
                if fresh is None or fresh.status != "live":
                    log.info(
                        "Live match %s ended while waiting to resume; dropping retry",
                        live.id,
                    )
                    return
                live = fresh
        except Exception:
            log.exception("Resume of live match %s failed", live.id)
        finally:
            if thread_id is not None:
                self._pending_threads.discard(thread_id)
                self._pending_users.pop(thread_id, None)
            if not settled:
                self._settle_one()


async def resume_live_matches(bot) -> None:
    resumer = LiveMatchResumer(bot)
    bot.live_resumer = resumer
    await resumer.run()


async def _resume_one(bot, live: MatchDetail, matches, moves_repo, registry) -> None:
    """Resume or abandon *live*.

    Raises ``TransientResumeError`` (before registering anything) when Discord
    or the database could not give a definite answer.
    """
    thread_id = live.thread_id
    try:
        stored_moves = await _retrying(
            f"Loading moves for live match {live.id}",
            lambda: moves_repo.list_for_match(live.id),
        )
    except TransientResumeError:
        raise
    except Exception:
        log.exception("Failed to load moves for live match %s", live.id)
        await abandon_unresumed(bot, matches, live, [])
        return

    skip_reason = None
    if thread_id is None:
        skip_reason = "no thread"
    elif not registry.contains(live.game_key):
        skip_reason = "game not registered"
    else:
        if live.game_build is not None:
            plugin_manager = getattr(bot, "plugin_manager", None)
            current_build = (
                plugin_manager.build_for(live.game_key)
                if plugin_manager is not None
                else None
            )
            if current_build != live.game_build:
                skip_reason = "plugin build changed"
        else:
            current = registry.metadata(live.game_key).version
            if live.game_version is None or live.game_version != current:
                skip_reason = "plugin version changed"
        if skip_reason is None and log_ends_match(stored_moves):
            skip_reason = "log already ended"

    try:
        thread = await _fetch_thread(bot, thread_id) if thread_id is not None else None
    except TransientResumeError as exc:
        if skip_reason is None:
            raise
        # Ending anyway; only the notice and the thread lock are lost.
        log.warning("Abandoning match %s without its thread: %s", live.id, exc)
        thread = None
    board_message = None
    header_message = None
    if skip_reason is None:
        if thread is None:
            skip_reason = "thread missing"
        else:
            if thread.archived or thread.locked:
                try:
                    await _retrying(
                        f"Unarchiving thread {thread.id}",
                        lambda: thread.edit(archived=False, locked=False),
                    )
                except TransientResumeError:
                    raise
                except discord.Forbidden:
                    log.warning(
                        "Couldn't unarchive/unlock thread %s for live match %s",
                        thread.id,
                        live.id,
                    )
                except discord.HTTPException as exc:
                    log.warning(
                        "Couldn't unarchive/unlock thread %s for live match %s: %s",
                        thread.id,
                        live.id,
                        exc,
                    )
            board_message = await _fetch_message(thread, live.board_message_id)
            header_message = await _fetch_message(thread, live.header_message_id)

    if skip_reason is not None:
        log.info(
            "Skipping resume of match %s (%s): %s", live.id, live.game_key, skip_reason
        )
        await abandon_unresumed(bot, matches, live, stored_moves, thread=thread)
        return

    assert thread is not None

    game_players = _players_from_match(live)
    session_players = [dataclasses.replace(p) for p in game_players]
    taken_over, removed, timeout_strikes = _apply_host_bookkeeping(
        session_players, stored_moves
    )
    settings = dict(live.settings or {})
    session_settings = dict(settings)
    session_settings.pop("creator_id", None)
    try:
        game = registry.create(live.game_key, game_players, settings, live.seed)
    except Exception:
        log.exception("Failed to reconstruct game for live match %s", live.id)
        await abandon_unresumed(bot, matches, live, stored_moves, thread=thread)
        return

    compiler = bot.lobby.compiler.for_game(live.game_key)
    header_surface = ViewSurface(compiler, prefix=P.REPLAY_NOOP, resource_id=thread.id)
    if header_message is not None:
        header_surface.bind(header_message)
    else:
        starting_view = build_game_thread_header_view(
            players=session_players,
            text=bot.config.text,
            emoji=bot.lobby.emoji,
            owner_ids=bot.lobby.owner_ids(),
        )
        try:
            await header_surface.send_to_thread(thread, starting_view)
        except Exception:
            log.exception(
                "Failed to recreate header message for live match %s", live.id
            )
        if header_surface.message_id is not None:
            try:
                await bot.lobby.finalizer.set_header_message(
                    live.id, header_surface.message_id
                )
            except Exception:
                log.exception(
                    "Failed to persist header message for live match %s", live.id
                )
    game_surface = ViewSurface(compiler, prefix=P.G_MOVE, resource_id=thread.id)
    if board_message is not None:
        game_surface.bind(board_message)

    lobby_surface = None
    if live.lobby_channel_id and live.lobby_message_id:
        try:
            channel = bot.get_channel(live.lobby_channel_id) or await _retrying(
                f"Fetching lobby channel {live.lobby_channel_id}",
                lambda: bot.fetch_channel(live.lobby_channel_id),
            )
        except Exception:  # noqa: BLE001
            channel = None
        try:
            lobby_message = await _fetch_message(channel, live.lobby_message_id)
        except TransientResumeError as exc:
            # The lobby card is cosmetic; don't hold the match back for it.
            log.warning("Resuming match %s without its lobby card: %s", live.id, exc)
            lobby_message = None
        if lobby_message is not None:
            lobby_surface = ViewSurface(
                bot.lobby.compiler, prefix=P.LOBBY_JOIN, resource_id=thread.id
            )
            lobby_surface.bind(lobby_message)

    session = GameSession(
        thread_id=thread.id,
        guild_id=live.guild_id,
        game=game,
        players=session_players,
        settings=session_settings,
        seed=live.seed,
        surface=game_surface,
        text=bot.config.text,
        finalizer=bot.lobby.finalizer,
        game_key=live.game_key,
        header_surface=header_surface,
        turn_timeout_seconds=live.turn_timeout_seconds or 90,
        turn_timeout_max_strikes=live.turn_timeout_max_strikes or 3,
        turn_timeout_consequence=_timeout_consequence(live.turn_timeout_consequence),
    )
    session.log.preload(stored_moves)
    session._match_id = live.id
    session._match_code = live.code
    if live.started_at is not None:
        session._started_at = live.started_at
    session.game_version = live.game_version
    session.lobby_surface = lobby_surface
    session.lobby_private = live.lobby_private
    session.lobby_creator_id = live.lobby_creator_id
    session.lobby_channel_id = live.lobby_channel_id
    session.lobby_message_id = live.lobby_message_id
    session.taken_over = taken_over
    session._removed_seats = removed
    session.timeout_strikes = timeout_strikes
    session.set_bot(bot)
    # Registered before start() begins catch-up; forfeits wait on this flag
    # so they never score a game that has not been rebuilt yet.
    session._resuming = True
    try:
        await bot.sessions.register_session(session)
        await session.start(resume=True)
    except Exception:
        log.exception("Failed to start resumed session for match %s", live.id)
        try:
            # start() may have launched the game task and the move writer.
            await session.discard()
        except Exception:
            log.exception("Failed to stop resumed session for match %s", live.id)
        else:
            stored_moves = list(session.log.entries)
        try:
            await bot.sessions.drop_game(session.thread_id)
            for player in session.players:
                if player.user_id:
                    await bot.sessions.release_user(
                        player.user_id, thread_id=session.thread_id
                    )
        except Exception:
            log.exception(
                "Failed to release occupancy after resume failure %s", live.id
            )
        await abandon_unresumed(bot, matches, live, stored_moves, thread=thread)
