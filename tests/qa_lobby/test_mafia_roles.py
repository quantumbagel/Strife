"""Mafia deal versus the settings a lobby saves.

``compose_roles`` is what a match actually deals. These tests expect the saved
settings to be the deal: the requested mafia count, and a doctor or detective
when those settings are on.
"""

from __future__ import annotations

import random

from strife.games.mafia import META
from strife.games.mafia.roles import compose_roles

_FULL = {
    "mafia_count": 4,
    "enable_doctor": True,
    "enable_detective": True,
}


def test_four_players_deal_the_saved_mafia_count_and_specials() -> None:
    roles = compose_roles(META, 4, _FULL, random.Random(1))
    assert roles.count("mafia") == 4, roles
    assert roles.count("doctor") == 1, roles
    assert roles.count("detective") == 1, roles


def test_five_players_deal_two_mafia_and_a_detective() -> None:
    roles = compose_roles(
        META,
        5,
        {"mafia_count": 2, "enable_doctor": True, "enable_detective": True},
        random.Random(1),
    )
    assert roles.count("mafia") == 2, roles
    assert roles.count("doctor") == 1, roles
    assert roles.count("detective") == 1, roles
