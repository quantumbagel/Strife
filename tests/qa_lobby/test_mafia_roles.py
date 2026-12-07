"""Mafia deal versus the settings a lobby saves.

``compose_roles`` is what a match actually deals. The saved settings are a
request: mafia are capped at ``max(1, (players - 2) // 2)`` so town still
outnumbers them after one night kill, a doctor needs five players and a
detective six. ``describe_deal`` is the thread line that states the real deal,
and ``META.effective_settings`` is what the lobby card shows for a table size.
"""

from __future__ import annotations

import random
from collections import Counter

from strife.games.mafia import META
from strife.games.mafia.roles import compose_roles, describe_deal

_FULL = {
    "mafia_count": 4,
    "enable_doctor": True,
    "enable_detective": True,
}


def test_four_players_deal_the_saved_mafia_count_and_specials() -> None:
    """Four mafia, doctor and detective requested at four: one mafia, no specials."""
    for seed in range(20):
        roles = compose_roles(META, 4, _FULL, random.Random(seed))
        assert roles.count("mafia") == 1, roles
        assert roles.count("doctor") == 0, roles
        assert roles.count("detective") == 0, roles
        assert roles.count("villager") == 3, roles
        line = describe_deal(_FULL, roles)
        assert "1 mafia (capped from 4)" in line, line
        assert "no doctor" in line, line
        assert "no detective" in line, line


def test_five_players_deal_two_mafia_and_a_detective() -> None:
    """Two mafia, doctor and detective requested at five: one mafia and a doctor."""
    settings = {"mafia_count": 2, "enable_doctor": True, "enable_detective": True}
    for seed in range(20):
        roles = compose_roles(META, 5, settings, random.Random(seed))
        assert roles.count("mafia") == 1, roles
        assert roles.count("doctor") == 1, roles
        assert roles.count("detective") == 0, roles
        assert roles.count("villager") == 3, roles
        line = describe_deal(settings, roles)
        assert "1 mafia (capped from 2)" in line, line
        assert "no doctor" not in line, line
        assert "no detective" in line, line


def test_lobby_card_settings_match_the_deal_at_every_table_size() -> None:
    """The card's per-table settings are exactly what ``compose_roles`` deals."""
    assert META.effective_settings is not None
    for players in range(1, 13):
        for mafia_count in range(1, 5):
            for doctor in (True, False):
                for detective in (True, False):
                    saved = {
                        "mafia_count": mafia_count,
                        "enable_doctor": doctor,
                        "enable_detective": detective,
                    }
                    shown = META.effective_settings(saved, players)
                    dealt = Counter(
                        compose_roles(META, players, saved, random.Random(players))
                    )
                    assert shown == {
                        "mafia_count": dealt["mafia"],
                        "enable_doctor": dealt["doctor"] == 1,
                        "enable_detective": dealt["detective"] == 1,
                    }, (players, saved, dealt)
