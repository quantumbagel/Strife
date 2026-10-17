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
    panel = opened.message
    for follow in opened.followups:
        panel = follow
    if panel is None and user.ephemerals():
        panel = user.ephemerals()[-1]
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


async def _roles_from_log(
    harness: BotHarness, thread_id: int, humans: list[FakeUser]
) -> dict[int, str]:
    row = await harness.match_row(thread_id=thread_id)
    assert row is not None
    match_id = int(row["id"])

    async def _ready() -> bool:
        return any(
            move["source"] == "roles_assigned" for move in await harness.moves(match_id)
        )

    await harness.wait_for(_ready, timeout=8.0, message="roles_assigned was not logged")
    move = next(
        row for row in await harness.moves(match_id) if row["source"] == "roles_assigned"
    )
    by_seat = {
        int(seat): str(role) for seat, role in (_args(move).get("roles") or {}).items()
    }
    seats = await harness.player_seats(match_id)
    return {human.id: by_seat[seats[human.id]] for human in humans}


async def _peek(user: FakeUser, thread_id: int) -> str:
    board = await wait_source(user.harness, thread_id, "peek")
    result = await user.click(board, source="peek")
    return result.text()


@pytest.mark.timeout(120)
async def test_detective_result_is_private_when_dms_are_closed(
    harness: BotHarness,
) -> None:
    """Closed DMs still deliver the investigation, and the thread does not name the detective."""
    humans = [
        harness.alice,
        harness.bob,
        harness.carol,
        harness.dave,
        harness.eve,
        harness.owner,
    ]
    for human in humans:
        harness.discord.close_dms(human.id)
    thread = await start_match(
        harness,
        "mafia",
        creator=humans[0],
        joiners=humans[1:],
        settings={
            "mafia_count": 1,
            "enable_doctor": True,
            "enable_detective": True,
        },
    )
    roles = await _roles_from_log(harness, thread.id, humans)
    grouped = _by_role(roles, humans)
    mafia = grouped["mafia"][0]
    detective = grouped["detective"][0]
    villager = grouped["villager"][0]
    if grouped.get("doctor"):
        await _night_act(grouped["doctor"][0], thread.id, "protect", villager)
    await _night_act(mafia, thread.id, "kill", villager)
    await _night_act(detective, thread.id, "investigate", mafia)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    reveal = await _outcome(harness, int(row["id"]), "detective_reveal")
    alignment = str(reveal["alignment"]).upper()
    public = all_public_text(harness, thread.id)
    assert alignment not in public
    assert alignment in private_blob(detective)
    assert alignment in await _peek(detective, thread.id)


@pytest.mark.timeout(120)
async def test_failed_result_dm_does_not_name_the_detective(
    harness: BotHarness,
) -> None:
    """Closing DMs after the prompt must not announce who was due the result."""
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

    async def _prompt_ready() -> bool:
        return any(
            sel.source == "investigate" and not sel.disabled
            for message in detective.dms()
            for sel in selects(message)
        )

    await harness.wait_for(_prompt_ready, timeout=8.0, message="investigate prompt missing")
    harness.discord.close_dms(detective.id)
    await _night_act(mafia, thread.id, "kill", victim)
    await _night_act(doctor, thread.id, "protect", victim)
    await _night_act(detective, thread.id, "investigate", mafia)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    reveal = await _outcome(harness, int(row["id"]), "detective_reveal")
    alignment = str(reveal["alignment"]).upper()
    public = all_public_text(harness, thread.id)
    assert alignment not in public
    assert not harness.shows(public, "match.dm_failed", player=detective.name), public[-1500:]
    peeked = await _peek(detective, thread.id)
    assert alignment in peeked
    for human in humans:
        if human is detective:
            continue
        assert alignment not in private_blob(human)


