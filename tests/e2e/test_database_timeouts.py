"""Bounded database calls and a final save that outlasts a short outage."""

from __future__ import annotations

import asyncio
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path

import asyncpg
import pytest

import strife.session.lifecycle as lifecycle_mod
from strife.persistence.migrator import _MIGRATION_LOCK_KEY, Migrator
from strife.persistence.pool import (
    create_pool,
    is_connection_failure,
    is_retryable_db_failure,
)
from strife.persistence.repositories import (
    FinishedMatch,
    GuildRepository,
    LiveMatchStart,
    MatchPlayer,
    MatchRepository,
    UserRepository,
)
from tests.harness.bot import REPO_ROOT, BotHarness
from tests.harness.driver import assert_released, click_tile, start_match
from tests.harness.postgres import PostgresProvider
from tests.harness.render import all_public_text, tictactoe_board

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

_WIN = ((0, 0), (1, 0), (1, 1), (2, 0), (2, 2))
_SLOW_MIGRATION = "9999_slow_test"

# Postgres answers "the database system is starting up" (57P03) while it
# restarts. Raised from a trigger so only finish() (status leaving live) sees it.
_RESTARTING_TRIGGER = """
CREATE OR REPLACE FUNCTION strife_db_restarting() RETURNS trigger AS $$
BEGIN
  IF NEW.status IS DISTINCT FROM OLD.status AND OLD.status = 'live' THEN
    RAISE EXCEPTION 'the database system is starting up' USING ERRCODE = '57P03';
  END IF;
  RETURN NEW;
END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS strife_db_restarting ON matches;
CREATE TRIGGER strife_db_restarting
BEFORE UPDATE ON matches
FOR EACH ROW EXECUTE FUNCTION strife_db_restarting();
"""


async def _play_to_last_move(harness: BotHarness, thread_id: int) -> dict:
    board = tictactoe_board(harness, thread_id)
    actors = (harness.alice, harness.bob)
    for i, (col, row) in enumerate(_WIN[:-1]):
        board = await click_tile(actors[i % 2], board, col, row)
    return board


def _migrations_with_slow_step(dest: Path, seconds: float) -> Path:
    shutil.copytree(REPO_ROOT / "migrations", dest)
    (dest / f"{_SLOW_MIGRATION}.sql").write_text(
        f"SELECT pg_sleep({seconds});\n", encoding="utf-8"
    )
    return dest


# --- pool wrapper against the test Postgres -----------------------------------


async def test_query_past_command_timeout_raises_and_is_cancelled(
    pg: PostgresProvider,
) -> None:
    url = await pg.create_database()
    try:
        pool = await create_pool(
            url, min_size=1, max_size=2, command_timeout=0.5, acquire_timeout=5.0
        )
        try:
            started = time.monotonic()
            with pytest.raises(TimeoutError) as info:
                async with pool.acquire() as conn:
                    await conn.execute("SELECT pg_sleep(30)")
            assert time.monotonic() - started < 5.0
            # Flows into the discard-and-retry path the writer and finalize use.
            assert is_connection_failure(info.value)
            assert is_retryable_db_failure(info.value)

            watcher = await asyncpg.connect(url)
            try:
                deadline = time.monotonic() + 5.0
                while True:
                    running = await watcher.fetchval(
                        """
                        SELECT count(*) FROM pg_stat_activity
                        WHERE datname = current_database()
                          AND pid <> pg_backend_pid()
                          AND state = 'active'
                          AND query LIKE '%pg_sleep(30)%'
                        """
                    )
                    if running == 0:
                        break
                    assert time.monotonic() < deadline, (
                        "timed-out query still running on the server"
                    )
                    await asyncio.sleep(0.1)
            finally:
                await watcher.close()

            async with pool.acquire() as conn:
                assert await conn.fetchval("SELECT 1") == 1
        finally:
            await pool.close()
    finally:
        await pg.drop_database(url)


async def test_exhausted_pool_acquire_times_out(pg: PostgresProvider) -> None:
    url = await pg.create_database()
    try:
        pool = await create_pool(
            url, min_size=1, max_size=1, command_timeout=5.0, acquire_timeout=0.3
        )
        try:
            async with pool.acquire() as held:
                started = time.monotonic()
                with pytest.raises(TimeoutError) as info:
                    async with pool.acquire():
                        pass
                assert time.monotonic() - started < 3.0
                assert is_retryable_db_failure(info.value)
                assert await held.fetchval("SELECT 1") == 1
            async with pool.acquire() as conn:
                assert await conn.fetchval("SELECT 1") == 1
        finally:
            await pool.close()
    finally:
        await pg.drop_database(url)


