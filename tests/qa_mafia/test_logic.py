"""Adversarial logic tests for Mafia. No Discord. Asserts the rules, not the bugs."""

from __future__ import annotations

import asyncio
import random
from collections import Counter
from pathlib import Path

import pytest

from strife.config.emoji import load_emoji_config
from strife.engine.log import LogEntryKind
from strife.engine.players import Player, Result
from strife.engine.replay import run_replay
from strife.engine.testing import MockContext
from strife.games.mafia.bot import choose_mafia_move
from strife.games.mafia.game import Mafia
from strife.games.mafia.roles import compose_roles
from strife.presentation.components import Button, LayoutView, Select, TextDisplay
from strife.presentation.emoji import EmojiResolver

ROOT = Path(__file__).resolve().parents[2]
EMOJI = EmojiResolver(load_emoji_config(ROOT / "config" / "emoji.yaml")).bind_game(
    "mafia"
)


def _players(n: int, *, bots: bool = False, difficulty: str = "hard") -> list[Player]:
    return [
        Player(
            seat=i,
            user_id=None if bots else 1000 + i,
            display_name=f"P{i}",
            is_bot=bots,
            bot_difficulty=difficulty if bots else None,
        )
        for i in range(n)
    ]


def _game(
    n: int,
    settings: dict | None = None,
    *,
    seed: int = 1,
    bots: bool = False,
    difficulty: str = "hard",
    names: list[str] | None = None,
) -> Mafia:
    players = _players(n, bots=bots, difficulty=difficulty)
    if names:
        for player, name in zip(players, names, strict=True):
            player.display_name = name
    return Mafia(players, settings or {}, random.Random(seed))


def _force_roles(game: Mafia, roles: dict[int, str]) -> None:
    game.role = dict(roles)
    for player in game.players:
        player.role_key = roles[player.seat]


def _ctx(game: Mafia, script: list) -> MockContext:
    return MockContext(game, emoji=EMOJI, script=script)


def _view_text(view: LayoutView | None) -> str:
    if view is None:
        return ""
    parts: list[str] = []

    def walk(node: object) -> None:
        if isinstance(node, TextDisplay):
            parts.append(node.markdown_content)
        if isinstance(node, Button):
            parts.append(node.label)
        if isinstance(node, Select):
            if node.placeholder:
                parts.append(node.placeholder)
            for choice in node.choices:
                parts.append(choice.label)
                if choice.description:
                    parts.append(choice.description)
        for child in getattr(node, "children", None) or []:
            walk(child)
        for item in getattr(node, "items", None) or []:
            walk(item)

    walk(view)
    return "\n".join(parts)


def _events(ctx: MockContext, source: str) -> list[dict]:
    return [m.args for m in ctx.recorded if m.source == source and m.actor_seat is None]


def _private(ctx: MockContext, seat: int) -> str:
    return "\n".join(_view_text(view) for owner, view in ctx.private if owner == seat)


def _public(ctx: MockContext) -> str:
    return "\n".join(_view_text(view) for view in ctx.updates)


SECRET_MARKERS = (
    "pick a victim",
    "protect one player",
    "learn one player's alignment",
    "No night action",
    "is **MAFIA**",
    "is **TOWN**",
    "Mafia teammates",
    "Your role:",
    "**Mafia**",
    "**Doctor**",
    "**Detective**",
    "**Villager**",
)


class _Halt(Exception):
    pass


async def _play(game: Mafia, script: list) -> tuple[object, MockContext]:
    ctx = _ctx(game, script)
    outcome = await game.play(ctx)
    return outcome, ctx


async def _through_night(game: Mafia, script: list) -> MockContext:
    """Run role DMs and the first night, then stop before the day vote."""
    ctx = _ctx(game, script)

    async def _stop(_ctx: MockContext) -> None:
        raise _Halt

    game._day = _stop  # type: ignore[method-assign]
    try:
        await game.play(ctx)
    except _Halt:
        pass
    return ctx


async def _through_day(game: Mafia, script: list) -> MockContext:
    """Run the first night and the first day, then stop before night 2."""
    ctx = _ctx(game, script)
    real_night = game._night
    seen = {"n": 0}

    async def _wrapped(ctx: MockContext) -> None:
        seen["n"] += 1
        if seen["n"] > 1:
            raise _Halt
        await real_night(ctx)

    game._night = _wrapped  # type: ignore[method-assign]
    try:
        await game.play(ctx)
    except _Halt:
        pass
    return ctx


