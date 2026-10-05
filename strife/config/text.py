from __future__ import annotations

import tomllib
from pathlib import Path

from strife.config.errors import ConfigError
from strife.logging import get_logger

log = get_logger("config.text")


class TextConfig:
    def __init__(self, data: dict[str, dict[str, str]]) -> None:
        self._data = data

    def get(self, key: str, **fmt: object) -> str:
        section, _, name = key.partition(".")
        try:
            text = self._data[section][name]
        except KeyError:
            log.warning("Missing text key: %s", key)
            return key
        if fmt:
            try:
                return text.format(**fmt)
            except (KeyError, ValueError) as exc:
                log.warning("Text format error for %s: %s", key, exc)
                return text
        return text


def load_text_config(path: Path) -> TextConfig:
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except OSError as exc:
        raise ConfigError(f"{path}: cannot read file ({exc})") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: invalid TOML ({exc})") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: top-level value must be a table")
    sections: dict[str, dict[str, str]] = {}
    for section, values in data.items():
        if not isinstance(section, str):
            raise ConfigError(f"{path}: section names must be strings")
        if not isinstance(values, dict):
            raise ConfigError(f"{path}: [{section}] must be a table")
        converted: dict[str, str] = {}
        for key, value in values.items():
            if not isinstance(key, str):
                raise ConfigError(f"{path}: [{section}] keys must be strings")
            if not isinstance(value, str):
                raise ConfigError(f"{path}: [{section}].{key} must be a string")
            converted[key] = value
        sections[section] = converted
    return TextConfig(sections)
