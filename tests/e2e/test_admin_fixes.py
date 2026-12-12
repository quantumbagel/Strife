"""Regressions: dbreset/update/uninstall guards, migrations behind PgBouncer,
per-plugin extras fallback, atomic emoji.yaml."""

from __future__ import annotations

import asyncio
import contextlib
import shutil
import subprocess
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import asyncpg
import pytest
from pydantic import ValidationError

import strife.persistence.migrator as migrator_mod
from strife.config.emoji import EmojiConfig, EmojiEntry, save_emoji_config
from strife.lifecycle.rematch import RematchOffer
from strife.persistence.migrator import _MIGRATION_LOCK_KEY, Migrator
from strife.persistence.pool import create_pool
from strife.persistence.repositories import (
    GuildRepository,
    LiveMatchStart,
    MatchPlayer,
    MatchRepository,
)
from strife.plugins.errors import PluginError
from strife.plugins.manager import PluginManager
from strife.replay.service import _ReplayCacheEntry
from strife.settings import Settings
from tests.harness.bot import REPO_ROOT, BotHarness
from tests.harness.operator import owner_command
from tests.harness.postgres import PostgresProvider

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

MIGRATIONS = REPO_ROOT / "migrations"


def _players() -> list[MatchPlayer]:
    return [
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


async def _store_live(pool, *, guild_id: int, thread_id: int) -> int:
    await GuildRepository(pool).upsert(guild_id)
    match_id, _code = await MatchRepository(pool).start_live(
        LiveMatchStart(
            code=None,
            game_key="tictactoe",
            guild_id=guild_id,
            thread_id=thread_id,
            seed=3,
            settings={},
            players=_players(),
            started_at=datetime.now(UTC),
        )
    )
    return match_id


async def _advisory_locks_held(conn: asyncpg.Connection) -> int:
    return await conn.fetchval(
        """
        SELECT count(*) FROM pg_locks
        WHERE locktype = 'advisory'
          AND ((objid::bigint) | ((classid::bigint) << 32)) = $1
        """,
        _MIGRATION_LOCK_KEY,
    )


# --- migrator ------------------------------------------------------------------


async def test_migrator_only_takes_transaction_scoped_locks(
    pg: PostgresProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PgBouncer transaction mode: no session lock/unlock pair that could split."""
    url = await pg.create_database()
    statements: list[str] = []
    real = migrator_mod.acquire_unbounded

    class _Recording:
        def __init__(self, conn: asyncpg.Connection) -> None:
            self._conn = conn

        async def execute(self, sql: str, *args: Any, **kwargs: Any) -> str:
            statements.append(sql)
            return await self._conn.execute(sql, *args, **kwargs)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._conn, name)

    @contextlib.asynccontextmanager
    async def _recording(pool):
        async with real(pool) as conn:
            yield _Recording(conn)

    monkeypatch.setattr(migrator_mod, "acquire_unbounded", _recording)
    try:
        pool = await create_pool(url, min_size=1, max_size=2)
        try:
            await Migrator(pool, MIGRATIONS).run()
            await Migrator(pool, MIGRATIONS).reset()
            async with pool.acquire() as conn:
                assert await _advisory_locks_held(conn) == 0
        finally:
            await pool.close()
    finally:
        await pg.drop_database(url)
    joined = "\n".join(statements)
    assert "pg_advisory_xact_lock" in joined
    assert "pg_advisory_lock(" not in joined
    assert "pg_advisory_unlock" not in joined


async def test_concurrent_migrators_serialize_and_apply_each_version_once(
    pg: PostgresProvider,
) -> None:
    url = await pg.create_database()
    try:
        pool = await create_pool(url, min_size=1, max_size=4)
        try:
            results = await asyncio.gather(
                *(Migrator(pool, MIGRATIONS).run() for _ in range(3))
            )
            expected = sorted(
                p.stem for p in MIGRATIONS.glob("*.sql") if p.name != "reset.sql"
            )
            applied = sorted(v for result in results for v in result)
            assert applied == expected
            async with pool.acquire() as conn:
                rows = await conn.fetch(
                    "SELECT version FROM schema_migrations ORDER BY version"
                )
            assert [r["version"] for r in rows] == expected
            assert await Migrator(pool, MIGRATIONS).run() == []
        finally:
            await pool.close()
    finally:
        await pg.drop_database(url)


async def test_reset_keeps_match_ids_counting_and_is_atomic(
    pg: PostgresProvider, tmp_path: Path
) -> None:
    url = await pg.create_database()
    migrations = tmp_path / "migrations"
    shutil.copytree(MIGRATIONS, migrations)
    try:
        pool = await create_pool(url, min_size=1, max_size=2)
        try:
            # Fresh database: reset with no matches table and no ids yet.
            await Migrator(pool, migrations).reset()
            first = await _store_live(pool, guild_id=1, thread_id=10)
            second = await _store_live(pool, guild_id=1, thread_id=11)
            assert second > first
            assert await MatchRepository(pool).count_live() == 2
            assert await MatchRepository(pool).count_live("tictactoe") == 2
            assert await MatchRepository(pool).count_live("chess") == 0

            await Migrator(pool, migrations).reset()
            assert await MatchRepository(pool).count_live() == 0
            after = await _store_live(pool, guild_id=1, thread_id=12)
            assert after > second, "match ids restarted after reset"

            # A failing migration rolls the whole reset back.
            (migrations / "9999_broken.sql").write_text(
                "SELECT 1/0;\n", encoding="utf-8"
            )
            with pytest.raises(asyncpg.DivisionByZeroError):
                await Migrator(pool, migrations).reset()
            assert await MatchRepository(pool).count_live() == 1
        finally:
            await pool.close()
    finally:
        await pg.drop_database(url)


# --- PgBouncer settings ---------------------------------------------------------


def test_pgbouncer_setting_requires_single_instance_off() -> None:
    with pytest.raises(ValidationError, match="STRIFE_SINGLE_INSTANCE=false"):
        Settings(
            _env_file=None,
            discord_token="t",
            database_url="postgresql://x",
            database_pgbouncer=True,
        )
    ok = Settings(
        _env_file=None,
        discord_token="t",
        database_url="postgresql://x",
        database_pgbouncer=True,
        single_instance=False,
    )
    assert ok.database_pgbouncer is True
    assert (
        Settings(
            _env_file=None, discord_token="t", database_url="postgresql://x"
        ).database_pgbouncer
        is False
    )


async def test_pgbouncer_pool_disables_statement_cache(pg: PostgresProvider) -> None:
    url = await pg.create_database()
    try:
        for pgbouncer, enabled in ((True, False), (False, True)):
            pool = await create_pool(url, min_size=1, max_size=2, pgbouncer=pgbouncer)
            try:
                async with pool.acquire() as conn:
                    assert conn._con._stmt_cache_enabled is enabled
                async with pool.acquire_unbounded() as conn:
                    assert conn._stmt_cache_enabled is enabled
            finally:
                await pool.close()
    finally:
        await pg.drop_database(url)


# --- strife/dbreset ---------------------------------------------------------------


async def test_dbreset_refuses_stored_live_match_and_pending_saves(
    harness: BotHarness,
) -> None:
    match_id = await _store_live(
        harness.bot.pool, guild_id=harness.guild_id, thread_id=987_654
    )
    refused = await owner_command(
        harness, "strife/dbreset confirm", contains="Not resetting"
    )
    assert "stored in the database" in refused
    assert await harness.db.fetchval("SELECT count(*) FROM matches") == 1
    assert not harness.bot.lobby.is_closing_game("tictactoe")

    await harness.db.execute(
        "UPDATE matches SET status = 'abandoned', ended_at = now() WHERE id = $1",
        match_id,
    )
    finalizer = harness.bot.finalizer
    finalizer._pending[match_id] = SimpleNamespace(task=None)
    try:
        refused = await owner_command(
            harness, "strife/dbreset confirm", contains="Not resetting"
        )
        assert "still saving" in refused
    finally:
        finalizer._pending.pop(match_id, None)

    resumer = harness.bot.live_resumer
    if resumer is not None:
        resumer._pending_threads.add(555)
        try:
            refused = await owner_command(
                harness, "strife/dbreset confirm", contains="Not resetting"
            )
            assert "waiting to resume" in refused
        finally:
            resumer._pending_threads.discard(555)

    await owner_command(harness, "strife/dbreset confirm", contains="Database reset")
    assert await harness.db.fetchval("SELECT count(*) FROM matches") == 0
    # Numbering continues: an old signed match id never names a new match.
    new_id = await _store_live(
        harness.bot.pool, guild_id=harness.guild_id, thread_id=987_655
    )
    assert new_id > match_id


async def test_dbreset_closes_rematch_offers_and_blocks_lobbies_while_running(
    harness: BotHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    rematch = harness.bot.lifecycle.rematch
    rematch._offers[4242] = RematchOffer(
        eligible={harness.alice.id}, game_key="tictactoe", guild_id=harness.guild_id
    )
    seen_closing: list[bool] = []
    real_reset = Migrator.reset

    async def _observing_reset(self) -> None:
        seen_closing.append(harness.bot.lobby.is_closing_game("tictactoe"))
        await real_reset(self)

    monkeypatch.setattr(Migrator, "reset", _observing_reset)
    reply = await owner_command(
        harness, "strife/dbreset confirm", contains="Database reset"
    )
    assert "Closed 1 open rematch offer" in reply
    assert rematch._offers == {}
    assert seen_closing == [True]
    assert not harness.bot.lobby.is_closing_game("tictactoe")


# --- strife/update -----------------------------------------------------------------


async def test_update_keeps_game_closed_for_the_whole_update(
    harness: BotHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = threading.Event()
    release = threading.Event()

    def _slow_update(key: str, ref: str | None) -> Any:
        started.set()
        release.wait(20)
        raise PluginError("simulated update failure")

    monkeypatch.setattr(harness.bot.plugin_manager, "update_from_git", _slow_update)
    await harness.owner.say(harness.games_channel_id, "strife/update tictactoe")
    await harness.wait_for(started.is_set, message="update never reached git")
    try:
        assert harness.bot.lobby.is_closing_game("tictactoe")
        await harness.alice.slash(
            "play", game="tictactoe", channel=harness.games_channel_id
        )
        await harness.settle()
        assert not harness.bot.sessions.lobbies, "lobby opened during update"
    finally:
        release.set()
    await harness.wait_for(
        lambda: not harness.bot.lobby.is_closing_game("tictactoe"),
        message="update never reopened the game",
    )
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    await harness.wait_for(
        lambda: len(harness.bot.sessions.lobbies) == 1,
        message="no lobby after the update ended",
    )


async def test_update_refused_by_open_lobby_reopens_the_game(
    harness: BotHarness,
) -> None:
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    await harness.wait_for(lambda: len(harness.bot.sessions.lobbies) == 1)
    await owner_command(harness, "strife/update tictactoe", contains="Cannot update")
    assert not harness.bot.lobby.is_closing_game("tictactoe")
    assert len(harness.bot.sessions.lobbies) == 1


# --- replay cache ---------------------------------------------------------------------


def _cache_entry(game_key: str, guild_id: int) -> _ReplayCacheEntry:
    return _ReplayCacheEntry(
        detail=SimpleNamespace(game_key=game_key, guild_id=guild_id), frames=[]
    )


async def test_uninstall_drops_that_games_cached_replays(harness: BotHarness) -> None:
    replay = harness.bot.replay
    replay._cache[9001] = _cache_entry("connect_four", harness.guild_id)
    replay._cache[9002] = _cache_entry("tictactoe", harness.guild_id)
    replay._autocomplete_cache[(1, 2)] = (0.0, [])
    await owner_command(
        harness, "strife/uninstall connect_four confirm", contains="Uninstalled"
    )
    assert 9001 not in replay._cache
    assert 9002 in replay._cache
    assert replay._autocomplete_cache == {}


# --- plugin extras --------------------------------------------------------------------


def _plugin(root: Path, key: str, deps: list[str]) -> None:
    dest = root / key
    dest.mkdir(parents=True)
    rendered = ", ".join(f'"{d}"' for d in deps)
    (dest / "plugin.toml").write_text(
        f'key = "{key}"\nversion = "1.0.0"\n'
        f'platform_version = "3.0.0"\ndependencies = [{rendered}]\n',
        encoding="utf-8",
    )


def _manager(tmp_path: Path) -> PluginManager:
    builtins = tmp_path / "builtins"
    builtins.mkdir()
    plugins = tmp_path / "plugins"
    _plugin(plugins, "goodone", ["strife-test-good-extra"])
    _plugin(plugins, "badone", ["strife-test-bad-extra"])
    config = tmp_path / "config"
    config.mkdir()
    return PluginManager(
        builtins_dir=builtins,
        plugins_dir=plugins,
        state_path=config / "plugins.yaml",
    )


def _fake_pip(calls: list[list[str]], *, timeout: bool = False):
    def run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        reqs = [c for c in cmd if c.startswith("strife-test-")]
        calls.append(reqs)
        if timeout:
            raise subprocess.TimeoutExpired(cmd, 1, output=b"", stderr=b"slow")
        if "strife-test-bad-extra" in reqs:
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="No matching distribution found"
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    return run


def test_one_bad_plugin_extra_only_skips_its_own_plugin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr("strife.plugins.deps.subprocess.run", _fake_pip(calls))
    manager = _manager(tmp_path)
    with pytest.raises(PluginError) as info:
        manager.ensure_dependencies()
    message = str(info.value)
    assert "badone" in message
    assert "goodone" not in message
    combined = sorted(["strife-test-bad-extra", "strife-test-good-extra"])
    assert sorted(calls[0]) == combined
    assert ["strife-test-good-extra"] in calls[1:]
    assert ["strife-test-bad-extra"] in calls[1:]
    assert len(calls) == 3


def test_pip_timeout_does_not_retry_per_plugin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(
        "strife.plugins.deps.subprocess.run", _fake_pip(calls, timeout=True)
    )
    with pytest.raises(PluginError, match="timed out"):
        _manager(tmp_path).ensure_dependencies()
    assert len(calls) == 1


# --- emoji.yaml ---------------------------------------------------------------------------


def test_emoji_yaml_written_atomically_and_only_when_changed(tmp_path: Path) -> None:
    path = tmp_path / "emoji.yaml"
    config = EmojiConfig(
        entries={"logo": EmojiEntry(fallback="🎲", id=None)}, path=path
    )
    assert save_emoji_config(config) is True
    before = path.stat()
    assert save_emoji_config(config) is False
    after = path.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)

    config.entries["logo"].id = 123
    assert save_emoji_config(config) is True
    assert "123" in path.read_text(encoding="utf-8")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["emoji.yaml"]