def test_role_table_matches_configured_setup_for_every_player_count() -> None:
    """The mafia cap is documented. A doctor needs five players, a detective six."""
    meta = Mafia.metadata
    mismatches: list[str] = []
    for n in range(meta.player_count.minimum, meta.player_count.maximum + 1):
        for mafia_count in (1, 2, 3, 4):
            for doctor in (False, True):
                for detective in (False, True):
                    settings = {
                        "mafia_count": mafia_count,
                        "enable_doctor": doctor,
                        "enable_detective": detective,
                    }
                    roles = compose_roles(meta, n, settings, random.Random(n))
                    expected_mafia = min(mafia_count, max(1, (n - 2) // 2))
                    expected_doctor = int(doctor and n >= 5)
                    expected_detective = int(detective and n >= 6)
                    expected_villagers = (
                        n - expected_mafia - expected_doctor - expected_detective
                    )
                    if not (
                        roles.count("mafia") == expected_mafia
                        and roles.count("doctor") == expected_doctor
                        and roles.count("detective") == expected_detective
                        and roles.count("villager") == expected_villagers
                        and len(roles) == n
                        and set(roles) <= {"mafia", "doctor", "detective", "villager"}
                    ):
                        mismatches.append(
                            f"n={n} settings={settings} -> "
                            f"mafia={roles.count('mafia')} doctor={roles.count('doctor')} "
                            f"detective={roles.count('detective')} {roles}"
                        )
    assert not mismatches, "\n".join(mismatches[:40])


def test_default_yaml_override_of_two_mafia_is_dealt_at_four_and_five() -> None:
    """config/games.yaml sets mafia_count: 2 and both special roles default on."""
    meta = Mafia.metadata
    # The mafia cap gives 4-5 players one mafia. A doctor needs five players
    # and a detective six, so four get neither and five get only the doctor.
    expected = {4: (1, 0, 0, 3), 5: (1, 1, 0, 3)}
    for n in (4, 5):
        roles = compose_roles(
            meta,
            n,
            {"mafia_count": 2, "enable_doctor": True, "enable_detective": True},
            random.Random(0),
        )
        counts = tuple(
            roles.count(role) for role in ("mafia", "doctor", "detective", "villager")
        )
        assert counts == expected[n], (n, roles)


def test_same_match_seed_does_not_assign_roles_by_join_order() -> None:
    """Seating and the deal must not share one shuffle of the match seed."""
    from strife.matchmaking.seating import order_players, seating_rng

    meta = Mafia.metadata
    settings = {"mafia_count": 2, "enable_doctor": True, "enable_detective": True}
    deals: list[list[str]] = []
    for seed in range(12):
        # Lobby start seats with seating_rng(seed); the game is random.Random(seed).
        seated = order_players(
            _players(6), "random", seating_rng(seed), creator_id=1000
        )
        roles = compose_roles(meta, 6, settings, random.Random(seed))
        by_seat = {player.seat: roles[index] for index, player in enumerate(seated)}
        deals.append(
            [by_seat[player.seat] for player in seated if player.user_id == 1000]
        )
    # The creator is the first lobby member. That must not make them mafia every game.
    assert any(deal != ["mafia"] for deal in deals), deals


def test_cap_still_lets_town_outnumber_mafia_after_one_kill() -> None:
    """If a cap exists, one successful night kill must not hand mafia the game."""
    meta = Mafia.metadata
    for n in range(4, 13):
        for requested in range(1, 5):
            roles = compose_roles(
                meta,
                n,
                {
                    "mafia_count": requested,
                    "enable_doctor": True,
                    "enable_detective": True,
                },
                random.Random(n * 10 + requested),
            )
            mafia = roles.count("mafia")
            town = n - mafia
            assert mafia >= 1
            assert town - 1 > mafia, (n, requested, mafia, town, roles)
            assert roles.count("doctor") <= 1
            assert roles.count("detective") <= 1
            assert len(roles) == n


@pytest.mark.asyncio
async def test_detective_learns_the_night_victim_alignment() -> None:
    """Night actions are simultaneous. A kill must not erase the investigation."""
    game = _game(
        6,
        {"mafia_count": 1, "enable_doctor": True, "enable_detective": True},
        seed=2,
    )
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
    outcome, ctx = await _play(
        game,
        [
            (0, "kill", {"value": "3"}),
            (1, "protect", {"value": "4"}),
            (2, "investigate", {"value": "3"}),
            (0, "vote", {"value": "0"}),
            (1, "vote", {"value": "0"}),
            (2, "vote", {"value": "0"}),
            (4, "vote", {"value": "0"}),
            (5, "vote", {"value": "0"}),
        ],
    )
    reveals = _events(ctx, "detective_reveal")
    assert reveals, f"no detective_reveal; private={_private(ctx, 2)!r}"
    assert reveals[0]["target"] == 3
    assert reveals[0]["alignment"] == "town"
    assert "is **TOWN**" in _private(ctx, 2)
    assert "is **TOWN**" not in _private(ctx, 0)
    assert "is **TOWN**" not in _public(ctx)
    night = _events(ctx, "night_outcome")[0]
    assert night["victim"] == 3
    assert outcome.summary["winning_faction"] == "town"


@pytest.mark.asyncio
async def test_detective_still_learns_when_they_die_the_same_night() -> None:
    game = _game(
        6,
        {"mafia_count": 1, "enable_doctor": True, "enable_detective": True},
    )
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
            (0, "kill", {"value": "2"}),
            (1, "protect", {"value": "3"}),
            (2, "investigate", {"value": "0"}),
        ],
    )
    reveals = _events(ctx, "detective_reveal")
    assert reveals == [{"detective": 2, "target": 0, "alignment": "mafia"}]
    assert "is **MAFIA**" in _private(ctx, 2)
    assert "is **MAFIA**" not in _public(ctx)
    for seat in (0, 1, 3, 4, 5):
        assert "is **MAFIA**" not in _private(ctx, seat)


