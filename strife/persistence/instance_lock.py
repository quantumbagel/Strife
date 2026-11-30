"""At most one bot process per database.

Before it migrates or serves anything, the process takes a session-level
advisory lock and keeps it, on a connection of its own, until it shuts down. PostgreSQL drops a
session-level advisory lock when its session ends, so a process that dies
without closing frees it as soon as the server notices the connection is gone.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any

import asyncpg

from strife.config.errors import ConfigError
from strife.logging import get_logger
from strife.persistence.pool import Pool, discard_connection, is_connection_failure

log = get_logger("persistence.instance_lock")

# Session-level lock; the migrator's key is a different one on purpose:
# migrations take and release theirs while this one is held.
INSTANCE_LOCK_KEY = 0x5354_5249_4645_0001  # "STRIFE" + 1
APPLICATION_NAME = "strife-instance-lock"

# While another process holds the lock: try again this often, and repeat the
# "waiting" notice this often.
_POLL_SECONDS = 1.0
_WAITING_NOTICE_SECONDS = 15.0
# A connection that sits idle can be dropped by a NAT, proxy or load balancer
# without either end hearing about it. A query this often keeps it busy and
# finds one that already died. It also checks the server still lists our lock.
_HEARTBEAT_SECONDS = 20.0
# Bound on every query here: the connection has no command timeout of its own.
_QUERY_TIMEOUT_SECONDS = 10.0
_RECONNECT_INITIAL_SECONDS = 0.5
_RECONNECT_MAX_SECONDS = 10.0
_CLOSE_TIMEOUT_SECONDS = 2.0
# How often a lingering session of our own is evicted before giving up.
_GHOST_EVICTIONS = 5

# pg_locks splits a bigint key into classid (high 32 bits) and objid (low 32
# bits) with objsubid = 1.
_HELD = """
    l.locktype = 'advisory' AND l.granted AND l.objsubid = 1
    AND l.classid = $1::oid AND l.objid = $2::oid
    AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())
