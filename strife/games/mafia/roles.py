from __future__ import annotations

from strife.engine.metadata import GameMetadata


def compose_roles(
    meta: GameMetadata, player_count: int, settings: dict, rng
) -> list[str]:
    mafia_count = int(settings.get("mafia_count", 2))
    # Town still outnumbers mafia after one night kill. The lobby card shows
    # the requested count; the match states the count that is actually dealt.
    max_mafia = max(1, (player_count - 2) // 2)
    mafia_count = min(mafia_count, max_mafia)
    roles: list[str] = ["mafia"] * mafia_count
    if settings.get("enable_doctor", True) and player_count >= 5:
        roles.append("doctor")
    if settings.get("enable_detective", True) and player_count >= 6:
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