@pytest.mark.timeout(90)
async def test_small_table_states_the_dealt_setup(harness: BotHarness) -> None:
    """Four players are dealt one mafia plus the specials the toggles turn on."""
    humans = [harness.alice, harness.bob, harness.carol, harness.dave]
    thread = await start_match(
        harness, "mafia", creator=harness.alice, joiners=humans[1:]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])

    async def _announced() -> bool:
        moves = await harness.moves(match_id)
        dealt = any(move["source"] == "roles_assigned" for move in moves)
        return dealt and "dealt setup" in all_public_text(harness, thread.id).lower()

    await harness.wait_for(_announced, timeout=8.0, message="the dealt setup was not posted")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    move = next(
        item for item in await harness.moves(match_id) if item["source"] == "roles_assigned"
    )
    roles = [str(role) for role in (_args(move).get("roles") or {}).values()]
    stored = row["settings"]
    if isinstance(stored, str):
        stored = json.loads(stored)
    requested = int((stored or {}).get("mafia_count", 2))
    public = all_public_text(harness, thread.id).lower()
    assert roles.count("mafia") == 1
    assert requested > 1
    assert "1 mafia" in public
    assert "capped" in public
    assert roles.count("doctor") == 1
    assert roles.count("detective") == 1
    assert "no doctor" not in public
    assert "no detective" not in public


def _kill_menu(user: FakeUser) -> dict[str, Any] | None:
    for message in reversed(user.dms()):
        for sel in selects(message):
            if sel.source == "kill" and not sel.disabled and sel.options:
                return message
    return None


@pytest.mark.timeout(90)
async def test_stale_night_kill_menu_is_rejected(harness: BotHarness) -> None:
    """Night 1's kill menu stays enabled and does not submit night 2."""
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
    mafia = _by_role(roles, humans)["mafia"][0]
    victim = next(human for human in humans if human is not mafia)

    async def _kill_ready() -> bool:
        return _kill_menu(mafia) is not None

    await harness.wait_for(_kill_ready, timeout=8.0, message="night 1 kill menu missing")
    first_menu = _kill_menu(mafia)
    assert first_menu is not None
    first_id = int(first_menu["id"])
    await _night_act(mafia, thread.id, "kill", victim)
    await wait_source(harness, thread.id, "vote")
    for human in humans:
        if human is victim:
            continue
        await _vote(human, thread.id, "skip")

    async def _night_two() -> bool:
        menu = _kill_menu(mafia)
        return menu is not None and int(menu["id"]) != first_id

    await harness.wait_for(_night_two, timeout=15.0, message="night 2 kill menu missing")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    seats = await harness.player_seats(int(row["id"]))
    stale = harness.discord.get_message(first_id)
    assert stale is not None
    await mafia.select(stale, [str(seats[victim.id])], source="kill")
    await harness.settle()
    moves = await harness.moves(int(row["id"]))
    kills = [move for move in moves if move["source"] == "kill"]
    nights = [move for move in moves if move["source"] == "night_outcome"]
    assert len(kills) < 2 and len(nights) < 2, (kills, nights)


def _option_labels(message: dict[str, Any], source: str, *, skip: str | None = None) -> list[str]:
    labels: list[str] = []
    for sel in selects(message):
        if sel.source != source:
            continue
        for label, value in sel.options:
            if skip is not None and value == skip:
                continue
            labels.append(label)
    return labels


@pytest.mark.timeout(90)
async def test_duplicate_nicks_are_distinguishable_in_the_menus(
    harness: BotHarness,
) -> None:
    """Players who share a nickname get distinct kill and vote rows."""
    humans = [harness.alice, harness.bob, harness.carol, harness.dave]
    for human in humans:
        harness.discord.members[(human.guild_id, human.id)].nick = "Alex"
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
    mafia = _by_role(roles, humans)["mafia"][0]

    async def _kill_ready() -> bool:
        return _kill_menu(mafia) is not None

    await harness.wait_for(_kill_ready, timeout=8.0, message="kill select missing")
    menu = _kill_menu(mafia)
    assert menu is not None
    kill_labels = _option_labels(menu, "kill")
    assert len(kill_labels) >= 2, kill_labels
    assert len(set(kill_labels)) == len(kill_labels), kill_labels
    target = next(
        value
        for sel in selects(menu)
        if sel.source == "kill"
        for _label, value in sel.options
    )
    await mafia.select(menu, [target], source="kill")
    board = await wait_source(harness, thread.id, "vote")
    vote_labels = _option_labels(board, "vote", skip="skip")
    assert len(vote_labels) >= 2, vote_labels
    assert len(set(vote_labels)) == len(vote_labels), vote_labels