@pytest.mark.asyncio
async def test_doctor_save_blocks_the_consensus_kill_including_a_tie() -> None:
    # 5 players, 2 mafia, 3 town: not parity until a kill lands.
    async def run(protect: str) -> int | None:
        fresh = _game(
            5, {"mafia_count": 2, "enable_doctor": True, "enable_detective": False}
        )
        _force_roles(
            fresh,
            {0: "mafia", 1: "mafia", 2: "doctor", 3: "villager", 4: "villager"},
        )
        fresh.rng = random.Random(0)
        ctx = await _through_night(
            fresh,
            [
                (0, "kill", {"value": "3"}),
                (1, "kill", {"value": "4"}),
                (2, "protect", {"value": protect}),
            ],
        )
        return _events(ctx, "night_outcome")[0]["victim"]

    unprotected = await run("0")  # doctor protects a mafia, so the tie is not saved
    assert unprotected in {3, 4}, unprotected
    saved = await run(str(unprotected))
    assert saved is None


@pytest.mark.asyncio
async def test_split_mafia_votes_kill_one_of_the_tied_targets_only() -> None:
    victims = set()
    for seed in range(8):
        game = _game(
            5, {"mafia_count": 2, "enable_doctor": False, "enable_detective": False}
        )
        _force_roles(
            game,
            {0: "mafia", 1: "mafia", 2: "villager", 3: "villager", 4: "villager"},
        )
        game.rng = random.Random(seed)
        ctx = await _through_night(
            game,
            [
                (0, "kill", {"value": "2"}),
                (1, "kill", {"value": "3"}),
            ],
        )
        victim = _events(ctx, "night_outcome")[0]["victim"]
        victims.add(victim)
        assert victim in {2, 3}
        assert 4 in game.alive
    assert victims == {2, 3}


@pytest.mark.asyncio
async def test_majority_of_mafia_picks_beats_a_minority_pick() -> None:
    game = _game(
        7, {"mafia_count": 3, "enable_doctor": False, "enable_detective": False}
    )
    _force_roles(
        game,
        {
            0: "mafia",
            1: "mafia",
            2: "mafia",
            3: "villager",
            4: "villager",
            5: "villager",
            6: "villager",
        },
    )
    ctx = await _through_night(
        game,
        [
            (0, "kill", {"value": "3"}),
            (1, "kill", {"value": "3"}),
            (2, "kill", {"value": "4"}),
        ],
    )
    assert _events(ctx, "night_outcome")[0]["victim"] == 3
    assert 3 not in game.alive
    assert 4 in game.alive


@pytest.mark.asyncio
async def test_mafia_cannot_kill_a_teammate_or_themselves() -> None:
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
            (0, "kill", {"value": "1"}),
            (1, "kill", {"value": "0"}),
        ],
    )
    night = _events(ctx, "night_outcome")[0]
    assert night["victim"] is None
    assert game.role[0] == "mafia" and 0 in game.alive
    assert game.role[1] == "mafia" and 1 in game.alive


@pytest.mark.asyncio
async def test_illegal_and_dead_targets_do_not_crash_or_kill() -> None:
    game = _game(
        4, {"mafia_count": 1, "enable_doctor": False, "enable_detective": False}
    )
    _force_roles(game, {0: "mafia", 1: "villager", 2: "villager", 3: "villager"})
    ctx = await _through_day(
        game,
        [
            (0, "kill", {"value": "skip"}),
            (0, "vote", {"value": "99"}),
            (1, "vote", {"value": "-1"}),
            (2, "vote", {"value": "nope"}),
            (3, "vote", {"value": ""}),
        ],
    )
    assert _events(ctx, "night_outcome")[0]["victim"] is None
    assert _events(ctx, "day_outcome")[0]["lynched"] is None
    assert set(game.alive) == {0, 1, 2, 3}
    assert game._winner() is None


