"""At most one bot process serves a database (session-level advisory lock)."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
import time
import types
from pathlib import Path
from typing import Any

import pytest
import strife.persistence.instance_lock as lock_mod
from pydantic import ValidationError
from strife.persistence.instance_lock import (
    APPLICATION_NAME,
    INSTANCE_LOCK_KEY,
    InstanceLock,
)

from strife.config.errors import ConfigError
from strife.persistence.migrator import _MIGRATION_LOCK_KEY
from strife.settings import Settings, get_settings
from tests.harness.bot import BotHarness
from tests.harness.driver import click_tile, start_match, wait_resumed
from tests.harness.render import all_public_text, buttons

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

REPO_ROOT = Path(__file__).resolve().parents[2]
_TTT_WIN = ((0, 0), (1, 0), (1, 1), (2, 0), (2, 2))
_HELD = """
    locktype = 'advisory' AND granted AND objsubid = 1
    AND classid = $1::oid AND objid = $2::oid
    AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
"""


class _Logs(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())

    def saw(self, fragment: str) -> bool:
        return any(fragment in message for message in self.messages)


@pytest.fixture
def lock_logs():
    """The lock's own logger: ``configure_logging`` empties the root handlers on every boot."""
    logger = logging.getLogger("strife.persistence.instance_lock")
    handler = _Logs()
    logger.addHandler(handler)
    yield handler
    logger.removeHandler(handler)


async def _lock_holders(harness: BotHarness) -> list[int]:
    """Backend pids holding the instance lock in the test database."""
    rows = await harness.db.fetch(
        f"SELECT pid FROM pg_locks WHERE {_HELD}",
        INSTANCE_LOCK_KEY >> 32,
        INSTANCE_LOCK_KEY & 0xFFFF_FFFF,
    )
    return [int(row["pid"]) for row in rows]


async def _lock_backends(harness: BotHarness) -> list[int]:
    rows = await harness.db.fetch(
        "SELECT pid FROM pg_stat_activity "
        "WHERE datname = current_database() AND application_name = $1",
        APPLICATION_NAME,
    )
    return [int(row["pid"]) for row in rows]


async def _only_backend(harness: BotHarness, pid: int) -> bool:
    return await _lock_backends(harness) == [pid]


async def _kill_lock_backend(harness: BotHarness) -> None:
    for pid in await _lock_backends(harness):
        await harness.db.execute("SELECT pg_terminate_backend($1)", pid)


async def _board_for(harness: BotHarness, thread_id: int) -> dict[str, Any]:
    async def _ready() -> bool:
        row = await harness.match_row(thread_id=thread_id)
        if row is None or not row["board_message_id"]:
            return False
        return harness.discord.get_message(int(row["board_message_id"])) is not None

    await harness.wait_for(_ready, message=f"no board for thread {thread_id}")
    row = await harness.match_row(thread_id=thread_id)
    assert row is not None
    payload = harness.discord.get_message(int(row["board_message_id"]))
    assert payload is not None
    return payload


async def _live_match(harness: BotHarness, *, played: int = 2) -> tuple[Any, int]:
    """A tic-tac-toe match with the first *played* winning-line moves made."""
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = await _board_for(harness, thread.id)
    for i, (col, row) in enumerate(_TTT_WIN[:played]):
        actor = harness.alice if i % 2 == 0 else harness.bob
        board = await click_tile(actor, board, col, row)
    match = await harness.match_row(thread_id=thread.id)
    assert match is not None and match["status"] == "live"
    return thread, int(match["id"])


async def _play_on(
    harness: BotHarness, thread_id: int, match_id: int, *, played: int
) -> None:
    """Make the remaining winning-line moves and check the match finished cleanly."""
    board = await _board_for(harness, thread_id)

    def _clickable() -> bool:
        payload = harness.discord.get_message(int(board["id"]))
        return payload is not None and any(
            (b.source or "").startswith("tile_") and not b.disabled
            for b in buttons(payload)
        )

    await harness.wait_for(_clickable, message="board never became clickable")
    for i, (col, row) in enumerate(_TTT_WIN[played:], start=played):
        actor = harness.alice if i % 2 == 0 else harness.bob
        board = await click_tile(actor, board, col, row)
    await harness.wait_status(match_id, "completed")
    indexes = [int(m["turn_index"]) for m in await harness.moves(match_id)]
    assert indexes == list(range(indexes[0], indexes[0] + len(indexes))), indexes
    tiles = [m["source"] for m in await harness.moves(match_id)]
    assert [t for t in tiles if str(t).startswith("tile_")] == [
        f"tile_{c}{r}" for c, r in _TTT_WIN
    ]