"""


class InstanceLock:
    """The single-instance lock for one database.

    ``acquire`` waits for it, then a background task keeps the connection
    alive and takes the lock again if the connection is lost. If another
    process has taken it in the meantime, ``on_lost(reason)`` is called once
    and the task ends: this process must stop serving.
    """

    def __init__(
        self,
        pool: Pool,
        *,
        on_lost: Callable[[str], None],
        key: int = INSTANCE_LOCK_KEY,
    ) -> None:
        self._pool = pool
        self._on_lost = on_lost
        self._key = key
        self._args = (key >> 32, key & 0xFFFF_FFFF)
        self._conn: asyncpg.Connection | None = None
        # (backend pid, backend start) of the current connection, to tell
        # a session of ours from another process's.
        self._identity: tuple[int, Any] | None = None
        self._terminated = asyncio.Event()
        self._monitor: asyncio.Task | None = None
        self._stopped = False
        self.held = False
        # Set when another process took the lock from us; the message is for the operator.
        self.fenced: str | None = None

    async def acquire(self, wait_seconds: float) -> None:
        """Take the lock, waiting up to *wait_seconds* for another process to let go.

        Raises ``ConfigError`` when it is still held after that.
        """
        deadline = time.monotonic() + wait_seconds
        next_notice = 0.0
        last_error: BaseException | None = None
        while True:
            if self._stopped:
                raise ConfigError(
                    "Stopped while waiting for another Strife process to release the database."
                )
            try:
                if await self._try_lock():
                    break
                last_error = None
            except Exception as exc:
                if not is_connection_failure(exc):
                    self.abort()
                    raise
                last_error = exc
                self._discard()
            now = time.monotonic()
            remaining = deadline - now
            if remaining <= 0:
                self.abort()
                raise ConfigError(self._refusal(wait_seconds, last_error)) from None
            if last_error is None and now >= next_notice:
                log.warning(
                    "Another Strife process holds the instance lock for this "
                    "database%s; waiting up to %.0fs for it to stop",
                    await self._describe_holder(),
                    remaining,
                )
                next_notice = now + _WAITING_NOTICE_SECONDS
            await asyncio.sleep(min(_POLL_SECONDS, remaining))
        log.info("Instance lock taken")
        self._monitor = asyncio.create_task(self._watch(), name=APPLICATION_NAME)

    async def release(self) -> None:
        """Give the lock up and close its connection. Never raises."""
        self._stopped = True
        monitor, self._monitor = self._monitor, None
        if monitor is not None and monitor is not asyncio.current_task():
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)
        conn, self._conn = self._conn, None
        self.held = False
        if conn is None:
            return
        try:
            if not conn.is_closed():
                await asyncio.wait_for(
                    conn.execute("SELECT pg_advisory_unlock($1)", self._key),
                    timeout=_CLOSE_TIMEOUT_SECONDS,
                )
                await asyncio.wait_for(conn.close(), timeout=_CLOSE_TIMEOUT_SECONDS)
        except Exception as exc:  # noqa: BLE001 - dropping the connection frees it anyway
            log.warning("Could not release the instance lock cleanly: %r", exc)
        finally:
            discard_connection(conn)

    def abort(self) -> None:
        """Drop the connection without a word to the server (sync, idempotent)."""
        self._stopped = True
        monitor, self._monitor = self._monitor, None
        if monitor is not None and monitor is not asyncio.current_task():
            monitor.cancel()
        self.held = False
        self._discard()

    def _refusal(self, wait_seconds: float, error: BaseException | None) -> str:
        if error is not None:
            return (
                "Could not take the single-instance lock: the database connection "
                f"kept failing ({type(error).__name__})."
            )
        return (
            "Another Strife process is already using this database (it still held "
            f"the instance lock after {wait_seconds:g}s). Stop it first, or set "
            "STRIFE_SINGLE_INSTANCE=false to run without this check."
        )

    async def _connect(self) -> None:
        # Entered by hand: the connection outlives any ``async with`` block.
        conn = await self._pool.acquire_unbounded().__aenter__()
        try:
            await conn.execute(
                "SELECT set_config('application_name', $1, false)",
                APPLICATION_NAME,
                timeout=_QUERY_TIMEOUT_SECONDS,
            )
            row = await conn.fetchrow(
                "SELECT pg_backend_pid() AS pid, a.backend_start "
                "FROM pg_stat_activity a WHERE a.pid = pg_backend_pid()",
                timeout=_QUERY_TIMEOUT_SECONDS,
            )
        except BaseException:
            discard_connection(conn)
            raise
        self._identity = (row["pid"], row["backend_start"])
        self._conn = conn
        self._terminated.clear()
        conn.add_termination_listener(self._on_terminated)

    def _on_terminated(self, conn: asyncpg.Connection) -> None:
        if conn is self._conn:
            self._terminated.set()

    def _discard(self) -> None:
        conn, self._conn = self._conn, None
        discard_connection(conn)

    async def _try_lock(self) -> bool:
        if self._conn is None:
            await self._connect()
        got = await self._conn.fetchval(
            "SELECT pg_try_advisory_lock($1)",
            self._key,
            timeout=_QUERY_TIMEOUT_SECONDS,
        )
        self.held = bool(got)
        return self.held

    async def _describe_holder(self) -> str:
        """Who holds the lock, as a clause for the notice; best effort."""
        try:
            row = await self._conn.fetchrow(
                "SELECT l.pid, a.client_addr::text AS addr, a.backend_start "
                "FROM pg_locks l LEFT JOIN pg_stat_activity a ON a.pid = l.pid "
                f"WHERE {_HELD}",
                *self._args,
                timeout=_QUERY_TIMEOUT_SECONDS,
            )
        except Exception:  # noqa: BLE001
            return ""
        if row is None:
            return ""
        origin = row["addr"] or "a local socket"
        since = row["backend_start"]
        since_text = f" since {since:%Y-%m-%d %H:%M:%S %Z}" if since else ""
        return f" (backend {row['pid']}, connected from {origin}{since_text})"

    async def _still_held(self) -> bool:
        conn = self._conn
        if conn is None or conn.is_closed():
            return False
        try:
            return bool(
                await conn.fetchval(
                    f"SELECT EXISTS (SELECT 1 FROM pg_locks l WHERE {_HELD} "
                    "AND l.pid = pg_backend_pid())",
                    *self._args,
                    timeout=_QUERY_TIMEOUT_SECONDS,
                )
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("Instance lock heartbeat failed: %r", exc)
            return False

    async def _watch(self) -> None:
        while True:
            try:
                await asyncio.wait_for(
                    self._terminated.wait(), timeout=_HEARTBEAT_SECONDS
                )
            except TimeoutError:
                if await self._still_held():
                    continue
            if not await self._recover():
                return

    async def _recover(self) -> bool:
        """Take the lock again on a new connection. False if someone else has it."""
        log.warning("Lost the instance lock connection; reconnecting")
        previous = self._identity
        self.held = False
        self._discard()
        delay = _RECONNECT_INITIAL_SECONDS
        evictions = 0
        while True:
            try:
                if await self._try_lock():
                    log.warning("Instance lock taken again")
                    return True
                if evictions < _GHOST_EVICTIONS and await self._evict(previous):
                    evictions += 1
                    await asyncio.sleep(0.2)
                    continue
            except Exception as exc:  # noqa: BLE001 - keep trying while the database is away
                log.warning(
                    "Could not take the instance lock again (%r); retrying in %.1fs",
                    exc,
                    delay,
                )
                self._discard()
                await asyncio.sleep(delay)
                delay = min(delay * 2, _RECONNECT_MAX_SECONDS)
                continue
            self._fence()
            return False

    async def _evict(self, previous: tuple[int, Any] | None) -> bool:
        """End our own earlier session if the server still holds the lock for it.

        When the heartbeat gives up on a connection the server may not have
        noticed that yet (a partitioned network), and that session would keep
        the lock from us. The backend start time keeps this from touching
        another process whose backend happens to reuse the pid.
        """
        if previous is None:
            return False
        pid, started = previous
        stale = await self._conn.fetchval(
            f"SELECT EXISTS (SELECT 1 FROM pg_locks l WHERE {_HELD} AND l.pid = $3 "
            "AND EXISTS (SELECT 1 FROM pg_stat_activity a "
            "WHERE a.pid = l.pid AND a.backend_start = $4))",
            *self._args,
            pid,
            started,
            timeout=_QUERY_TIMEOUT_SECONDS,
        )
        if not stale:
            return False
        log.warning(
            "Ending our own earlier database session %s that still holds the lock", pid
        )
        await self._conn.execute(
            "SELECT pg_terminate_backend($1)", pid, timeout=_QUERY_TIMEOUT_SECONDS
        )
        return True

    def _fence(self) -> None:
        self.fenced = (
            "Another Strife process took over this database while this one had "
            "lost its instance lock, so this one stopped. Run only one at a time."
        )
        log.error("%s", self.fenced)
        self._discard()
        try:
            self._on_lost(self.fenced)
        except Exception:
            log.exception("Stopping after losing the instance lock failed")
