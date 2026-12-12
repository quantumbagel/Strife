from __future__ import annotations

from pathlib import Path

import asyncpg

from strife.logging import get_logger
from strife.persistence.pool import acquire_unbounded

log = get_logger("persistence.migrator")

# Transaction-scoped advisory lock (pg_advisory_xact_lock) so concurrent bot
# processes cannot migrate together. Transaction scope keeps it correct behind
# PgBouncer in transaction mode: the lock is released by COMMIT/ROLLBACK on the
# server connection that took it, never left behind on a pooled backend. It
# shares a key space with session locks, so a session-level holder of the same
# key still blocks a migrator.
_MIGRATION_LOCK_KEY = 714_882_391_046_221
_SCHEMA_MIGRATIONS_PKEY = "schema_migrations_pkey"


async def _lock(conn: asyncpg.Connection) -> None:
    await conn.execute("SELECT pg_advisory_xact_lock($1)", _MIGRATION_LOCK_KEY)


async def _last_match_id(conn: asyncpg.Connection) -> int | None:
    """Last value handed out by ``matches.id``; None when there is no table or no id yet."""
    if await conn.fetchval("SELECT to_regclass('matches') IS NULL"):
        return None
    return await conn.fetchval(
        "SELECT pg_sequence_last_value("
        "pg_get_serial_sequence('matches', 'id')::regclass)"
    )


class Migrator:
    def __init__(self, pool: asyncpg.Pool, migrations_dir: Path) -> None:
        self._pool = pool
        self._dir = migrations_dir

    async def run(self) -> list[str]:
        # No command timeout: a migration, or the wait for another process's
        # lock, can legitimately take longer than any normal query.
        async with acquire_unbounded(self._pool) as conn:
            return await self._apply(conn)

    async def reset(self) -> None:
        """Drop every table and re-apply all migrations, atomically.

        Match ids keep counting from where they were: old result cards and
        replay buttons carry signed match ids, and a restarted sequence would
        point them at unrelated new matches.
        """
        reset_path = self._dir / "reset.sql"
        if not reset_path.exists():
            raise FileNotFoundError(reset_path)
        sql = reset_path.read_text(encoding="utf-8")
        async with acquire_unbounded(self._pool) as conn, conn.transaction():
            await _lock(conn)
            last_match_id = await _last_match_id(conn)
            await conn.execute(sql)
            await self._apply(conn)
            if last_match_id is not None:
                await conn.execute(
                    "SELECT setval(pg_get_serial_sequence('matches', 'id'), $1)",
                    last_match_id,
                )

    async def _apply(self, conn: asyncpg.Connection) -> list[str]:
        """Apply pending migrations in file order, one transaction each.

        Every transaction takes the migration lock first and re-checks
        ``schema_migrations`` under it, so a concurrent migrator either sees
        a version as committed or waits for it; files still apply in order.
        Inside ``reset`` these nest as savepoints of the reset transaction.
        """
        applied: list[str] = []
        async with conn.transaction():
            await _lock(conn)
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version TEXT PRIMARY KEY,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
            rows = await conn.fetch("SELECT version FROM schema_migrations")
        done = {row["version"] for row in rows}
        files = sorted(self._dir.glob("*.sql"))
        for path in files:
            if path.name == "reset.sql":
                continue
            version = path.stem
            if version in done:
                continue
            sql = path.read_text(encoding="utf-8")
            ran = False
            try:
                async with conn.transaction():
                    await _lock(conn)
                    already = await conn.fetchval(
                        "SELECT 1 FROM schema_migrations WHERE version = $1",
                        version,
                    )
                    if not already:
                        await conn.execute(sql)
                        await conn.execute(
                            "INSERT INTO schema_migrations(version) VALUES($1)",
                            version,
                        )
                        ran = True
            except asyncpg.UniqueViolationError as exc:
                if exc.constraint_name != _SCHEMA_MIGRATIONS_PKEY:
                    raise
                ran = False
            done.add(version)
            if not ran:
                log.info("Migration %s already applied", version)
                continue
            applied.append(version)
            log.info("Applied migration %s", version)
        return applied