async def _stop_first_bot(harness: BotHarness) -> None:
    await harness.bot.close()
    await harness._session.close()


# --- a second process is refused ----------------------------------------------


async def test_second_bot_is_refused_while_the_first_runs(
    harness: BotHarness, lock_logs: _Logs
) -> None:
    thread, match_id = await _live_match(harness)
    [holder] = await _lock_holders(harness)

    started = time.monotonic()
    with pytest.raises(ConfigError) as refused:
        await harness.boot_second_bot(single_instance_wait=1.0)
    waited = time.monotonic() - started

    assert 1.0 <= waited < 10.0
    reason = str(refused.value)
    assert "Another Strife process" in reason
    assert "STRIFE_SINGLE_INSTANCE" in reason
    assert lock_logs.saw("waiting up to")
    assert "\n" not in reason

    # The refused process took nothing over and left no connection behind.
    assert await _lock_holders(harness) == [holder]
    await harness.wait_for(
        lambda: _only_backend(harness, holder), message="refused bot left a connection"
    )
    assert not harness.shows(
        all_public_text(harness, thread.id), "match.session_resumed"
    )
    # The first bot keeps serving: its moves are stored in order, with no conflict.
    await _play_on(harness, thread.id, match_id, played=2)


async def test_refused_bot_does_not_migrate_the_database(
    harness: BotHarness, tmp_path
) -> None:
    # A newer build pointed at a database another process is serving (a laptop
    # on the production URL) must not change the schema under it.
    newer = tmp_path / "newer_migrations"
    newer.mkdir()
    for path in Path(harness.bot.settings.migrations_dir).glob("*.sql"):
        (newer / path.name).write_text(path.read_text("utf-8"), encoding="utf-8")
    (newer / "9999_refused_probe.sql").write_text(
        "CREATE TABLE refused_probe (id INT PRIMARY KEY);\n", encoding="utf-8"
    )

    with pytest.raises(ConfigError):
        await harness.boot_second_bot(single_instance_wait=0.5, migrations_dir=newer)

    assert await harness.db.fetchval("SELECT to_regclass('refused_probe')") is None
    assert not await harness.db.fetchval(
        "SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE version = $1)",
        "9999_refused_probe",
    )


async def test_refusal_exits_with_status_1_and_a_short_message(
    harness: BotHarness, monkeypatch, capsys, tmp_path
) -> None:
    import strife.__main__ as strife_main
    from strife.bot import StrifeBot

    async def _no_discord_login(self, token: str) -> None:
        await self.setup_hook()

    monkeypatch.setattr(StrifeBot, "login", _no_discord_login)
    monkeypatch.setattr(
        "asyncio.unix_events._UnixSelectorEventLoop.add_signal_handler",
        lambda *args, **kwargs: None,
    )
    monkeypatch.chdir(tmp_path)
    for name, value in {
        "DISCORD_TOKEN": "tok-SECRET-0123456789",
        "DATABASE_URL": harness.database_url,
        "SINGLE_INSTANCE_WAIT": "0.5",
        "MIGRATIONS_DIR": str(REPO_ROOT / "migrations"),
        "CONFIG_DIR": str(harness.config_dir),
        "PLUGINS_DIR": str(harness.plugins_dir),
        "LOG_LEVEL": "WARNING",
    }.items():
        monkeypatch.setenv(f"STRIFE_{name}", value)
    get_settings.cache_clear()

    def _main() -> object:
        try:
            strife_main.main()
        except SystemExit as exc:
            assert exc.__cause__ is None
            return exc.code
        return None

    code = await asyncio.to_thread(_main)
    get_settings.cache_clear()
    out = capsys.readouterr().out
    assert code == 1
    assert "Another Strife process" in out
    assert "Traceback" not in out
    assert "tok-SECRET-0123456789" not in out


# --- a successor takes over ---------------------------------------------------


async def test_waiting_bot_takes_over_and_resumes_the_live_match(
    harness: BotHarness, lock_logs: _Logs, monkeypatch
) -> None:
    monkeypatch.setattr(lock_mod, "_POLL_SECONDS", 0.1)
    thread, match_id = await _live_match(harness)
    board_id = int((await harness.match_row(thread_id=thread.id))["board_message_id"])

    waiting = asyncio.create_task(harness.boot_second_bot(single_instance_wait=30.0))
    try:
        await harness.wait_for(
            lambda: lock_logs.saw("waiting up to"), message="no waiting notice"
        )
        await asyncio.sleep(0.5)
        assert not waiting.done(), "the second bot started while the first still ran"
        assert not harness.shows(
            all_public_text(harness, thread.id), "match.session_resumed"
        )

        await _stop_first_bot(harness)
        second = await asyncio.wait_for(waiting, timeout=15.0)
    except BaseException:
        waiting.cancel()
        raise
    await harness.adopt(second)

    assert await _lock_holders(harness) == await _lock_backends(harness) != []
    await wait_resumed(harness, thread.id)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and int(row["board_message_id"]) == board_id
    await _play_on(harness, thread.id, match_id, played=2)


