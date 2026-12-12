from __future__ import annotations

import asyncio
import contextlib
import json
from types import TracebackType

import asyncpg

_RELEASE_TIMEOUT_SECONDS = 2.0
# Normal queries take milliseconds; these only catch a hung socket, a stuck
# backend or an exhausted pool. Keep in step with strife/settings.py.
DEFAULT_COMMAND_TIMEOUT_SECONDS = 15.0
DEFAULT_ACQUIRE_TIMEOUT_SECONDS = 10.0


async def _init_connection(conn: asyncpg.Connection) -> None:
    await conn.set_type_codec(
        "jsonb",
        encoder=json.dumps,
        decoder=json.loads,
        schema="pg_catalog",
    )


def is_connection_failure(exc: BaseException) -> bool:
    """True when *exc* means the pooled connection must not be reused."""
    if isinstance(exc, (OSError, TimeoutError)):
        return True
    if isinstance(exc, asyncpg.InternalClientError):
        return True
    if isinstance(exc, asyncpg.InterfaceError):
        return True
    if isinstance(exc, asyncpg.PostgresConnectionError):
        return True
    sqlstate = getattr(exc, "sqlstate", None)
    return isinstance(sqlstate, str) and (
        sqlstate.startswith(("08", "57"))
    )


def is_retryable_db_failure(exc: BaseException) -> bool:
    """True when a writer should retry on a fresh connection."""
    if is_connection_failure(exc):
        return True
    sqlstate = getattr(exc, "sqlstate", None)
    return sqlstate in {"40001", "40P01"}


def discard_connection(conn: asyncpg.Connection | None) -> None:
    """Abort a pooled connection so asyncpg will not reset and reuse it."""
    if conn is None:
        return
    with contextlib.suppress(Exception):
        conn.terminate()


def _connection_closed(conn: asyncpg.Connection | None) -> bool:
    if conn is None:
        return True
    try:
        return conn.is_closed()
    except Exception:  # noqa: BLE001 - a connection we can't query is unusable
        return True


async def _let_cancel_reach_server(conn: asyncpg.Connection) -> None:
    """Wait for asyncpg's cancel request after a query timeout.

    Terminating straight away drops that request, and the backend keeps
    running the query (and holding its locks) until it next writes to the
    socket. ``reset`` waits for the cancel to be acknowledged first.
    """
    try:
        await asyncio.wait_for(conn.reset(), timeout=_RELEASE_TIMEOUT_SECONDS)
    except asyncio.CancelledError:
        discard_connection(conn)
        raise
    except Exception:  # noqa: BLE001, S110 - the connection is discarded anyway
        pass


class _AcquireContext:
    __slots__ = ("_conn", "_pool", "_timeout")

    def __init__(self, pool: asyncpg.Pool, timeout: float | None) -> None:
        self._pool = pool
        self._timeout = timeout
        self._conn: asyncpg.Connection | None = None

    async def __aenter__(self) -> asyncpg.Connection:
        self._conn = await self._pool.acquire(timeout=self._timeout)
        return self._conn

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        conn = self._conn
        self._conn = None
        # A query interrupted mid-flight or a dead backend leaves the
        # connection unusable; asyncpg may not clear it on release.
        broken = (
            isinstance(exc, asyncio.CancelledError)
            or (exc is not None and is_connection_failure(exc))
            or _connection_closed(conn)
        )
        if broken:
            if isinstance(exc, TimeoutError) and not _connection_closed(conn):
                await _let_cancel_reach_server(conn)
            discard_connection(conn)
            if exc is not None and is_connection_failure(exc):
                with contextlib.suppress(Exception):
                    await self._pool.expire_connections()
        if conn is not None:
            try:
                await asyncio.wait_for(
                    self._pool.release(conn),
                    timeout=_RELEASE_TIMEOUT_SECONDS,
                )
            except asyncio.CancelledError:
                discard_connection(conn)
                raise
            except Exception:  # noqa: BLE001 - never let release fail the caller
                discard_connection(conn)


