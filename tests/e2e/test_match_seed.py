"""Hidden setup must not follow join order.

Lobby start draws the match seed internally, and this check is a distribution
over thousands of seeds, so it does not boot a bot. It seats with the lobby's
``seating_rng``, then builds the game through ``registry.create``. Resume and replay rebuild from the stored seed
and the stored seats; they do not shuffle again.
"""

from __future__ import annotations

import dataclasses
import random
from collections import Counter

import pytest

from strife.engine.players import Player
from strife.engine.registry import GameRegistry
from strife.games.coup import Coup
from strife.games.liars_dice import LiarsDice
from strife.games.mafia import Mafia
from strife.games.spyfall import Spyfall
from strife.matchmaking.seating import order_players, seating_rng

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

_MAFIA = {"mafia_count": 2, "enable_doctor": True, "enable_detective": True}
_SEEDS = range(3000)
_SLACK = 0.08



def _joined(n: int) -> list[Player]:
    return [
        Player(seat=0, user_id=1000 + i, display_name=f"P{i}") for i in range(n)
    ]


def _registry() -> GameRegistry:
    registry = GameRegistry()
    for game_cls in (Mafia, Spyfall, Coup, LiarsDice):
        registry.register(game_cls)
    return registry


def _assert_close(count: int, total: int, expected: float, what: str) -> None:
    got = count / total
    assert abs(got - expected) <= _SLACK, (
        f"{what}: {got:.1%} of deals, expected {expected:.1%} ({count}/{total})"
    )


def _mafia_deals(registry: GameRegistry, n: int) -> list[tuple[str, ...]]:
    deals: list[tuple[str, ...]] = []
    for seed in _SEEDS:
        seated = order_players(
            _joined(n), "random", seating_rng(seed), creator_id=1000
        )
        game = registry.create("mafia", seated, _MAFIA, seed)
        by_join = {
            player.user_id - 1000: game.role[player.seat] for player in seated
        }
        deals.append(tuple(by_join[i] for i in range(n)))
    return deals


def _expected_mafia(n: int) -> dict[str, float]:
    """Role rates for one seat after a uniform shuffle of the composed list."""
    if n == 4:
        return {"mafia": 1 / 4, "villager": 3 / 4}
    if n == 6:
        return {
            "mafia": 2 / 6,
            "doctor": 1 / 6,
            "detective": 1 / 6,
            "villager": 2 / 6,
        }
    raise AssertionError(n)


def test_join_order_does_not_determine_hidden_setup() -> None:
    """Each join index gets each hidden role at the uniform rate, for many seeds."""
    registry = _registry()
    for n in (4, 6):
        deals = _mafia_deals(registry, n)
        assert len(set(deals)) > 1, (n, deals[:3])
        if n == 4:
            assert len(set(deals)) == 4, Counter(deals)
        expected = _expected_mafia(n)
        for join in range(n):
            counts = Counter(deal[join] for deal in deals)
            assert set(counts) <= set(expected), (n, join, counts)
            for role, fraction in expected.items():
                _assert_close(
                    counts[role],
                    len(deals),
                    fraction,
                    f"mafia n={n} join {join} {role}",
                )

    spy_counts: Counter[int] = Counter()
    for seed in _SEEDS:
        seated = order_players(_joined(3), "random", seating_rng(seed), creator_id=1000)
        game = registry.create("spyfall", seated, {}, seed)
        join_of_seat = {player.seat: player.user_id - 1000 for player in seated}
        spy_counts[join_of_seat[game.spy]] += 1
    assert set(spy_counts) == {0, 1, 2}, spy_counts
    for join in range(3):
        _assert_close(
            spy_counts[join],
            len(_SEEDS),
            1 / 3,
            f"spyfall join {join} is the spy",
        )


def test_random_seats_follow_the_derived_seed() -> None:
    """The same match seed seats the same players. Another seed can differ."""

    def _order(seed: int) -> tuple[int, ...]:
        seated = order_players(
            _joined(6), "random", seating_rng(seed), creator_id=1000
        )
        return tuple(player.user_id for player in seated)

    assert _order(5) == _order(5)
    assert len({_order(seed) for seed in range(20)}) > 1


def test_non_random_seat_order_ignores_the_rng() -> None:
    creator_first = order_players(
        _joined(3), "creator_first", random.Random(1), creator_id=1002
    )
    assert [player.user_id for player in creator_first][0] == 1002
    reversed_players = order_players(
        _joined(3), "reversed", random.Random(9), creator_id=1000
    )
    assert [player.user_id for player in reversed_players] == [1002, 1001, 1000]
    joined = order_players(_joined(3), "joined", random.Random(4), creator_id=1000)
    assert [player.user_id for player in joined] == [1000, 1001, 1002]


def test_stored_seed_rebuilds_the_same_hidden_setup() -> None:
    """A stored seed still builds the game ``random.Random(seed)`` builds."""
    registry = _registry()
    seeds = (0, 1, 7, 2**31 - 1, 2**62, 2**63 - 1)
    for seed in seeds:
        mafia_players = [
            Player(seat=i, user_id=1000 + i, display_name=f"P{i}") for i in range(6)
        ]
        mafia = registry.create("mafia", mafia_players, _MAFIA, seed)
        mafia_direct = Mafia(
            [dataclasses.replace(player) for player in mafia_players],
            _MAFIA,
            random.Random(seed),
        )
        assert [mafia.role[i] for i in range(6)] == [
            mafia_direct.role[i] for i in range(6)
        ]
        assert mafia.rng.getstate() == mafia_direct.rng.getstate()

        spy_players = [
            Player(seat=i, user_id=2000 + i, display_name=f"S{i}") for i in range(3)
        ]
        spy = registry.create("spyfall", spy_players, {}, seed)
        spy_direct = Spyfall(
            [dataclasses.replace(player) for player in spy_players],
            {},
            random.Random(seed),
        )
        assert spy.spy == spy_direct.spy
        assert spy.location == spy_direct.location
        assert spy.rng.getstate() == spy_direct.rng.getstate()

        coup_players = [
            Player(seat=i, user_id=3000 + i, display_name=f"C{i}") for i in range(4)
        ]
        coup = registry.create("coup", coup_players, {}, seed)
        coup_direct = Coup(
            [dataclasses.replace(player) for player in coup_players],
            {},
            random.Random(seed),
        )
        assert coup.hands == coup_direct.hands
        assert coup.deck == coup_direct.deck
        assert coup.current == coup_direct.current
        assert coup.rng.getstate() == coup_direct.rng.getstate()

        dice_players = [
            Player(seat=i, user_id=4000 + i, display_name=f"D{i}") for i in range(4)
        ]
        dice = registry.create("liars_dice", dice_players, {}, seed)
        dice_direct = LiarsDice(
            [dataclasses.replace(player) for player in dice_players],
            {},
            random.Random(seed),
        )
        assert dice.current == dice_direct.current
        assert dice.rng.getstate() == dice_direct.rng.getstate()