async def test_new_bot_takes_over_at_once_after_a_clean_shutdown(
    harness: BotHarness,
) -> None:
    thread, match_id = await _live_match(harness)
    await _stop_first_bot(harness)
    assert await _lock_holders(harness) == []

    second = await harness.boot_second_bot(single_instance_wait=0)
    await harness.adopt(second)

    assert len(await _lock_holders(harness)) == 1
    await wait_resumed(harness, thread.id)
    await _play_on(harness, thread.id, match_id, played=2)


async def test_lock_is_released_after_matches_are_paused_and_before_the_pool_closes(
    harness: BotHarness, monkeypatch
) -> None:
    thread, _match_id = await _live_match(harness)
    seen: dict[str, Any] = {}
    real_release = InstanceLock.release

    async def _spy(self: InstanceLock) -> None:
        row = await harness.match_row(thread_id=thread.id)
        seen["status"] = row["status"]
        seen["paused"] = harness.shows(
            all_public_text(harness, thread.id), "match.session_paused"
        )
        seen["holders"] = await _lock_holders(harness)
        seen["pool_open"] = not harness.bot.pool._inner._closed
        await real_release(self)

    monkeypatch.setattr(InstanceLock, "release", _spy)
    await harness.bot.close()

    assert seen["paused"], "the lock was released before the match was paused"
    assert seen["status"] == "live"
    assert len(seen["holders"]) == 1
    assert seen["pool_open"]
    assert await _lock_holders(harness) == []


