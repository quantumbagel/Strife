"""Session-scoped throwaway Postgres for e2e tests."""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import time
import uuid
from dataclasses import dataclass
from urllib.parse import urlparse, urlunparse

import asyncpg
import pytest

_IDENT_RE = re.compile(r"^[a-z][a-z0-9_]{1,62}$")
_WAIT_SECONDS = 30.0
_POSTGRES_IMAGE = "postgres:16-alpine"


def _ident(name: str) -> str:
    if not _IDENT_RE.fullmatch(name):
        raise ValueError(f"unsafe database identifier: {name!r}")
    return name


def _database_url_with_name(admin_url: str, name: str) -> str:
    parsed = urlparse(admin_url)
    return urlunparse(parsed._replace(path=f"/{name}"))


def _admin_connect_url(admin_url: str) -> str:
    """Connect to the maintenance DB on the same server as *admin_url*."""
    parsed = urlparse(admin_url)
    db = (parsed.path or "/").lstrip("/") or "postgres"
    if db != "postgres":
        return urlunparse(parsed._replace(path="/postgres"))
    return admin_url


async def _connect_once(dsn: str) -> None:
    conn = await asyncpg.connect(dsn)
    await conn.close()


def _wait_for_postgres(dsn: str, timeout: float = _WAIT_SECONDS) -> None:
    deadline = time.monotonic() + timeout
    last_error: BaseException | None = None
    while time.monotonic() < deadline:
        try:
            asyncio.run(_connect_once(dsn))
            return
        except Exception as exc:  # noqa: BLE001 — retry until timeout
            last_error = exc
            time.sleep(0.25)
    raise TimeoutError(
        f"Postgres did not become ready within {timeout:.0f}s: {last_error}"
    )


def _docker_run() -> tuple[str, str]:
    """Start a labeled throwaway Postgres and return ``(container_id, admin_url)``."""
    proc = subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--label",
            "strife-test=1",
            "-e",
            "POSTGRES_PASSWORD=strife",
            "-e",
            "POSTGRES_USER=strife",
            "-p",
            "127.0.0.1::5432",
            "--tmpfs",
            "/var/lib/postgresql/data",
            _POSTGRES_IMAGE,
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "docker run failed").strip()
        raise RuntimeError(err)
    container_id = proc.stdout.strip()
    if not container_id:
        raise RuntimeError("docker run produced no container id")
    try:
        port_proc = subprocess.run(
            ["docker", "port", container_id, "5432/tcp"],
            check=True,
            capture_output=True,
            text=True,
        )
        # e.g. "127.0.0.1:54321"
        mapping = port_proc.stdout.strip().splitlines()[0]
        host_port = mapping.rsplit(":", 1)[-1].strip()
        admin_url = f"postgresql://strife:strife@127.0.0.1:{host_port}/postgres"
        _wait_for_postgres(admin_url)
        return container_id, admin_url
    except Exception:
        subprocess.run(
            ["docker", "rm", "-f", container_id],
            check=False,
            capture_output=True,
        )
        raise


@dataclass
class PostgresProvider:
    """Create unique empty databases against a session-scoped Postgres."""

    admin_url: str
    container_id: str | None = None

    @classmethod
    def start(cls) -> PostgresProvider:
        """Use ``STRIFE_TEST_DATABASE_URL`` or start a throwaway Docker Postgres.

        Raises ``pytest.skip.Exception`` (or ``RuntimeError`` if
        ``STRIFE_TEST_REQUIRE_DB=1``) when neither source is available.
        """
        require = os.environ.get("STRIFE_TEST_REQUIRE_DB") == "1"
        env_url = os.environ.get("STRIFE_TEST_DATABASE_URL")
        if env_url:
            try:
                _wait_for_postgres(_admin_connect_url(env_url))
            except Exception as exc:
                if require:
                    raise RuntimeError(
                        f"STRIFE_TEST_DATABASE_URL is set but Postgres is unreachable: {exc}"
                    ) from exc
                pytest.skip(f"STRIFE_TEST_DATABASE_URL is unreachable: {exc}")
            return cls(admin_url=_admin_connect_url(env_url))
        try:
            container_id, admin_url = _docker_run()
        except FileNotFoundError as exc:
            msg = "docker CLI is not available and STRIFE_TEST_DATABASE_URL is unset"
            if require:
                raise RuntimeError(msg) from exc
            pytest.skip(msg)
        except Exception as exc:
            msg = f"could not start throwaway Postgres: {exc}"
            if require:
                raise RuntimeError(msg) from exc
            pytest.skip(msg)
        return cls(admin_url=admin_url, container_id=container_id)

    def stop(self) -> None:
        if self.container_id is None:
            return
        subprocess.run(
            ["docker", "rm", "-f", self.container_id],
            check=False,
            capture_output=True,
        )
        self.container_id = None

    async def create_database(self) -> str:
        """Create a unique empty database and return its URL.

        Schema is *not* applied here; the bot Migrator must create it.
        """
        name = _ident(f"strife_t_{uuid.uuid4().hex[:12]}")
        conn = await asyncpg.connect(self.admin_url)
        try:
            await conn.execute(f"CREATE DATABASE {name}")
        finally:
            await conn.close()
        return _database_url_with_name(self.admin_url, name)

    async def drop_database(self, database_url: str) -> None:
        parsed = urlparse(database_url)
        name = _ident((parsed.path or "/").lstrip("/"))
        conn = await asyncpg.connect(self.admin_url)
        try:
            await conn.execute(
                """
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = $1 AND pid <> pg_backend_pid()
                """,
                name,
            )
            await conn.execute(f"DROP DATABASE IF EXISTS {name}")
        finally:
            await conn.close()
