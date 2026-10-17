"""Mafia regressions: left seats, night results, setup, stale menus, names."""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import forfeit, start_match, wait_source
from tests.harness.render import all_public_text, private_blob, selects
from tests.harness.users import FakeUser

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(120)]

_ROLE_MARKERS = (
    ("mafia", "Each night, pick a victim"),
    ("doctor", "Each night, protect one player from elimination."),
    ("detective", "Each night, learn one player's alignment."),
    ("villager", "No night action. Find and lynch the mafia."),
)


def _args(move: dict[str, Any]) -> dict[str, Any]:
    raw = move["arguments"]
    if isinstance(raw, str):
        loaded = json.loads(raw)
        return loaded if isinstance(loaded, dict) else {}
    return dict(raw or {})


def _role_from_private(blob: str) -> str | None:
    for role, marker in _ROLE_MARKERS:
        if marker in blob:
            return role
    return None


async def _roles(harness: BotHarness, humans: list[FakeUser]) -> dict[int, str]:
    async def _ready() -> dict[int, str] | None:
        found = {
            human.id: role
            for human in humans
            if (role := _role_from_private(private_blob(human)))
        }
        return found if len(found) == len(humans) else None

    await harness.wait_for(_ready, timeout=8.0, message="mafia role DMs missing")
    found = await _ready()
    assert found is not None
    return found


def _by_role(roles: dict[int, str], humans: list[FakeUser]) -> dict[str, list[FakeUser]]:
    grouped: dict[str, list[FakeUser]] = {}
    for human in humans:
        grouped.setdefault(roles[human.id], []).append(human)
    return grouped


async def _night_act(
    user: FakeUser, thread_id: int, source: str, target: FakeUser
) -> None:
    messages = list(reversed(user.dms())) + list(reversed(user.ephemerals()))
    for message in messages:
        for sel in selects(message):
            if sel.source != source or sel.disabled or not sel.options:
                continue
            value = next((v for lab, v in sel.options if lab == target.name), None)
            if value is None:
                continue
            await user.select(message, [value], source=source)
            return
    board = await wait_source(user.harness, thread_id, "night_act")
    opened = await user.click(board, source="night_act")
    panel = opened.message or (user.ephemerals()[-1] if user.ephemerals() else None)
    assert panel is not None
    panel = user.harness.discord.get_message(int(panel["id"])) or panel
    for sel in selects(panel):
        if sel.source != source or not sel.options:
            continue
        value = next((v for lab, v in sel.options if lab == target.name), None)
        if value is None:
            continue
        await user.select(panel, [value], source=source)
        return
    raise AssertionError(f"{user.name} could not {source} {target.name}")


async def _vote(user: FakeUser, thread_id: int, target: FakeUser | str) -> None:
    board = await wait_source(user.harness, thread_id, "vote")
    wanted = "skip" if target == "skip" else target.name  # type: ignore[union-attr]
    for sel in selects(board):
        if sel.source != "vote" or not sel.options:
            continue
        value = next(
            (
                v
                for lab, v in sel.options
                if (wanted == "skip" and v == "skip") or lab == wanted
            ),
            None,
        )
        if value is None:
            continue
        await user.select(board, [value], source="vote")
        return
    raise AssertionError(f"{user.name} has no vote for {wanted}")


async def _outcome(harness: BotHarness, match_id: int, source: str) -> dict[str, Any]:
    async def _ready() -> bool:
        return any(move["source"] == source for move in await harness.moves(match_id))

    await harness.wait_for(_ready, timeout=15.0, message=f"{source} was not logged")
    move = next(row for row in await harness.moves(match_id) if row["source"] == source)
    return _args(move)


