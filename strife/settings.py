from __future__ import annotations

import json
import logging
from functools import lru_cache
from pathlib import Path
from typing import Annotated

from pydantic import NonNegativeFloat, PositiveFloat, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


def _ids(items: list | tuple) -> tuple[int, ...]:
    # int(None) / int([]) raise TypeError, which pydantic does not turn into a validation error.
    try:
        return tuple(int(v) for v in items)
    except TypeError:
        raise ValueError("owner ids must be integers") from None


class Settings(BaseSettings):
    # extra="ignore": .env also carries Compose-only keys (e.g. POSTGRES_HOST_PORT).
    model_config = SettingsConfigDict(
        env_file=".env", env_prefix="STRIFE_", extra="ignore"
    )

    discord_token: str
    database_url: str
    owner_ids: Annotated[tuple[int, ...], NoDecode] = ()
    log_level: str = "INFO"
    config_dir: Path = Path("config")
    migrations_dir: Path = Path("migrations")
    database_min_size: int = 2
    database_max_size: int = 20
    # Seconds. Bound every pooled query and every wait for a pooled connection;
    # migrations and reset are not limited, and uninstall deletes get 10 minutes.
    database_command_timeout: PositiveFloat = 15.0
    database_acquire_timeout: PositiveFloat = 10.0
    # Only one bot process may serve a database. A starting process waits this
    # many seconds (0 = do not wait) for another one to let go, then exits. The
    # default outlasts docker-compose's 45s stop_grace_period. Turn the guard off
    # when session-level advisory locks cannot work, e.g. PgBouncer in
    # transaction mode.
    single_instance: bool = True
    single_instance_wait: NonNegativeFloat = 60.0
    cpu_pool_size: int = 8
    sync_on_start: bool = False
    plugins_dir: Path = Path("plugins")
    changelog_dir: Path = Path("changelog")
    sync_plugin_deps: bool = True
    signing_key: str | None = None

    @field_validator("log_level")
    @classmethod
    def _check_log_level(cls, value: str) -> str:
        if value.upper() not in logging.getLevelNamesMapping():
            raise ValueError("unknown log level")
        return value

    @field_validator("owner_ids", mode="before")
    @classmethod
    def _parse_owner_ids(cls, value: object) -> tuple[int, ...]:
        if value is None or value == "":
            return ()
        if isinstance(value, (list, tuple)):
            return _ids(value)
        if isinstance(value, str):
            text = value.strip()
            if text.startswith("[") and text.endswith("]"):
                try:
                    parsed = json.loads(text)
                except json.JSONDecodeError:
                    parsed = None
                if isinstance(parsed, list):
                    return _ids(parsed)
            parts = [p.strip() for p in text.split(",") if p.strip()]
            return _ids(parts)
        return _ids([value])


@lru_cache
def get_settings() -> Settings:
    return Settings()
