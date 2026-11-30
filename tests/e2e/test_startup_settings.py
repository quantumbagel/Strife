"""Bad STRIFE_* settings end startup with a short message, never a traceback or a secret."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

from strife.settings import get_settings

REPO_ROOT = Path(__file__).resolve().parents[2]

TOKEN = "tok-SECRET-0123456789"
DB_URL = "postgresql://dbuser:DBPASS-SECRET@127.0.0.1:1/unused"
SECRETS = (TOKEN, "DBPASS-SECRET", "dbuser")


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    """No STRIFE_* variables and no .env in the working directory."""
    for name in list(os.environ):
        if name.startswith("STRIFE_"):
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)
    get_settings.cache_clear()
    yield monkeypatch
    get_settings.cache_clear()
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(logging.WARNING)


def _valid(monkeypatch) -> None:
    monkeypatch.setenv("STRIFE_DISCORD_TOKEN", TOKEN)
    monkeypatch.setenv("STRIFE_DATABASE_URL", DB_URL)


def _run_main(caplog) -> str:
    import strife.__main__ as strife_main

    with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as err:
        strife_main.main()
    assert err.value.code == 1
    assert err.value.__cause__ is None
    for secret in SECRETS:
        assert secret not in caplog.text
    return caplog.text


def test_missing_token_and_database_url_are_named(clean_env, caplog) -> None:
    text = _run_main(caplog)
    assert "STRIFE_DISCORD_TOKEN" in text
    assert "STRIFE_DATABASE_URL" in text
    assert "Traceback" not in text


def test_only_the_offending_settings_are_named(clean_env, caplog) -> None:
    clean_env.setenv("STRIFE_DATABASE_URL", DB_URL)
    text = _run_main(caplog)
    assert "STRIFE_DISCORD_TOKEN" in text
    assert "STRIFE_DATABASE_URL" not in text


def test_non_integer_owner_ids_named_without_values(clean_env, caplog) -> None:
    _valid(clean_env)
    clean_env.setenv("STRIFE_OWNER_IDS", "123, not-an-id-SECRETVALUE")
    text = _run_main(caplog)
    assert "STRIFE_OWNER_IDS" in text
    assert "SECRETVALUE" not in text


@pytest.mark.parametrize("raw", ["[null]", "[[1]]", '[{"a": 1}]'])
def test_owner_ids_json_with_non_numbers_is_a_setting_error(
    clean_env, caplog, raw
) -> None:
    _valid(clean_env)
    clean_env.setenv("STRIFE_OWNER_IDS", raw)
    assert "STRIFE_OWNER_IDS" in _run_main(caplog)


def test_unknown_log_level_is_named(clean_env, caplog) -> None:
    _valid(clean_env)
    clean_env.setenv("STRIFE_LOG_LEVEL", "LOUD-SECRETLEVEL")
    text = _run_main(caplog)
    assert "STRIFE_LOG_LEVEL" in text
    assert "SECRETLEVEL" not in text


def test_all_offending_settings_reported_together(clean_env, caplog) -> None:
    clean_env.setenv("STRIFE_OWNER_IDS", "x")
    clean_env.setenv("STRIFE_LOG_LEVEL", "loud")
    clean_env.setenv("STRIFE_SYNC_ON_START", "maybe")
    text = _run_main(caplog)
    for name in (
        "STRIFE_DISCORD_TOKEN",
        "STRIFE_DATABASE_URL",
        "STRIFE_OWNER_IDS",
        "STRIFE_LOG_LEVEL",
        "STRIFE_SYNC_ON_START",
    ):
        assert name in text


@pytest.mark.parametrize("level", ["debug", "Warning", "ERROR"])
def test_log_level_accepts_any_case(clean_env, level) -> None:
    _valid(clean_env)
    clean_env.setenv("STRIFE_LOG_LEVEL", level)
    assert get_settings().log_level == level


def test_python_dash_m_strife_prints_short_message_and_exits_1(tmp_path) -> None:
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("STRIFE_")
    }
    # Run this checkout's code from a directory with no .env.
    env["PYTHONPATH"] = str(REPO_ROOT)
    env["STRIFE_DATABASE_URL"] = DB_URL
    env["STRIFE_OWNER_IDS"] = "abc-SECRETVALUE"
    result = subprocess.run(
        [sys.executable, "-m", "strife"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 1
    assert "Traceback" not in output
    assert "STRIFE_DISCORD_TOKEN" in output
    assert "STRIFE_OWNER_IDS" in output
    for secret in (*SECRETS, "SECRETVALUE"):
        assert secret not in output