@pytest.mark.asyncio
async def test_no_elimination_does_not_end_the_game_early() -> None:
    game = _game(
        4, {"mafia_count": 1, "enable_doctor": False, "enable_detective": False}
    )
    _force_roles(game, {0: "mafia", 1: "villager", 2: "villager", 3: "villager"})

    class Stop(Exception):
        pass

    real_day = game._day

    async def _stop_after_night(ctx: MockContext) -> None:
        raise Stop

    game._day = _stop_after_night  # type: ignore[method-assign]
    ctx = _ctx(game, [(0, "kill", {"value": "skip"})])
    with pytest.raises(Stop):
        await game.play(ctx)
    assert _events(ctx, "night_outcome")[0]["victim"] is None
    assert game._winner() is None
    game._day = real_day  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_lone_vote_among_skips_does_not_lynch() -> None:
    """Skip is a ballot option: one vote against three skips lynches nobody.

    This test used to assert the opposite (skips were dropped from the tally),
    which let a single vote lynch over a table that chose to skip.
    """
    game = _game(
        4, {"mafia_count": 1, "enable_doctor": False, "enable_detective": False}
    )
    _force_roles(game, {0: "mafia", 1: "villager", 2: "villager", 3: "villager"})
    ctx = await _through_day(
        game,
        [
            (0, "kill", {"value": "skip"}),
            (0, "vote", {"value": "1"}),
            (1, "vote", {"value": "skip"}),
            (2, "vote", {"value": "skip"}),
            (3, "vote", {"value": "skip"}),
        ],
    )
    assert _events(ctx, "day_outcome")[0]["lynched"] is None
    assert 1 in game.alive


@pytest.mark.asyncio
async def test_unique_majority_lynches_and_ties_do_not() -> None:
    game = _game(
        4, {"mafia_count": 1, "enable_doctor": False, "enable_detective": False}
    )
    _force_roles(game, {0: "mafia", 1: "villager", 2: "villager", 3: "villager"})
    ctx = await _through_day(
        game,
        [
            (0, "kill", {"value": "skip"}),
            (0, "vote", {"value": "1"}),
            (1, "vote", {"value": "0"}),
            (2, "vote", {"value": "1"}),
            (3, "vote", {"value": "0"}),
        ],
    )
    assert _events(ctx, "day_outcome")[0]["lynched"] is None

    game2 = _game(
        4, {"mafia_count": 1, "enable_doctor": False, "enable_detective": False}
    )
    _force_roles(game2, {0: "mafia", 1: "villager", 2: "villager", 3: "villager"})
    outcome2, ctx2 = await _play(
        game2,
        [
            (0, "kill", {"value": "skip"}),
            (0, "vote", {"value": "0"}),
            (1, "vote", {"value": "0"}),
            (2, "vote", {"value": "0"}),
            (3, "vote", {"value": "1"}),
        ],
    )
    assert _events(ctx2, "day_outcome")[0]["lynched"] == 0
    assert outcome2.summary["winning_faction"] == "town"
    assert outcome2.results[0] == Result.LOSS
    assert all(outcome2.results[s] == Result.WIN for s in (1, 2, 3))


@pytest.mark.asyncio
async def test_self_vote_counts_and_dead_players_are_not_asked_to_vote() -> None:
    game = _game(
        4, {"mafia_count": 1, "enable_doctor": False, "enable_detective": False}
    )
    _force_roles(game, {0: "mafia", 1: "villager", 2: "villager", 3: "villager"})
    _outcome, ctx = await _play(
        game,
        [
            (0, "kill", {"value": "3"}),
            (0, "vote", {"value": "0"}),
            (1, "vote", {"value": "0"}),
            (2, "vote", {"value": "1"}),
        ],
    )
    votes = _events(ctx, "day_outcome")[0]["votes"]
    assert "3" not in {str(k) for k in votes}
    assert 3 not in votes
    assert _events(ctx, "day_outcome")[0]["lynched"] == 0


