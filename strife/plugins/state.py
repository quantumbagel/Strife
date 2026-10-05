from __future__ import annotations

import os
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from strife.config.errors import ConfigError
from strife.plugins.errors import PluginError


@dataclass
class InstalledSource:
    source: str
    ref: str | None = None


@dataclass
class PluginState:
    removed: list[str] = field(default_factory=list)
    installed: dict[str, InstalledSource] = field(default_factory=dict)
    path: Path | None = None

    def is_removed(self, key: str) -> bool:
        return key in self.removed

    def mark_removed(self, key: str) -> None:
        if key not in self.removed:
            self.removed.append(key)
        self.installed.pop(key, None)

    def unmark_removed(self, key: str) -> None:
        self.removed = [item for item in self.removed if item != key]


def load_state(path: Path) -> PluginState:
    if not path.exists():
        return PluginState(path=path)
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"{path}: cannot read file ({exc})") from exc
    try:
        data = yaml.safe_load(raw) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: invalid YAML ({exc})") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: top-level value must be a mapping")

    removed_raw = data.get("removed") or []
    if not isinstance(removed_raw, list):
        raise ConfigError(f"{path}: 'removed' must be a list")
    removed = [str(item) for item in removed_raw]

    installed: dict[str, InstalledSource] = {}
    raw_installed = data.get("installed") or {}
    if not isinstance(raw_installed, dict):
        raise ConfigError(f"{path}: 'installed' must be a mapping")
    for key, value in raw_installed.items():
        if isinstance(value, str):
            installed[str(key)] = InstalledSource(source=value)
            continue
        if not isinstance(value, dict):
            raise ConfigError(
                f"{path}: installed.{key} must be a mapping or URL string"
            )
        source = str(value.get("source") or "")
        if not source:
            raise ConfigError(f"{path}: installed.{key} is missing 'source'")
        ref = value.get("ref")
        installed[str(key)] = InstalledSource(
            source=source,
            ref=str(ref) if ref else None,
        )

    return PluginState(removed=removed, installed=installed, path=path)


def save_state(state: PluginState) -> None:
    if state.path is None:
        raise PluginError("Plugin state has no path")
    installed: dict[str, Any] = {}
    for key, src in state.installed.items():
        entry: dict[str, Any] = {"source": src.source}
        if src.ref:
            entry["ref"] = src.ref
        installed[key] = entry
    payload: dict[str, Any] = {
        "removed": list(state.removed),
        "installed": installed,
    }
    state.path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        state.path,
        yaml.safe_dump(payload, sort_keys=False, allow_unicode=True),
    )


def atomic_write_text(path: Path, text: str) -> None:
    """Write via a temp file in the same directory so a crash never leaves it truncated."""
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
        except FileNotFoundError:
            mode = 0o644
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
