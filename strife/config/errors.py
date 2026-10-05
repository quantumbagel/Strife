from __future__ import annotations


class ConfigError(Exception):
    """Unrecoverable config-file error. ``str`` is ``{path}: {reason}``."""
