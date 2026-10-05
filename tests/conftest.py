from __future__ import annotations

import pytest

from tests.harness.bot import BotHarness, configure_games, write_fast_timeouts
from tests.harness.postgres import PostgresProvider


@pytest.fixture(scope="session")
def pg() -> PostgresProvider:
    provider = PostgresProvider.start()
    try:
        yield provider
    finally:
        provider.stop()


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


__all__ = [
    "boot",
    "configure_games",
    "fast_timeouts",
    "harness",
    "pg",
    "write_fast_timeouts",
]