async def test_migrations_and_reset_outlast_a_short_command_timeout(
    pg: PostgresProvider, tmp_path: Path
) -> None:
    url = await pg.create_database()
    migrations = _migrations_with_slow_step(tmp_path / "migrations", 1.0)
    try:
        pool = await create_pool(
            url, min_size=1, max_size=2, command_timeout=0.3, acquire_timeout=5.0
        )
        try:
            # Another process holds the migration lock past the command timeout.
            other = await asyncpg.connect(url)
            try:
                await other.execute("SELECT pg_advisory_lock($1)", _MIGRATION_LOCK_KEY)
                run = asyncio.create_task(Migrator(pool, migrations).run())
                await asyncio.sleep(1.0)
                assert not run.done()
                await other.execute(
                    "SELECT pg_advisory_unlock($1)", _MIGRATION_LOCK_KEY
                )
                applied = await asyncio.wait_for(run, timeout=30.0)
            finally:
                await other.close()
            assert _SLOW_MIGRATION in applied

            await Migrator(pool, migrations).reset()
            async with pool.acquire() as conn:
                versions = {
                    r["version"]
                    for r in await conn.fetch("SELECT version FROM schema_migrations")
                }
            assert _SLOW_MIGRATION in versions
        finally:
            await pool.close()
    finally:
        await pg.drop_database(url)


async def test_uninstall_deletes_outlast_a_short_command_timeout(
    pg: PostgresProvider,
) -> None:
    url = await pg.create_database()
    try:
        pool = await create_pool(
            url, min_size=1, max_size=2, command_timeout=0.3, acquire_timeout=5.0
        )
        try:
            await Migrator(pool, REPO_ROOT / "migrations").run()
            async with pool.acquire() as conn:
                await conn.execute(
                    """
                    CREATE FUNCTION strife_slow_delete() RETURNS trigger AS $$
                    BEGIN PERFORM pg_sleep(1); RETURN NULL; END;
                    $$ LANGUAGE plpgsql;
                    CREATE TRIGGER slow_matches BEFORE DELETE ON matches
                    FOR EACH STATEMENT EXECUTE FUNCTION strife_slow_delete();
                    CREATE TRIGGER slow_stats BEFORE DELETE ON user_game_stats
                    FOR EACH STATEMENT EXECUTE FUNCTION strife_slow_delete();
                    """
                )
            assert await MatchRepository(pool).delete_for_game("tictactoe") == 0
            assert await UserRepository(pool).delete_stats_for_game("tictactoe") == 0
        finally:
            await pool.close()
    finally:
        await pg.drop_database(url)


async def test_repeated_finish_after_a_lost_commit_reply_is_idempotent(
    pg: PostgresProvider,
) -> None:
    url = await pg.create_database()
    try:
        pool = await create_pool(url, min_size=1, max_size=2)
        try:
            await Migrator(pool, REPO_ROOT / "migrations").run()
            await GuildRepository(pool).upsert(1)
            matches = MatchRepository(pool)
            players = [
                MatchPlayer(
                    seat_index=seat,
                    user_id=1000 + seat,
                    is_bot=False,
                    bot_difficulty=None,
                    display_name=f"p{seat}",
                    role_key=None,
                    result=None,
                )
                for seat in (0, 1)
            ]
            match_id, code = await matches.start_live(
                LiveMatchStart(
                    code=None,
                    game_key="tictactoe",
                    guild_id=1,
                    thread_id=2,
                    seed=3,
                    settings={},
                    players=players,
                    started_at=datetime.now(UTC),
                )
            )
            record = FinishedMatch(
                code=code,
                game_key="tictactoe",
                guild_id=1,
                thread_id=2,
                seed=3,
                settings={},
                status="completed",
                outcome={},
                total_turns=0,
                players=[
                    MatchPlayer(**{**p.__dict__, "result": r})
                    for p, r in zip(players, ("win", "loss"), strict=True)
                ],
                moves=[],
                ended_at=datetime.now(UTC),
                match_id=match_id,
            )
            # The first commit lands; the retry must not fail or count stats twice.
            assert await matches.finish(record) == (match_id, code)
            assert await matches.finish(record) == (match_id, code)
            async with pool.acquire() as conn:
                played = await conn.fetch(
                    "SELECT played FROM user_game_stats WHERE game_key = 'tictactoe'"
                )
            assert sorted(r["played"] for r in played) == [1, 1]

            # A different finish of a row that already left live still fails.
            other = FinishedMatch(**{**record.__dict__, "ended_at": datetime.now(UTC)})
            with pytest.raises(RuntimeError):
                await matches.finish(other)
        finally:
            await pool.close()
    finally:
        await pg.drop_database(url)


