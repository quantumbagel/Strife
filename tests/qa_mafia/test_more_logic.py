"""Follow-up Mafia probes. Assertions are the rules; a failure is a bug repro."""

from __future__ import annotations

import random

import pytest

from strife.engine.log import LogEntryKind
from strife.engine.players import Result
from strife.games.mafia.roles import compose_roles
from strife.matchmaking.seating import order_players, seating_rng
from tests.qa_mafia.test_logic import (
    _events,
    _force_roles,
    _game,
    _private,
    _public,
    _through_night,
)


@pytest.mark.asyncio
async def test_mafia_who_locked_a_kill_and_left_does_not_still_kill() -> None:
    """Seat 0 picks a victim, then leaves. Seat 1 passes. The leaver's kill must not land."""
    game = _game(
        6, {"mafia_count": 2, "enable_doctor": False, "enable_detective": False}
    )
    _force_roles(
        game,
        {
            0: "mafia",
            1: "mafia",
            2: "villager",
            3: "villager",
            4: "villager",
            5: "villager",
        },
    )
    ctx = await _through_night(
        game,
        [
            (0, "kill", {"value": "4"}),
            (0, "forfeit", {"reason": "forfeit", "removed": True}, LogEntryKind.SYSTEM),
            (1, "kill", {"value": "skip"}),
        ],
    )
    night = _events(ctx, "night_outcome")[0]
    assert 0 not in game.alive
    assert night["victim"] is None, night
    assert 4 in game.alive


@pytest.mark.asyncio
async def test_doctor_who_locked_a_save_and_left_does_not_still_save() -> None:
    """The doctor protects the victim, then leaves while the detective is still choosing."""
    game = _game(6, {"mafia_count": 1, "enable_doctor": True, "enable_detective": True})
    _force_roles(
        game,
        {
            0: "mafia",
            1: "villager",
            2: "doctor",
            3: "detective",
            4: "villager",
            5: "villager",
        },
    )
    ctx = await _through_night(
        game,
        [
            (0, "kill", {"value": "4"}),
            (2, "protect", {"value": "4"}),
            (2, "forfeit", {"reason": "forfeit", "removed": True}, LogEntryKind.SYSTEM),
            (3, "investigate", {"value": "0"}),
        ],
    )
    night = _events(ctx, "night_outcome")[0]
    assert 2 not in game.alive
    assert "left the game" in " ".join(night["history"]).lower()
    assert night["victim"] == 4, night


@pytest.mark.asyncio
async def test_detective_still_learns_a_target_who_leaves_the_same_night() -> None:
    game = _game(6, {"mafia_count": 1, "enable_doctor": True, "enable_detective": True})
    _force_roles(
        game,
        {
            0: "mafia",
            1: "doctor",
            2: "detective",
            3: "villager",
            4: "villager",
            5: "villager",
        },
    )
    ctx = await _through_night(
        game,
        [
            (2, "investigate", {"value": "3"}),
            (3, "forfeit", {"reason": "forfeit", "removed": True}, LogEntryKind.SYSTEM),
            (0, "kill", {"value": "skip"}),
            (1, "protect", {"value": "4"}),
        ],
    )
    assert 3 not in game.alive
    reveals = _events(ctx, "detective_reveal")
    assert reveals == [{"detective": 2, "target": 3, "alignment": "town"}], reveals
    assert "is **TOWN**" in _private(ctx, 2)
    assert "is **TOWN**" not in _public(ctx)


@pytest.mark.asyncio
async def test_forged_self_kill_is_not_a_mafia_night_kill() -> None:
    game = _game(
        4, {"mafia_count": 1, "enable_doctor": False, "enable_detective": False}
    )
    _force_roles(game, {0: "mafia", 1: "villager", 2: "villager", 3: "villager"})
    # A rejected kill leaves the table undecided, so stop before the day vote.
    ctx = await _through_night(game, [(0, "kill", {"value": "0"})])
    night = _events(ctx, "night_outcome")[0]
    assert night["victim"] is None, night
    assert 0 in game.alive
    assert game.role[0] == "mafia"


@pytest.mark.asyncio
async def test_undecided_forfeit_with_a_prior_death_does_not_split_the_factions() -> (
    None
):
    game = _game(
        6, {"mafia_count": 1, "enable_doctor": False, "enable_detective": False}
    )
    _force_roles(
        game,
        {
            0: "mafia",
            1: "villager",
            2: "villager",
            3: "villager",
            4: "villager",
            5: "villager",
        },
    )
    game._eliminate_player(5)
    game.death_reason[5] = "night"
    outcome = game.forfeit_end_outcome(1, "forfeit")
    winners = {seat for seat, result in outcome.results.items() if result == Result.WIN}
    factions = {game.role[seat] == "mafia" for seat in winners}
    assert outcome.summary.get("winning_faction") in {"town", "mafia"}, outcome.summary
    assert factions != {True, False}, (outcome.results, outcome.player_descriptions)
    # Town is awarded the undecided game. Seat 5 was killed, not removed, so
    # it shares the town win as in a finished game (this used to assert a
    # loss). The forfeiter still loses.
    assert outcome.summary["winning_faction"] == "town"
    assert outcome.results[5] == Result.WIN
    assert outcome.player_descriptions[5] == "Killed by Mafia"
    assert outcome.results[1] == Result.LOSS
    assert outcome.results[0] == Result.LOSS


def test_join_index_fixes_every_role_for_every_seed() -> None:
    """Same production sequence as lobby start: seats from seating_rng(seed), then the deal."""
    meta = _game(6).metadata
    settings = {"mafia_count": 2, "enable_doctor": True, "enable_detective": True}
    deals: list[list[str]] = []
    for seed in range(30):
        players = _game(6).players
        seated = order_players(players, "random", seating_rng(seed), creator_id=1000)
        # Fresh RNG from the same seed, matching registry.create.
        roles = compose_roles(meta, 6, settings, random.Random(seed))
        by_join = [None] * 6
        for index, player in enumerate(seated):
            by_join[player.user_id - 1000] = roles[index]
        deals.append(by_join)  # type: ignore[arg-type]
    assert len(set(tuple(deal) for deal in deals)) > 1, deals
