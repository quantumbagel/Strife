from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from strife.config.errors import ConfigError


@dataclass
class EmojiEntry:
    fallback: str | None = None
    id: int | None = None
    animated: bool = False


@dataclass
class EmojiConfig:
    entries: dict[str, EmojiEntry] = field(default_factory=dict)
    path: Path | None = None


def load_emoji_config(path: Path) -> EmojiConfig:
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
    except OSError as exc:
        raise ConfigError(f"{path}: cannot read file ({exc})") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: invalid YAML ({exc})") from exc
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: top-level value must be a mapping")
    entries: dict[str, EmojiEntry] = {}
    for name, entry in data.items():
        if not isinstance(name, str):
            raise ConfigError(f"{path}: emoji names must be strings")
        if not isinstance(entry, dict):
            raise ConfigError(f"{path}: {name!r} must be a mapping")
        try:
            fallback_raw = entry.get("fallback")
            id_raw = entry.get("id")
            entries[name] = EmojiEntry(
                fallback=str(fallback_raw) if fallback_raw is not None else None,
                id=int(id_raw) if id_raw is not None else None,
                animated=bool(entry.get("animated", False)),
            )
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"{path}: {name!r} has invalid field types ({exc})") from exc
    return EmojiConfig(
        entries=entries,
        path=path,
    )


def save_emoji_config(config: EmojiConfig) -> bool:
    """Write *config* atomically. Returns False when the file already says the same."""
    # Imported here: strife.plugins pulls in the plugin manager, which is not
    # needed to load config.
    from strife.plugins.state import atomic_write_text

    if config.path is None:
        raise ValueError("EmojiConfig has no path")

    data = {
        name: {"fallback": entry.fallback, "id": entry.id, "animated": entry.animated}
        for name, entry in config.entries.items()
    }
    text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    try:
        if config.path.read_text(encoding="utf-8") == text:
            return False
    except (OSError, UnicodeDecodeError):
        pass
    atomic_write_text(config.path, text)
    return True