@pytest.mark.asyncio
async def test_player_who_left_does_not_keep_a_ballot() -> None:
    game = _game(
        4, {"mafia_count": 1, "enable_doctor": False, "enable_detective": False}
    )
    _force_roles(game, {0: "mafia", 1: "villager", 2: "villager", 3: "villager"})
    # Without seat 1 the day is 1-1 and nobody is lynched.
    # Seat 1's ballot for seat 2 is the only vote that would lynch seat 2.
    ctx = await _through_day(
        game,
        [
            (0, "kill", {"value": "skip"}),
            (1, "vote", {"value": "2"}),
            (1, "forfeit", {"reason": "forfeit", "removed": True}, LogEntryKind.SYSTEM),
            (0, "vote", {"value": "2"}),
            (2, "vote", {"value": "3"}),
            (3, "vote", {"value": "skip"}),
        ],
    )
    assert 1 not in game.alive
    assert 1 in game.forfeited
    day = _events(ctx, "day_outcome")[0]
    assert str(day["votes"].get(1, day["votes"].get("1"))) in {"2", 2}
    assert day["lynched"] is None, day


@pytest.mark.asyncio
async def test_forfeit_that_reaches_parity_is_not_undone_by_the_lynch() -> None:
    """1 mafia and 2 town. A town member leaves, reaching parity, then votes land."""
    game = _game(
        4, {"mafia_count": 1, "enable_doctor": False, "enable_detective": False}
    )
    _force_roles(game, {0: "mafia", 1: "villager", 2: "villager", 3: "villager"})
    outcome, ctx = await _play(
        game,
        [
            (0, "kill", {"value": "3"}),
            (1, "forfeit", {"reason": "forfeit", "removed": True}, LogEntryKind.SYSTEM),
            (0, "vote", {"value": "1"}),
            (2, "vote", {"value": "0"}),
        ],
    )
    day = _events(ctx, "day_outcome")
    assert not day or day[0]["lynched"] is None
    assert not any("lynched" in line.lower() for line in game.history)
    assert outcome.summary["winning_faction"] == "mafia"
    assert 0 in game.alive and 2 in game.alive
    assert outcome.results[0] == Result.WIN
    assert outcome.results[1] == Result.LOSS
    assert outcome.results[2] == Result.LOSS


@pytest.mark.asyncio
async def test_last_human_forfeit_does_not_award_both_factions() -> None:
    game = _game(
        4, {"mafia_count": 1, "enable_doctor": False, "enable_detective": False}
    )
    _force_roles(game, {0: "mafia", 1: "villager", 2: "villager", 3: "villager"})
    outcome = game.forfeit_end_outcome(1, "forfeit")
    faction_winners = {
        seat for seat, result in outcome.results.items() if result == Result.WIN
    }
    factions = {game.role[seat] == "mafia" for seat in faction_winners}
    assert outcome.summary.get("winning_faction") in {"town", "mafia"}
    assert factions != {True, False}
    assert "unknown" not in (outcome.summary.get("winning_faction") or "")
    view = await game.final_view(MockContext(game, emoji=EMOJI), outcome)
    blob = _view_text(view).lower()
    assert "unknown wins" not in blob


@pytest.mark.asyncio
async def test_forfeit_of_last_mafia_awards_town_only() -> None:
    game = _game(
        4, {"mafia_count": 1, "enable_doctor": False, "enable_detective": False}
    )
    _force_roles(game, {0: "mafia", 1: "villager", 2: "villager", 3: "villager"})
    outcome = game.forfeit_end_outcome(0, "forfeit")
    assert outcome.summary["winning_faction"] == "town"
    assert outcome.results[0] == Result.LOSS
    assert all(outcome.results[s] == Result.WIN for s in (1, 2, 3))


@pytest.mark.asyncio
async def test_public_views_hide_roles_and_investigations() -> None:
    game = _game(
        6,
        {"mafia_count": 2, "enable_doctor": True, "enable_detective": True},
    )
    _force_roles(
        game,
        {
            0: "mafia",
            1: "mafia",
            2: "doctor",
            3: "detective",
            4: "villager",
            5: "villager",
        },
    )
    ctx = await _through_day(
        game,
        [
            (0, "kill", {"value": "4"}),
            (1, "kill", {"value": "4"}),
            (2, "protect", {"value": "5"}),
            (3, "investigate", {"value": "0"}),
            (0, "vote", {"value": "5"}),
            (1, "vote", {"value": "5"}),
            (2, "vote", {"value": "0"}),
            (3, "vote", {"value": "0"}),
            (5, "vote", {"value": "0"}),
        ],
    )
    public = _public(ctx)
    for marker in (
        "pick a victim",
        "protect one player",
        "learn one player's alignment",
        "No night action",
        "is **MAFIA**",
        "is **TOWN**",
        "Mafia teammates",
        "**Mafia**",
        "**Doctor**",
        "**Detective**",
        "**Villager**",
    ):
        assert marker not in public, marker
    assert "Mafia teammates" in _private(ctx, 0)
    assert "P1" in _private(ctx, 0)
    assert "Mafia teammates" not in _private(ctx, 2)
    assert "is **MAFIA**" in _private(ctx, 3)
    assert "is **MAFIA**" not in _private(ctx, 4)