# --- through the bot ----------------------------------------------------------


async def test_final_save_outlasts_a_database_restart_longer_than_four_seconds(
    harness: BotHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Keep the real one-minute window; only shorten the gap between attempts.
    monkeypatch.setattr(lifecycle_mod, "_FINAL_SAVE_MAX_DELAY_SECONDS", 1.0)
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = await _play_to_last_move(harness, thread.id)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])

    await harness.db.execute(_RESTARTING_TRIGGER)
    killed = await harness.terminate_bot_backends()
    assert killed >= 1
    await click_tile(harness.alice, board, *_WIN[-1])
    # Longer than the old 1s + 3s of retries.
    await asyncio.sleep(6.0)
    during = await harness.match_row(match_id=match_id)
    assert during is not None and during["status"] == "live"
    assert not harness.shows(all_public_text(harness, thread.id), "match.save_failed")

    await harness.db.execute("DROP TRIGGER strife_db_restarting ON matches")
    finished = await harness.wait_status(match_id, "completed", timeout=20.0)
    assert finished["status"] == "completed"
    results = await harness.player_results(match_id)
    assert results[harness.alice.id] == "win"
    assert results[harness.bob.id] == "loss"
    assert not harness.shows(all_public_text(harness, thread.id), "match.save_failed")
    await assert_released(harness, harness.alice, harness.bob)


async def test_final_save_blocked_by_a_lock_gives_up_instead_of_hanging(
    boot, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lifecycle_mod, "_FINAL_SAVE_RETRY_SECONDS", 3.0)
    harness: BotHarness = await boot(
        settings_overrides={"database_command_timeout": 1.0}
    )
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = await _play_to_last_move(harness, thread.id)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])

    # A stuck transaction holds the match row; finish() would wait on it forever.
    holder = await asyncpg.connect(harness.database_url)
    try:
        lock = holder.transaction()
        await lock.start()
        await holder.execute("SELECT 1 FROM matches WHERE id = $1 FOR UPDATE", match_id)
        await click_tile(harness.alice, board, *_WIN[-1])
        await harness.wait_for(
            lambda: harness.shows(
                all_public_text(harness, thread.id), "match.save_failed"
            ),
            timeout=45.0,
            message="final save hung on a locked row instead of giving up",
        )
        await assert_released(harness, harness.alice, harness.bob)
        await lock.rollback()
    finally:
        await holder.close()
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"


async def test_boot_migrates_past_a_short_command_timeout(boot, tmp_path: Path) -> None:
    migrations = _migrations_with_slow_step(tmp_path / "slow_migrations", 2.0)
    harness: BotHarness = await boot(
        settings_overrides={
            "database_command_timeout": 1.0,
            "migrations_dir": migrations,
        }
    )
    versions = {
        r["version"]
        for r in await harness.db.fetch("SELECT version FROM schema_migrations")
    }
    assert _SLOW_MIGRATION in versions
    # The configured timeout does apply to ordinary pooled queries.
    assert harness.bot.pool is not None
    with pytest.raises(TimeoutError):
        async with harness.bot.pool.acquire() as conn:
            await conn.execute("SELECT pg_sleep(5)")


async def test_next_boot_records_a_completed_match_whose_final_save_failed(
    harness: BotHarness,
) -> None:
    """Documents the resume path: the stored log replays to the same result."""
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = await _play_to_last_move(harness, thread.id)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    await harness.db.execute(
        """
        CREATE OR REPLACE FUNCTION strife_deny_finish() RETURNS trigger AS $$
        BEGIN
          IF NEW.status IS DISTINCT FROM OLD.status AND OLD.status = 'live' THEN
            RAISE EXCEPTION 'finish denied';
          END IF;
          RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        CREATE TRIGGER strife_deny_finish
        BEFORE UPDATE ON matches
        FOR EACH ROW EXECUTE FUNCTION strife_deny_finish();
        """
    )
    await click_tile(harness.alice, board, *_WIN[-1])
    await harness.wait_for(
        lambda: harness.shows(all_public_text(harness, thread.id), "match.save_failed"),
        timeout=10.0,
        message="save_failed never posted",
    )
    await harness.db.execute("DROP TRIGGER strife_deny_finish ON matches")

    await asyncio.wait_for(harness.restart(), timeout=30.0)
    finished = await harness.wait_status(match_id, "completed", timeout=20.0)
    assert finished["status"] == "completed"
    results = await harness.player_results(match_id)
    assert results[harness.alice.id] == "win"
    assert results[harness.bob.id] == "loss"
    await assert_released(harness, harness.alice, harness.bob)
