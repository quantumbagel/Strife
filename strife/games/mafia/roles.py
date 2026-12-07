from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from strife.engine.metadata import GameMetadata


def dealt_setup(settings: Mapping[str, Any], player_count: int) -> dict[str, Any]:
    """The setup a table of ``player_count`` is actually dealt.

    Mafia are capped so town still outnumbers them after one night kill; a
    doctor needs five players and a detective six. The lobby card and the deal
    both read this.
    """
    mafia_count = int(settings.get("mafia_count", 2))
    max_mafia = max(1, (player_count - 2) // 2)
    return {
        "mafia_count": min(mafia_count, max_mafia),
        "enable_doctor": bool(settings.get("enable_doctor", True))
        and player_count >= 5,
        "enable_detective": bool(settings.get("enable_detective", True))
        and player_count >= 6,
    }


def compose_roles(
    meta: GameMetadata, player_count: int, settings: dict, rng
) -> list[str]:
    setup = dealt_setup(settings, player_count)
    roles: list[str] = ["mafia"] * setup["mafia_count"]
    if setup["enable_doctor"]:
        roles.append("doctor")
    if setup["enable_detective"]:
        roles.append("detective")
    while len(roles) < player_count:
        roles.append("villager")
    roles = roles[:player_count]
    rng.shuffle(roles)
    return roles


def describe_deal(settings: dict, roles: list[str]) -> str:
    """Public setup line. Names the cap when the deal is smaller than the setting."""
    requested = int(settings.get("mafia_count", 2))
    dealt = roles.count("mafia")
    if dealt != requested:
        parts = [f"{dealt} mafia (capped from {requested})"]
    else:
        parts = [f"{dealt} mafia"]
    if roles.count("doctor"):
        parts.append("doctor")
    elif settings.get("enable_doctor", True):
        parts.append("no doctor")
    if roles.count("detective"):
        parts.append("detective")
    elif settings.get("enable_detective", True):
        parts.append("no detective")
    return "Dealt setup: " + ", ".join(parts) + "."