async def test_killed_process_frees_the_lock(boot, tmp_path) -> None:
    """A process that dies without closing: PostgreSQL ends its session and drops the lock."""
    harness = await boot(settings_overrides={"single_instance": False})
    script = (
        "import asyncio, sys\n"
        "from strife.persistence.instance_lock import InstanceLock\n"
        "from strife.persistence.pool import create_pool\n"
        "async def main():\n"
        "    pool = await create_pool(sys.argv[1], min_size=1, max_size=1)\n"
        "    lock = InstanceLock(pool, on_lost=lambda reason: None)\n"
        "    await lock.acquire(0)\n"
        "    print('held', flush=True)\n"
        "    await asyncio.sleep(3600)\n"
        "asyncio.run(main())\n"
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        harness.database_url,
        cwd=REPO_ROOT,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        line = await asyncio.wait_for(proc.stdout.readline(), timeout=30.0)
        assert line.strip() == b"held"
        assert len(await _lock_holders(harness)) == 1
        with pytest.raises(ConfigError):
            await harness.boot_second_bot(
                single_instance=True, single_instance_wait=0.5
            )

        proc.send_signal(signal.SIGKILL)
        await proc.wait()
        await harness.wait_for(
            lambda: _no_holders(harness), message="lock outlived its process"
        )
        second = await harness.boot_second_bot(
            single_instance=True, single_instance_wait=10.0
        )
        await second.close()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def _no_holders(harness: BotHarness) -> bool:
    return await _lock_holders(harness) == []


async def _no_backends(harness: BotHarness) -> bool:
    return await _lock_backends(harness) == []


# --- the lock connection is lost while running --------------------------------


async def test_lock_connection_killed_while_alone_is_recovered(
    harness: BotHarness, monkeypatch, lock_logs: _Logs
) -> None:
    monkeypatch.setattr(lock_mod, "_RECONNECT_INITIAL_SECONDS", 0.05)
    thread, match_id = await _live_match(harness)
    [before] = await _lock_holders(harness)

    await _kill_lock_backend(harness)
    await harness.wait_for(
        lambda: _holder_changed(harness, before), message="lock was never retaken"
    )

    bot = harness.bot
    assert bot.instance_lock.fenced is None and not bot.is_closed()
    assert lock_logs.saw("Lost the instance lock connection")
    # Still serving, and still exclusive.
    await _play_on(harness, thread.id, match_id, played=2)
    with pytest.raises(ConfigError):
        await harness.boot_second_bot(single_instance_wait=0.3)


async def _holder_changed(harness: BotHarness, old_pid: int) -> bool:
    holders = await _lock_holders(harness)
    return len(holders) == 1 and holders[0] != old_pid


async def test_every_connection_dropped_like_a_database_restart(
    harness: BotHarness, monkeypatch
) -> None:
    monkeypatch.setattr(lock_mod, "_RECONNECT_INITIAL_SECONDS", 0.05)
    thread, match_id = await _live_match(harness)
    [before] = await _lock_holders(harness)

    assert await harness.terminate_bot_backends() >= 2
    await harness.wait_for(
        lambda: _holder_changed(harness, before), message="lock was never retaken"
    )

    assert harness.bot.instance_lock.fenced is None
    await _play_on(harness, thread.id, match_id, played=2)


async def test_bot_stops_without_writing_when_another_process_takes_the_lock(
    harness: BotHarness, monkeypatch, lock_logs: _Logs
) -> None:
    thread, match_id = await _live_match(harness)
    moves_before = len(await harness.moves(match_id))
    texts_before = all_public_text(harness, thread.id)
    real_connect = InstanceLock._connect

    async def _slow_connect(self: InstanceLock) -> None:
        await asyncio.sleep(0.6)  # time for the other process to get in first
        await real_connect(self)

    monkeypatch.setattr(InstanceLock, "_connect", _slow_connect)
    bot = harness.bot

    await _kill_lock_backend(harness)
    # The other process; harness.db stands in for it.
    deadline = time.monotonic() + 5.0
    while not await harness.db.fetchval(
        "SELECT pg_try_advisory_lock($1)", INSTANCE_LOCK_KEY
    ):
        assert time.monotonic() < deadline, "lock was never freed"
        await asyncio.sleep(0.005)

    await harness.wait_for(
        bot.is_closed, message="bot kept running as a second instance"
    )
    assert bot.instance_lock.fenced is not None
    assert lock_logs.saw("took over this database")

    # It wrote nothing on the way out: no pause, no moves, the match stays live.
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    assert len(await harness.moves(match_id)) == moves_before
    assert all_public_text(harness, thread.id) == texts_before
    assert not harness.shows(
        all_public_text(harness, thread.id), "match.session_paused"
    )
    # The other process still has the lock; nothing of ours is left on the server.
    assert len(await _lock_holders(harness)) == 1
    await harness.wait_for(
        lambda: _no_backends(harness), message="our lock connection is still open"
    )
    assert await harness.db.fetchval("SELECT pg_advisory_unlock($1)", INSTANCE_LOCK_KEY)

    # A successor resumes the match it left behind.
    second = await harness.boot_second_bot(single_instance_wait=5.0)
    await harness.adopt(second)
    await wait_resumed(harness, thread.id)
    await _play_on(harness, thread.id, match_id, played=2)


def test_fenced_bot_exits_with_status_1_and_its_message(
    monkeypatch, capsys, tmp_path
) -> None:
    import strife.__main__ as strife_main

    reason = "Another Strife process took over this database."

    class _StoppedBot:
        def __init__(self, settings: Settings) -> None:
            self.instance_lock = types.SimpleNamespace(fenced=reason)

        async def __aenter__(self) -> _StoppedBot:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        async def start(self, token: str) -> None:
            return None

    monkeypatch.setattr(strife_main, "StrifeBot", _StoppedBot)
    monkeypatch.setattr(
        "asyncio.unix_events._UnixSelectorEventLoop.add_signal_handler",
        lambda *args, **kwargs: None,
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("STRIFE_DISCORD_TOKEN", "tok")
    monkeypatch.setenv("STRIFE_DATABASE_URL", "postgresql://u:p@127.0.0.1:1/x")
    get_settings.cache_clear()
    try:
        with pytest.raises(SystemExit) as stopped:
            strife_main.main()
    finally:
        get_settings.cache_clear()
        root = logging.getLogger()
        root.handlers.clear()
        root.setLevel(logging.WARNING)
    assert stopped.value.code == 1
    assert stopped.value.__cause__ is None
    out = capsys.readouterr().out
    assert reason in out
    assert "Traceback" not in out


async def test_heartbeat_keeps_the_lock_connection_busy(boot, monkeypatch) -> None:
    monkeypatch.setattr(lock_mod, "_HEARTBEAT_SECONDS", 0.1)
    harness = await boot()
    [pid] = await _lock_holders(harness)

    await asyncio.sleep(0.8)

    assert await _lock_holders(harness) == [pid]
    idle = await harness.db.fetchval(
        "SELECT extract(epoch FROM now() - state_change) FROM pg_stat_activity "
        "WHERE pid = $1",
        pid,
    )
    assert idle < 0.5, f"the lock connection sat idle for {idle:.2f}s"


async def test_bot_retakes_the_lock_from_its_own_lingering_session(
    boot, monkeypatch
) -> None:
    """A heartbeat can give up on a connection the server has not dropped yet."""
    monkeypatch.setattr(lock_mod, "_HEARTBEAT_SECONDS", 0.2)
    monkeypatch.setattr(lock_mod, "_RECONNECT_INITIAL_SECONDS", 0.05)
    harness = await boot()
    [old_pid] = await _lock_holders(harness)

    parked: list[Any] = []
    real_discard = InstanceLock._discard
    real_still_held = InstanceLock._still_held

    def _leaky_discard(self: InstanceLock) -> None:
        if self._conn is not None and not parked:
            parked.append(self._conn)  # the server keeps this session alive
            self._conn = None
        else:
            real_discard(self)

    async def _one_failed_heartbeat(self: InstanceLock) -> bool:
        if not parked:
            return False
        return await real_still_held(self)

    monkeypatch.setattr(InstanceLock, "_discard", _leaky_discard)
    monkeypatch.setattr(InstanceLock, "_still_held", _one_failed_heartbeat)

    await harness.wait_for(
        lambda: _holder_changed(harness, old_pid), message="lock was never retaken"
    )
    assert harness.bot.instance_lock.fenced is None
    assert not harness.bot.is_closed()
    await harness.wait_for(parked[0].is_closed, message="old session was not ended")


# --- the guard can be switched off --------------------------------------------


async def test_guard_off_takes_no_lock_and_allows_a_second_process(
    boot,
) -> None:
    harness = await boot(settings_overrides={"single_instance": False})
    assert harness.bot.instance_lock is None
    assert await _lock_holders(harness) == []
    assert await _lock_backends(harness) == []

    second = await harness.boot_second_bot()
    try:
        assert second.instance_lock is None
        assert await _lock_backends(harness) == []
    finally:
        await second.close()


async def test_guard_off_in_one_process_does_not_wait_for_the_lock(
    harness: BotHarness,
) -> None:
    assert len(await _lock_holders(harness)) == 1
    started = time.monotonic()
    second = await harness.boot_second_bot(single_instance=False)
    try:
        assert second.instance_lock is None
        assert time.monotonic() - started < 5.0
        assert len(await _lock_holders(harness)) == 1
    finally:
        await second.close()


# --- settings and the other lock ----------------------------------------------


def _clear_strife_env(monkeypatch) -> None:
    for name in list(os.environ):
        if name.startswith("STRIFE_"):
            monkeypatch.delenv(name)


def test_defaults_wait_longer_than_the_stop_grace_period(monkeypatch) -> None:
    _clear_strife_env(monkeypatch)
    settings = Settings(
        _env_file=None, discord_token="t", database_url="postgresql://x"
    )
    assert settings.single_instance is True
    # docker-compose.yml: stop_grace_period 45s, after which the old process is killed.
    assert settings.single_instance_wait > 45.0


def test_settings_read_the_environment_and_reject_a_negative_wait(monkeypatch) -> None:
    _clear_strife_env(monkeypatch)
    monkeypatch.setenv("STRIFE_SINGLE_INSTANCE", "false")
    monkeypatch.setenv("STRIFE_SINGLE_INSTANCE_WAIT", "0")
    settings = Settings(
        _env_file=None, discord_token="t", database_url="postgresql://x"
    )
    assert settings.single_instance is False
    assert settings.single_instance_wait == 0
    monkeypatch.setenv("STRIFE_SINGLE_INSTANCE_WAIT", "-1")
    with pytest.raises(ValidationError):
        Settings(_env_file=None, discord_token="t", database_url="postgresql://x")


def test_the_instance_lock_has_a_key_of_its_own() -> None:
    assert INSTANCE_LOCK_KEY != _MIGRATION_LOCK_KEY
    assert 0 < INSTANCE_LOCK_KEY < 2**63


async def test_dbreset_and_migrations_do_not_wait_on_the_instance_lock(
    harness: BotHarness,
) -> None:
    from tests.harness.operator import owner_command

    assert len(await _lock_holders(harness)) == 1
    await owner_command(harness, "strife/dbreset confirm", contains="Database reset")
    # The reset ran on this process's say-so and left its lock alone.
    assert len(await _lock_holders(harness)) == 1
    await harness.restart()
    assert len(await _lock_holders(harness)) == 1