@pytest.mark.timeout(90)
async def test_vote_after_leaving_does_not_lynch(harness: BotHarness) -> None:
    """A ballot locked before a forfeit does not break a tie."""
    humans = [harness.alice, harness.bob, harness.carol, harness.dave]
    thread = await start_match(
        harness,
        "mafia",
        creator=harness.alice,
        joiners=humans[1:],
        settings={
            "mafia_count": 1,
            "enable_doctor": False,
            "enable_detective": False,
        },
    )
    roles = await _roles(harness, humans)
    grouped = _by_role(roles, humans)
    mafia = grouped["mafia"][0]
    town = grouped["villager"]
    victim, leaver, other = town
    await _night_act(mafia, thread.id, "kill", victim)
    await wait_source(harness, thread.id, "vote")
    await _vote(leaver, thread.id, other)
    reply = await forfeit(leaver, thread.id)
    assert harness.shows(reply, "match.forfeited"), reply
    await _vote(mafia, thread.id, other)
    await _vote(other, thread.id, mafia)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    day = await _outcome(harness, int(row["id"]), "day_outcome")
    seats = await harness.player_seats(int(row["id"]))
    ballots = {str(seat): value for seat, value in (day.get("votes") or {}).items()}
    assert ballots.get(str(seats[leaver.id])) == str(seats[other.id]), day
    assert day.get("lynched") is None, day


@pytest.mark.timeout(120)
async def test_save_locked_before_leaving_does_not_block_the_kill(
    harness: BotHarness,
) -> None:
    """A doctor who protects and then leaves does not save that target."""
    humans = [
        harness.alice,
        harness.bob,
        harness.carol,
        harness.dave,
        harness.eve,
        harness.owner,
    ]
    thread = await start_match(
        harness,
        "mafia",
        creator=harness.alice,
        joiners=humans[1:],
        settings={
            "mafia_count": 1,
            "enable_doctor": True,
            "enable_detective": True,
        },
    )
    roles = await _roles(harness, humans)
    grouped = _by_role(roles, humans)
    mafia = grouped["mafia"][0]
    doctor = grouped["doctor"][0]
    detective = grouped["detective"][0]
    victim = grouped["villager"][0]
    await _night_act(mafia, thread.id, "kill", victim)
    await _night_act(doctor, thread.id, "protect", victim)
    reply = await forfeit(doctor, thread.id)
    assert harness.shows(reply, "match.forfeited"), reply
    await _night_act(detective, thread.id, "investigate", mafia)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    seats = await harness.player_seats(int(row["id"]))
    night = await _outcome(harness, int(row["id"]), "night_outcome")
    assert night.get("victim") == seats[victim.id], night
    assert "left the game" in " ".join(night.get("history") or []).lower()


@pytest.mark.timeout(120)
async def test_detective_learns_the_player_killed_that_night(
    harness: BotHarness,
) -> None:
    """The kill and the investigation are the same night, so the result stands."""
    humans = [
        harness.alice,
        harness.bob,
        harness.carol,
        harness.dave,
        harness.eve,
        harness.owner,
    ]
    thread = await start_match(
        harness,
        "mafia",
        creator=harness.alice,
        joiners=humans[1:],
        settings={
            "mafia_count": 1,
            "enable_doctor": True,
            "enable_detective": True,
        },
    )
    roles = await _roles(harness, humans)
    grouped = _by_role(roles, humans)
    mafia = grouped["mafia"][0]
    doctor = grouped["doctor"][0]
    detective = grouped["detective"][0]
    villagers = grouped["villager"]
    victim = villagers[0]
    other = villagers[1] if len(villagers) > 1 else doctor
    await _night_act(mafia, thread.id, "kill", victim)
    await _night_act(doctor, thread.id, "protect", other)
    await _night_act(detective, thread.id, "investigate", victim)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    night = await _outcome(harness, match_id, "night_outcome")
    reveal = await _outcome(harness, match_id, "detective_reveal")
    assert night.get("victim") == seats[victim.id]
    assert int(reveal["target"]) == seats[victim.id]
    assert reveal["alignment"] == "town"
    public = all_public_text(harness, thread.id)
    assert reveal["alignment"].upper() not in public
    assert reveal["alignment"].upper() in private_blob(detective)