@pytest.mark.asyncio
async def test_peek_does_not_reveal_another_players_role_or_investigation() -> None:
    game = _game(
        6,
        {"mafia_count": 1, "enable_doctor": True, "enable_detective": True},
    )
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
    ctx = _ctx(
        game,
        [
            (0, "kill", {"value": "3"}),
            (1, "protect", {"value": "4"}),
            (2, "investigate", {"value": "0"}),
        ],
    )

    class Halt(Exception):
        pass

    async def _halt(_ctx_obj: MockContext) -> None:
        raise Halt

    game._day = _halt  # type: ignore[method-assign]
    with pytest.raises(Halt):
        await game.play(ctx)
    for seat in range(6):
        ctx.queries.clear()
        handled = await game.handle_query(seat, "peek", ctx)
        assert handled
        blob = _view_text(ctx.queries[-1])
        assert game.role[seat].title() in blob
        if game.role[seat] == "detective":
            # The detective's own result stays on Peek for a closed inbox.
            assert blob.count("P0 is **MAFIA**") == 1, blob
        else:
            assert "is **MAFIA**" not in blob
        assert "is **TOWN**" not in blob
        if game.role[seat] != "mafia":
            assert "Mafia teammates" not in blob
    ctx.queries.clear()
    assert await game.handle_query(3, "night_act", ctx)
    assert "no night action" in _view_text(ctx.queries[-1]).lower()


@pytest.mark.asyncio
async def test_duplicate_display_names_are_distinguishable_in_the_vote_list() -> None:
    game = _game(
        4, {"mafia_count": 1, "enable_doctor": False, "enable_detective": False}
    )
    for player in game.players:
        player.display_name = "Alex"
    ctx = _ctx(game, [])
    view = game._day_view(ctx)
    labels = []
    for child in view.containers[0].children:
        for item in getattr(child, "items", []) or []:
            if isinstance(item, Select) and item.source == "vote":
                labels = [
                    choice.label for choice in item.choices if choice.value != "skip"
                ]
    assert len(labels) == 4
    assert len(set(labels)) == 4, labels


@pytest.mark.asyncio
async def test_replay_of_a_tie_and_a_save_matches_and_shows_the_winner() -> None:
    # Six players is the smallest table dealt two mafia, a doctor and a detective.
    settings = {"mafia_count": 2, "enable_doctor": True, "enable_detective": True}
    roles = {
        0: "mafia",
        1: "mafia",
        2: "doctor",
        3: "detective",
        4: "villager",
        5: "villager",
    }
    game = _game(6, settings)
    _force_roles(game, roles)
    game.rng = random.Random(3)
    outcome, ctx = await _play(
        game,
        [
            # Night 1: both mafia pick 4 and the doctor saves 4.
            (0, "kill", {"value": "4"}),
            (1, "kill", {"value": "4"}),
            (2, "protect", {"value": "4"}),
            (3, "investigate", {"value": "0"}),
            # Day 1: town lynches villager 5, leaving two mafia and three town.
            (0, "vote", {"value": "5"}),
            (1, "vote", {"value": "5"}),
            (2, "vote", {"value": "5"}),
            (3, "vote", {"value": "5"}),
            (4, "vote", {"value": "5"}),
            (5, "vote", {"value": "0"}),
            # Night 2: the mafia split between 4 and 3. The tie is drawn from
            # the game RNG, and either kill gives mafia parity.
            (0, "kill", {"value": "4"}),
            (1, "kill", {"value": "3"}),
            (2, "protect", {"value": "2"}),
            (3, "investigate", {"value": "1"}),
        ],
    )
    nights = _events(ctx, "night_outcome")
    assert nights[0]["victim"] is None, nights
    assert _events(ctx, "day_outcome")[0]["lynched"] == 5
    assert nights[1]["victim"] in {3, 4}, nights
    assert outcome.summary["winning_faction"] == "mafia"

    replay_game = _game(6, settings, seed=99)
    _force_roles(replay_game, roles)
    replay_game.rng = random.Random(3)
    # run_replay raises ReplayDivergence when a re-run event differs from the log.
    frames = await run_replay(replay_game, ctx.recorded, emoji=EMOJI, started_at=None)
    assert frames
    assert replay_game.alive == game.alive
    assert replay_game.history == game.history
    assert frames[-1].turn_label == "Final"
    last = _view_text(frames[-1].view).lower()
    assert "mafia wins" in last, last


