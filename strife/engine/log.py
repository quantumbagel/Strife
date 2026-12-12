from __future__ import annotations

import json
from enum import StrEnum
from typing import Any

LOG_FORMAT = 3


class LogEntryKind(StrEnum):
    """Classification for match log entries."""

    GAME = "game"
    SYSTEM = "system"


# The host paused the match's clocks (a gateway outage); see ``engine.pauses``.
PAUSE_SOURCE = "outage"

SYSTEM_SOURCES = frozenset(
    {"forfeit", "game_end", "bot_takeover", "timeout", "timeout_strike", PAUSE_SOURCE}
)


def canonical_json(value: Any, *, allow_nan: bool = True) -> str:
    """The serialization replay compares log args with (``args_equal``)."""
    return json.dumps(value, sort_keys=True, allow_nan=allow_nan)


def check_loggable_args(args: Any) -> None:
    """Raise unless ``args`` can be stored and later matched on replay.

    Uses the canonical (sorted-key) form replay compares with, so a dict
    that mixes int and str keys fails here instead of diverging on every
    replay. NaN and infinities are refused too: the jsonb column rejects
    them. Raises ``TypeError`` or ``ValueError``.
    """
    canonical_json(args, allow_nan=False)


def reject_system_source(source: str) -> None:
    """Games may not emit engine-owned log sources via ``record_event``."""
    if source in SYSTEM_SOURCES:
        raise ValueError(
            f"record_event source {source!r} is reserved for the engine; "
            "use a game-specific name"
        )