class _DedicatedContext:
    """A connection outside the pool, with no command timeout."""

    __slots__ = ("_conn", "_connect_kwargs", "_connect_timeout", "_dsn")

    def __init__(
        self,
        dsn: str,
        connect_timeout: float | None,
        connect_kwargs: dict | None = None,
    ) -> None:
        self._dsn = dsn
        self._connect_timeout = connect_timeout
        self._connect_kwargs = dict(connect_kwargs or {})
        self._conn: asyncpg.Connection | None = None

    async def __aenter__(self) -> asyncpg.Connection:
        kwargs = dict(self._connect_kwargs)
        if self._connect_timeout is not None:
            kwargs["timeout"] = self._connect_timeout
        conn = await asyncpg.connect(dsn=self._dsn, **kwargs)
        try:
            await _init_connection(conn)
        except BaseException:
            discard_connection(conn)
            raise
        self._conn = conn
        return conn

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        conn = self._conn
        self._conn = None
        if conn is None:
            return
        if isinstance(exc, asyncio.CancelledError) or (
            exc is not None and is_connection_failure(exc)
        ):
            discard_connection(conn)
            return
        try:
            await asyncio.wait_for(conn.close(), timeout=_RELEASE_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            discard_connection(conn)
            raise
        except Exception:  # noqa: BLE001 - never let close fail the caller
            discard_connection(conn)


class Pool:
    """asyncpg pool that discards cancelled or broken connections on release."""

    __slots__ = ("_acquire_timeout", "_connect_kwargs", "_dsn", "_inner")

    def __init__(
        self,
        inner: asyncpg.Pool,
        *,
        dsn: str | None = None,
        acquire_timeout: float | None = None,
        connect_kwargs: dict | None = None,
    ) -> None:
        self._inner = inner
        self._dsn = dsn
        self._acquire_timeout = acquire_timeout
        # Extra asyncpg.connect() options shared with dedicated connections.
        self._connect_kwargs = dict(connect_kwargs or {})

    def acquire(self, *, timeout: float | None = None) -> _AcquireContext:
        """Pooled connection; *timeout* defaults to the pool's acquire timeout."""
        if timeout is None:
            timeout = self._acquire_timeout
        return _AcquireContext(self._inner, timeout)

    def acquire_unbounded(self) -> _DedicatedContext | _AcquireContext:
        """Dedicated connection with no command timeout.

        For work that can legitimately run long: migrations and reset
        (including the wait for another process's migration lock) and bulk
        deletes. Only opening the connection is limited, by the acquire
        timeout.
        """
        if self._dsn is None:
            return self.acquire()
        return _DedicatedContext(self._dsn, self._acquire_timeout, self._connect_kwargs)

    async def close(self) -> None:
        await self._inner.close()

    def terminate(self) -> None:
        self._inner.terminate()

    async def expire_connections(self) -> None:
        await self._inner.expire_connections()

    def __getattr__(self, name: str) -> object:
        return getattr(self._inner, name)


def acquire_unbounded(
    pool: Pool | asyncpg.Pool,
) -> contextlib.AbstractAsyncContextManager[asyncpg.Connection]:
    """``pool.acquire_unbounded()``, or a plain acquire for a raw asyncpg pool."""
    method = getattr(pool, "acquire_unbounded", None)
    if method is None:
        return pool.acquire()
    return method()


async def create_pool(
    database_url: str,
    *,
    min_size: int = 2,
    max_size: int = 20,
    command_timeout: float | None = DEFAULT_COMMAND_TIMEOUT_SECONDS,
    acquire_timeout: float | None = DEFAULT_ACQUIRE_TIMEOUT_SECONDS,
    pgbouncer: bool = False,
) -> Pool:
    """*pgbouncer*: the URL points at PgBouncer in transaction pooling mode.

    Named prepared statements are per server connection, and in transaction
    mode consecutive statements may run on different ones, so asyncpg's
    statement cache is turned off.
    """
    max_size = max(max_size, min_size)
    connect_kwargs: dict = {"statement_cache_size": 0} if pgbouncer else {}
    inner = await asyncpg.create_pool(
        dsn=database_url,
        min_size=min_size,
        max_size=max_size,
        command_timeout=command_timeout,
        init=_init_connection,
        **connect_kwargs,
    )
    return Pool(
        inner,
        dsn=database_url,
        acquire_timeout=acquire_timeout,
        connect_kwargs=connect_kwargs,
    )
