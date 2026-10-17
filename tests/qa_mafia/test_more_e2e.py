"""Discord-harness follow-ups for Mafia bugs found in the logic probes."""

from __future__ import annotations

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import forfeit, start_match
from tests.harness.render import all_public_text, selects
from tests.harness.users import FakeUser
from tests.qa_mafia.test_e2e import (
    _as_dict,
    _end,
    _kill_message,
    _move,
    _msg_with_source,
    _night_act,
    _user_roles,
    _vote,
    _wait_source,
)


@pytest.mark.timeout(120)
async def test_stale_night_kill_menu_is_rejected(harness: BotHarness) -> None:
    """Night 1's kill menu must not still submit a night 2 kill."""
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
    try:
        roles = await _user_roles(harness, thread.id, humans)
        mafia = next(human for human in humans if roles[human.id] == "mafia")
        town = [human for human in humans if human is not mafia]

        async def _kill_ready() -> bool:
            return _kill_message(mafia) is not None

        await harness.wait_for(_kill_ready, timeout=8.0, message="night 1 kill menu missing")
        first_menu = _kill_message(mafia)
        assert first_menu is not None
        first_id = int(first_menu["id"])
        victim = town[0]
        await _night_act(mafia, thread.id, "kill", victim)
        await _wait_source(harness, thread.id, "vote")
        for human in humans:
            if human is victim:
                continue
            await _vote(human, thread.id, "skip")

        async def _night_two() -> bool:
            menu = _kill_message(mafia)
            return menu is not None and int(menu["id"]) != first_id

        await harness.wait_for(_night_two, timeout=15.0, message="night 2 kill menu missing")
        row = await harness.match_row(thread_id=thread.id)
        assert row is not None
        seats = await harness.player_seats(int(row["id"]))
        dead_value = str(seats[victim.id])
        stale = harness.discord.get_message(first_id)
        assert stale is not None
        result = await mafia.select(stale, [dead_value], source="kill")
        await harness.settle()
        row = await harness.match_row(thread_id=thread.id)
        assert row is not None
        kills = [
            move
            for move in await harness.moves(int(row["id"]))
            if move["source"] == "kill"
        ]
        nights = [
            move
            for move in await harness.moves(int(row["id"]))
            if move["source"] == "night_outcome"
        ]
        assert len(kills) < 2 and len(nights) < 2, (
            f"night 1 kill menu resolved night 2 with dead target {dead_value}: "
            f"kills={kills!r} nights={nights!r} reply={result.text()!r}"
        )
    finally:
        await _end(harness, thread.id, humans)


@pytest.mark.timeout(120)
async def test_closed_dms_after_prompt_do_not_name_the_detective(
    harness: BotHarness,
) -> None:
    """A failed result DM must not announce who the detective is, and peek must still show it."""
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
    roles = await _user_roles(harness, thread.id, humans)
    by_role: dict[str, list[FakeUser]] = {}
    for human in humans:
        by_role.setdefault(roles[human.id], []).append(human)
    mafia = by_role["mafia"][0]
    doctor = by_role["doctor"][0]
    detective = by_role["detective"][0]
    victim = by_role["villager"][0]

    async def _prompts_ready() -> bool:
        return _kill_message(mafia) is not None and any(
            sel.source == "investigate" and not sel.disabled
            for message in detective.dms()
            for sel in selects(message)
        )

    await harness.wait_for(_prompts_ready, timeout=8.0, message="night prompts missing")
    before = all_public_text(harness, thread.id)
    harness.discord.close_dms(detective.id)
    await _night_act(mafia, thread.id, "kill", victim)
    await _night_act(doctor, thread.id, "protect", victim)
    await _night_act(detective, thread.id, "investigate", mafia)
    await _wait_source(harness, thread.id, "vote")

    public = all_public_text(harness, thread.id)
    fresh = public[len(before) :] if public.startswith(before) else public
    problems: list[str] = []
    if "Couldn't DM" in fresh or harness.shows(fresh, "match.dm_failed", player=detective.name):
        problems.append(f"public night resolution named the detective:\n{fresh[-1200:]}")
    board = _msg_with_source(detective.visible_messages(thread.id), "peek")
    peeked = await detective.click(board, source="peek")
    if "is **MAFIA**" not in peeked.text():
        problems.append(f"peek did not return the investigation:\n{peeked.text()!r}")
    if "is **MAFIA**" in public:
        problems.append("investigation text was posted in the thread")
    assert not problems, "\n".join(problems)
    await _end(harness, thread.id, humans)


@pytest.mark.timeout(150)
async def test_player_who_voted_and_left_does_not_swing_the_lynch(
    harness: BotHarness,
) -> None:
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
    try:
        roles = await _user_roles(harness, thread.id, humans)
        by_role: dict[str, list[FakeUser]] = {}
        for human in humans:
            by_role.setdefault(roles[human.id], []).append(human)
        mafia = by_role["mafia"][0]
        doctor = by_role["doctor"][0]
        detective = by_role["detective"][0]
        villagers = by_role["villager"]
        saved = villagers[0]
        await _night_act(mafia, thread.id, "kill", saved)
        await _night_act(doctor, thread.id, "protect", saved)
        await _night_act(detective, thread.id, "investigate", mafia)
        await _wait_source(harness, thread.id, "vote")
        row = await harness.match_row(thread_id=thread.id)
        assert row is not None
        night = await _move(harness, thread.id, "night_outcome")
        assert night is not None
        assert _as_dict(night["arguments"]).get("victim") is None, night

        town = [human for human in humans if human is not mafia]
        leaver = town[0]
        dissenter = town[1]
        target = town[2]
        other = town[3]
        skippers = [human for human in town if human not in {leaver, dissenter}]
        await _vote(leaver, thread.id, target)
        reply = await forfeit(leaver, thread.id)
        assert "forfeit" in reply.lower(), reply
        await _vote(mafia, thread.id, target)
        await _vote(dissenter, thread.id, other)
        for human in skippers:
            if human is leaver:
                continue
            await _vote(human, thread.id, "skip")

        async def _resolved() -> bool:
            return await _move(harness, thread.id, "day_outcome") is not None

        await harness.wait_for(_resolved, timeout=15.0, message="day never resolved")
        day = await _move(harness, thread.id, "day_outcome")
        assert day is not None
        lynched = _as_dict(day["arguments"]).get("lynched")
        seats = await harness.player_seats(int(row["id"]))
        assert lynched is None, (
            f"leaver {leaver.name} still lynched {target.name}; day={day['arguments']!r} "
            f"seats={seats}"
        )
    finally:
        await _end(harness, thread.id, humans)
