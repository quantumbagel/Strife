from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from filelock import FileLock

from strife.engine.players import set_mention_formatter
from tests.harness.bot import BotHarness, configure_games, write_fast_timeouts
from tests.harness.postgres import PostgresProvider

_PG_STATE_NAME = "strife-postgres.json"


def _fail_on_unconsumed_faults(harness: BotHarness) -> None:
    leftover = harness.discord.unconsumed_faults()
    if leftover:
        pytest.fail(f"fail_next faults never fired: {leftover}", pytrace=False)


def _pg_state_path(tmp_path_factory) -> Path:
    return tmp_path_factory.getbasetemp().parent / _PG_STATE_NAME


def _remove_docker_container(container_id: str | None) -> None:
    if not container_id:
        return
    subprocess.run(
        ["docker", "rm", "-f", container_id],
        check=False,
        capture_output=True,
    )


@pytest.fixture(scope="session")
def pg(tmp_path_factory) -> PostgresProvider:
    """Session Postgres: env URL, or one Docker container shared by xdist workers."""
    if os.environ.get("STRIFE_TEST_DATABASE_URL"):
        provider = PostgresProvider.start()
        try:
            yield provider
        finally:
            provider.stop()
        return

    state_path = _pg_state_path(tmp_path_factory)
    lock = FileLock(str(state_path) + ".lock")
    with lock:
        if state_path.is_file():
            data = json.loads(state_path.read_text(encoding="utf-8"))
            data["refs"] = int(data.get("refs") or 0) + 1
            state_path.write_text(json.dumps(data), encoding="utf-8")
            provider = PostgresProvider(admin_url=data["url"], container_id=None)
        else:
            provider = PostgresProvider.start()
            state_path.write_text(
                json.dumps(
                    {
                        "url": provider.admin_url,
                        "container_id": provider.container_id,
                        "refs": 1,
                    }
                ),
                encoding="utf-8",
            )
            provider.container_id = None
    try:
        yield provider
    finally:
        with lock:
            if state_path.is_file():
                data = json.loads(state_path.read_text(encoding="utf-8"))
                refs = int(data.get("refs") or 1) - 1
                if refs > 0:
                    data["refs"] = refs
                    state_path.write_text(json.dumps(data), encoding="utf-8")
                else:
                    _remove_docker_container(data.get("container_id"))
                    state_path.unlink(missing_ok=True)


def pytest_sessionfinish(session, exitstatus) -> None:
    """Controller / serial process: drop a leaked throwaway Postgres container."""
    if getattr(session.config, "workerinput", None) is not None:
        return
    if os.environ.get("STRIFE_TEST_DATABASE_URL"):
        return
    basetemp = getattr(session.config.option, "basetemp", None)
    if not basetemp:
        return
    root = Path(basetemp)
    for candidate in (root / _PG_STATE_NAME, root.parent / _PG_STATE_NAME):
        if not candidate.is_file():
            continue
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        _remove_docker_container(data.get("container_id"))
        candidate.unlink(missing_ok=True)


@pytest.fixture(autouse=True)
def _plain_mentions():
    """``StrifeBot.setup_hook`` installs Discord mention markup process-wide and nothing
    undoes it, so every test starts and ends with the engine's plain-name default."""
    set_mention_formatter(None)
    try:
        yield
    finally:
        set_mention_formatter(None)


@pytest.fixture
def fast_timeouts() -> bool:
    """Document that the harness merges tiny timers into games.yaml before boot."""
    return True


@pytest.fixture
async def harness(
    pg: PostgresProvider, tmp_path, monkeypatch, fast_timeouts
) -> BotHarness:
    database_url = await pg.create_database()
    started = await BotHarness.start(
        database_url=database_url,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        fast_timeouts=bool(fast_timeouts),
    )
    try:
        yield started
    finally:
        await started.close()
        await pg.drop_database(database_url)
    _fail_on_unconsumed_faults(started)


@pytest.fixture
async def boot(pg: PostgresProvider, tmp_path, monkeypatch):
    """Factory that boots a BotHarness with custom games/plugins/owner_ids/hooks.

    Each call uses a fresh Postgres database and tmp config/plugins tree.
    """
    started: list[tuple[BotHarness, str]] = []

    async def _boot(**kwargs) -> BotHarness:
        database_url = await pg.create_database()
        slot = tmp_path / f"boot_{len(started)}"
        slot.mkdir()
        try:
            harness = await BotHarness.start(
                database_url=database_url,
                tmp_path=slot,
                monkeypatch=monkeypatch,
                **kwargs,
            )
        except BaseException:
            await pg.drop_database(database_url)
            raise
        started.append((harness, database_url))
        return harness

    try:
        yield _boot
    finally:
        for harness, database_url in started:
            try:
                await harness.close()
            except Exception:  # noqa: BLE001
                pass
            await pg.drop_database(database_url)
    for harness, _ in started:
        _fail_on_unconsumed_faults(harness)


__all__ = [
    "boot",
    "configure_games",
    "fast_timeouts",
    "harness",
    "pg",
    "write_fast_timeouts",
]