@pytest.mark.asyncio
async def test_timeouts_skip_the_action_and_do_not_kill_or_lynch() -> None:
    game = _game(
        4, {"mafia_count": 1, "enable_doctor": False, "enable_detective": False}
    )
    _force_roles(game, {0: "mafia", 1: "villager", 2: "villager", 3: "villager"})
    ctx = await _through_day(
        game,
        [
            (0, "timeout", {}, LogEntryKind.SYSTEM),
            (0, "timeout", {}, LogEntryKind.SYSTEM),
            (1, "timeout", {}, LogEntryKind.SYSTEM),
            (2, "timeout", {}, LogEntryKind.SYSTEM),
            (3, "timeout", {}, LogEntryKind.SYSTEM),
        ],
    )
    assert _events(ctx, "night_outcome")[0]["victim"] is None
    assert _events(ctx, "day_outcome")[0]["lynched"] is None


@pytest.mark.asyncio
async def test_hard_medium_and_easy_bots_finish_with_a_legal_outcome() -> None:
    failures: list[str] = []
    for difficulty in ("easy", "medium", "hard"):
        for n, settings in (
            (4, {"mafia_count": 1, "enable_doctor": False, "enable_detective": False}),
            (6, {"mafia_count": 2, "enable_doctor": True, "enable_detective": True}),
            (8, {"mafia_count": 3, "enable_doctor": True, "enable_detective": True}),
            (12, {"mafia_count": 4, "enable_doctor": True, "enable_detective": True}),
        ):
            for seed in range(3 if difficulty == "easy" else 1):
                game = _game(
                    n,
                    settings,
                    seed=seed + n,
                    bots=True,
                    difficulty=difficulty,
                )
                ctx = _ctx(game, [])
                try:
                    outcome = await asyncio.wait_for(game.play(ctx), timeout=20)
                except Exception as exc:  # noqa: BLE001
                    failures.append(f"{difficulty} n={n} seed={seed}: {exc!r}")
                    continue
                winner = outcome.summary.get("winning_faction")
                mafia_alive = sum(1 for s in game.alive if game.role[s] == "mafia")
                town_alive = sum(1 for s in game.alive if game.role[s] != "mafia")
                if winner == "town":
                    ok = mafia_alive == 0
                elif winner == "mafia":
                    ok = mafia_alive >= town_alive and mafia_alive > 0
                else:
                    ok = False
                if not ok:
                    failures.append(
                        f"{difficulty} n={n} seed={seed}: winner={winner} "
                        f"alive mafia={mafia_alive} town={town_alive}"
                    )
                for seat, result in outcome.results.items():
                    if seat in game.forfeited and result != Result.LOSS:
                        failures.append(f"forfeit not a loss seat {seat}")
    assert not failures, "\n".join(failures)


@pytest.mark.asyncio
async def test_fuzz_illegal_inputs_never_crash_and_keep_invariants() -> None:
    rng = random.Random(20261017)
    failures: list[str] = []

    class FuzzContext(MockContext):
        def __init__(self, game: Mafia) -> None:
            super().__init__(game, emoji=EMOJI, script=[])
            self._rng = rng

        async def request_inputs(
            self, view, *, actors, sources=None, until="all", per_seat=None, **kwargs
        ):  # type: ignore[no-untyped-def]
            await self.update(view)
            results = {}
            for seat in sorted(actors):
                role = self._game.role[seat]
                if self._game._phase == "night":
                    source = {
                        "mafia": "kill",
                        "doctor": "protect",
                        "detective": "investigate",
                    }[role]
                else:
                    source = "vote"
                roll = self._rng.randrange(10)
                alive = sorted(self._game.alive)
                if self._game.day >= 6:
                    town = [s for s in alive if self._game.role[s] != "mafia"]
                    mafia = [s for s in alive if self._game.role[s] == "mafia"]
                    if self._game._phase == "night" and role == "mafia" and town:
                        value = str(town[0])
                    elif self._game._phase == "day" and mafia:
                        value = str(mafia[0])
                    else:
                        value = str(alive[0])
                elif roll == 0:
                    value = "skip"
                elif roll == 1:
                    value = "nope"
                elif roll == 2:
                    value = str(self._rng.choice([-1, 99, 0]))
                elif roll == 3 and role == "mafia":
                    mates = [s for s in alive if self._game.role[s] == "mafia"]
                    value = str(self._rng.choice(mates))
                elif roll == 4:
                    value = str(seat)
                else:
                    options = alive
                    if self._game._phase == "day" and self._rng.random() < 0.2:
                        value = "skip"
                    else:
                        value = str(self._rng.choice(options))
                from strife.engine.players import Move

                move = Move(actor_seat=seat, source=source, args={"value": value})
                self.log.record(move)
                results[seat] = move
            return results

    for seed in range(40):
        rng.seed(seed)
        n = rng.randint(4, 12)
        settings = {
            "mafia_count": rng.randint(1, 4),
            "enable_doctor": rng.choice([True, False]),
            "enable_detective": rng.choice([True, False]),
        }
        game = Mafia(_players(n), settings, random.Random(seed))
        ctx = FuzzContext(game)
        try:
            outcome = await asyncio.wait_for(game.play(ctx), timeout=10)
        except Exception as exc:  # noqa: BLE001
            failures.append(
                f"seed={seed} n={n} {settings}: {type(exc).__name__}: {exc}"
            )
            continue
        winner = outcome.summary.get("winning_faction")
        mafia_alive = sum(1 for s in game.alive if game.role[s] == "mafia")
        town_alive = len(game.alive) - mafia_alive
        legal = (winner == "town" and mafia_alive == 0) or (
            winner == "mafia" and mafia_alive >= town_alive and mafia_alive > 0
        )
        if not legal:
            failures.append(
                f"seed={seed} illegal winner {winner} mafia={mafia_alive} town={town_alive}"
            )
        public = _public(ctx)
        for marker in (
            "is **MAFIA**",
            "is **TOWN**",
            "Mafia teammates",
            "pick a victim",
        ):
            if marker in public:
                failures.append(f"seed={seed} public leak {marker}")
        for owner, view in ctx.private:
            blob = _view_text(view)
            if "is **MAFIA**" in blob or "is **TOWN**" in blob:
                if game.role[owner] != "detective":
                    failures.append(f"seed={seed} alignment leaked to seat {owner}")
        if len(game.alive) + len({s for s in range(n) if s not in game.alive}) != n:
            failures.append(f"seed={seed} alive set corrupt")
    assert not failures, "\n".join(failures[:20])


