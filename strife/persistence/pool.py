from __future__ import annotations

import asyncio
import contextlib
import json
from types import TracebackType

import asyncpg

_RELEASE_TIMEOUT_SECONDS = 2.0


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


class Pool:
    """asyncpg pool that discards cancelled or broken connections on release."""

    __slots__ = ("_inner",)

    def __init__(self, inner: asyncpg.Pool) -> None:
        self._inner = inner

    def acquire(self, *, timeout: float | None = None) -> _AcquireContext:
        return _AcquireContext(self._inner, timeout)

    async def close(self) -> None:
        await self._inner.close()

    def terminate(self) -> None:
        self._inner.terminate()

    async def expire_connections(self) -> None:
        await self._inner.expire_connections()

    def __getattr__(self, name: str) -> object:
        return getattr(self._inner, name)


async def create_pool(
    database_url: str,
    *,
    min_size: int = 2,
    max_size: int = 20,
) -> Pool:
    max_size = max(max_size, min_size)
    inner = await asyncpg.create_pool(
        dsn=database_url,
        min_size=min_size,
        max_size=max_size,
        init=_init_connection,
    )
    return Pool(inner)