def test_bot_move_targets_are_legal_for_every_difficulty() -> None:
    for difficulty in ("easy", "medium", "hard"):
        for seed in range(10):
            game = _game(
                8,
                {"mafia_count": 2, "enable_doctor": True, "enable_detective": True},
                seed=seed,
                bots=True,
                difficulty=difficulty,
            )
            game._phase = "night"
            for seat, role in game.role.items():
                if role == "villager":
                    continue
                source, args = choose_mafia_move(game, difficulty, seat)
                target = args["target"]
                assert (
                    source
                    == {
                        "mafia": "kill",
                        "doctor": "protect",
                        "detective": "investigate",
                    }[role]
                )
                assert target in game.alive
                if role == "mafia":
                    assert game.role[target] != "mafia"
            game._phase = "day"
            for seat in game.alive:
                source, args = choose_mafia_move(game, difficulty, seat)
                assert source == "vote"
                assert args["target"] == "skip" or args["target"] in game.alive
                if args["target"] != "skip":
                    assert (
                        args["target"] != seat
                        or game.role[seat] != "mafia"
                        or difficulty == "easy"
                    )


def test_day_and_night_views_stay_inside_discord_limits() -> None:
    from strife.presentation.compiler import Compiler
    from strife.routing.cache import InMemoryPayloadCache
    from strife.routing.custom_id import CustomIdEncoder

    names = [f"Player {i:02d} with a longish nickname" for i in range(12)]
    game = _game(
        12,
        {"mafia_count": 4, "enable_doctor": True, "enable_detective": True},
        names=names,
    )
    ctx = _ctx(game, [])
    game._phase = "night"
    game._night_views = {0: game._day_view(ctx)}
    views = [
        game._day_view(ctx),
        game._public_view(
            ctx, lead="Night falls across the town...", prefix_emoji="timer"
        ),
    ]
    encoder = CustomIdEncoder(InMemoryPayloadCache(), signing_key=b"test-signing-key")
    compiler = Compiler(EMOJI, encoder)
    for view in views:
        compiled = compiler.compile(view, resource_id=1, prefix="g")
        assert compiled is not None
        blob = _view_text(view)
        assert len(blob) <= 4000
        for child in view.containers[0].children:
            buttons = [
                item
                for item in getattr(child, "items", []) or []
                if isinstance(item, Button)
            ]
            selects = [
                item
                for item in getattr(child, "items", []) or []
                if isinstance(item, Select)
            ]
            assert len(buttons) <= 5
            assert len(selects) <= 1
            for button in buttons:
                assert len(button.label) <= 80
            for select in selects:
                assert len(select.choices) <= 25
                for choice in select.choices:
                    assert 1 <= len(choice.label) <= 100
                    assert 1 <= len(choice.value) <= 100
                    assert choice.value == "skip" or choice.value.isdigit()
