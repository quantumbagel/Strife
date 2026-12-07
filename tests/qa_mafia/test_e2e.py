"""End-to-end Mafia cases through the fake Discord harness.

Assertions describe the behavior a player should see. A failure is a bug repro.
"""

from __future__ import annotations

import json
from collections import Counter
from typing import Any

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import (
    apply_lobby_settings,
    assert_released,
    create_lobby,
    forfeit,
    join_lobby,
    live_game,
    start_match,
    wait_finished,
)
from tests.harness.render import (
    all_public_text,
    buttons,
    find_lobby,
    private_blob,
    refresh_message,
    selects,
    shows_user,
    text,
)
from tests.harness.users import FakeUser

_ROLE_MARKERS = (
    ("mafia", "Each night, pick a victim"),
    ("doctor", "Each night, protect one player from elimination."),
    ("detective", "Each night, learn one player's alignment."),
    ("villager", "No night action. Find and lynch the mafia."),
)


def _role_from_private(blob: str) -> str | None:
    for role, marker in _ROLE_MARKERS:
        if marker in blob:
            return role
    return None


def _msg_with_source(messages: list[dict[str, Any]], source: str) -> dict[str, Any]:
    for message in reversed(messages):
        for button in buttons(message):
            if button.source == source and button.custom_id and not button.disabled:
                return message
        for sel in selects(message):
            if sel.source == source and sel.custom_id and not sel.disabled:
                return message
    raise AssertionError(f"no enabled {source} control")


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        loaded = json.loads(value)
        return loaded if isinstance(loaded, dict) else {}
    return dict(value or {})


def _int_key_map(raw: dict[Any, Any]) -> dict[int, Any]:
    return {int(key): value for key, value in raw.items()}


async def _seat_roles(harness: BotHarness, thread_id: int) -> dict[int, str]:
    async def _ready() -> bool:
        try:
            game = live_game(harness, thread_id)
        except AssertionError:
            return False
        return bool(getattr(game, "role", None))

    await harness.wait_for(_ready, timeout=8.0, message="mafia session never registered")
    return {int(seat): str(role) for seat, role in live_game(harness, thread_id).role.items()}


async def _user_roles(
    harness: BotHarness, thread_id: int, humans: list[FakeUser]
) -> dict[int, str]:
    roles = await _seat_roles(harness, thread_id)
    row = await harness.match_row(thread_id=thread_id)
    assert row is not None
    seats = await harness.player_seats(int(row["id"]))
    return {human.id: roles[seats[human.id]] for human in humans}


async def _open_lobby(
    harness: BotHarness,
    humans: list[FakeUser],
    *,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    creator = humans[0]
    lobby = await create_lobby(harness, creator, "mafia")
    for joiner in humans[1:]:
        lobby = find_lobby(harness, message_id=int(lobby["id"]))
        await joiner.click(lobby, source="join")
    if settings:
        lobby = await apply_lobby_settings(creator, lobby, settings)
    return find_lobby(harness, message_id=int(lobby["id"]))


async def _ready_and_thread(
    harness: BotHarness, lobby: dict[str, Any], humans: list[FakeUser]
) -> Any:
    channel_id = harness.games_channel_id
    before = {
        ch.id
        for ch in harness.discord.channels.values()
        if ch.parent_id == channel_id and ch.type in (10, 11, 12)
    }
    for human in humans:
        lobby = find_lobby(harness, message_id=int(lobby["id"]))
        await human.click(lobby, source="ready")
    await harness.wait_for(
        lambda: any(
            ch.id not in before
            and ch.parent_id == channel_id
            and ch.type in (10, 11, 12)
            for ch in harness.discord.channels.values()
        ),
        timeout=20.0,
        message="mafia thread was not created",
    )
    thread = harness.discord.newest_thread(channel_id)
    assert thread is not None
    return thread


async def _end(harness: BotHarness, thread_id: int, humans: list[FakeUser]) -> None:
    for human in humans:
        row = await harness.match_row(thread_id=thread_id)
        if row is None or row["status"] != "live":
            return
        await forfeit(human, thread_id)
    row = await harness.match_row(thread_id=thread_id)
    if row is not None and row["status"] == "live":
        await wait_finished(harness, int(row["id"]), timeout=15.0)


def _kill_message(user: FakeUser) -> dict[str, Any] | None:
    for message in reversed(user.dms() + user.ephemerals()):
        for sel in selects(message):
            if sel.source == "kill" and sel.custom_id and not sel.disabled and sel.options:
                return message
    return None


async def _select_kill(user: FakeUser, thread_id: int, value: str) -> Any:
    message = _kill_message(user)
    if message is None:
        board = _msg_with_source(user.visible_messages(thread_id), "night_act")
        opened = await user.click(board, source="night_act")
        message = opened.message or (user.ephemerals()[-1] if user.ephemerals() else None)
        assert message is not None
        message = user.harness.discord.get_message(int(message["id"])) or message
    return await user.select(message, [value], source="kill")


async def _night_act(
    user: FakeUser, thread_id: int, source: str, target: FakeUser
) -> None:
    pools = list(reversed(user.dms())) + list(reversed(user.ephemerals()))
    for message in pools:
        for sel in selects(message):
            if sel.source != source or sel.disabled or not sel.options:
                continue
            value = next((v for lab, v in sel.options if lab == target.name), None)
            if value is None:
                continue
            await user.select(message, [value], source=source)
            return
    board = _msg_with_source(user.visible_messages(thread_id), "night_act")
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


async def _vote(user: FakeUser, thread_id: int, target: FakeUser | str) -> Any:
    board = _msg_with_source(user.visible_messages(thread_id), "vote")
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
        return await user.select(board, [value], source="vote")
    raise AssertionError(f"{user.name} has no vote for {wanted}")


async def _wait_source(harness: BotHarness, thread_id: int, source: str) -> None:
    await harness.wait_for(
        lambda: any(
            sel.source == source and not sel.disabled
            for message in harness.thread_messages(thread_id)
            for sel in selects(message)
        ),
        timeout=20.0,
        message=f"{source} select never opened",
    )


async def _move(harness: BotHarness, thread_id: int, source: str) -> dict[str, Any] | None:
    row = await harness.match_row(thread_id=thread_id)
    if row is None:
        return None
    for move in await harness.moves(int(row["id"])):
        if move["source"] == source:
            return move
    return None


@pytest.mark.timeout(90)
async def test_small_table_lobby_rules_match_the_deal(harness: BotHarness) -> None:
    """Defaults are 2 mafia, Doctor On, Detective On. A small table's card shows the
    smaller deal it gets, naming the saved value, and the deal matches the card."""
    problems: list[str] = []
    on, off = harness.t("lobby.on_label"), harness.t("lobby.off_label")

    def adjusted(rule: str, requested: str, players: int) -> str:
        return harness.t(
            "lobby.rule_adjusted", rule=rule, requested=requested, players=players
        )

    groups = (
        (
            [harness.alice, harness.bob, harness.carol, harness.dave],
            [
                adjusted("Mafia Count: 1", "2", 4),
                adjusted(f"Doctor: {off}", on, 4),
                adjusted(f"Detective: {off}", on, 4),
            ],
            {"mafia": 1, "doctor": 0, "detective": 0},
        ),
        (
            [harness.alice, harness.bob, harness.carol, harness.dave, harness.eve],
            [
                adjusted("Mafia Count: 1", "2", 5),
                f"Doctor: {on}",
                adjusted(f"Detective: {off}", on, 5),
            ],
            {"mafia": 1, "doctor": 1, "detective": 0},
        ),
    )
    for humans, card_lines, card_deal in groups:
        lobby = await _open_lobby(harness, humans)
        rules = text(lobby).splitlines()
        for line in card_lines:
            assert line in rules, (line, rules)
        thread = await _ready_and_thread(harness, lobby, humans)
        try:
            roles = list((await _user_roles(harness, thread.id, humans)).values())
            counts = Counter(roles)
            dealt = {role: counts[role] for role in card_deal}
            if dealt != card_deal:
                problems.append(f"n={len(humans)} card={card_deal} dealt={dict(counts)}")
            row = await harness.match_row(thread_id=thread.id)
            assert row is not None
            stored = _as_dict(row["settings"])
            public = all_public_text(harness, thread.id).lower()
            told = (
                counts["mafia"] == int(stored.get("mafia_count", 2))
                and counts["doctor"] == int(bool(stored.get("enable_doctor", True)))
                and counts["detective"] == int(bool(stored.get("enable_detective", True)))
            )
            corrected = any(
                phrase in public
                for phrase in ("capped", "no doctor", "no detective", "1 mafia")
            )
            if not told and not corrected:
                problems.append(
                    f"n={len(humans)} card/settings={stored} dealt={dict(counts)} "
                    f"public_has_no_correction"
                )
        finally:
            await _end(harness, thread.id, humans)
            await assert_released(harness, *humans)
    assert not problems, "\n".join(problems)


@pytest.mark.timeout(90)
async def test_lobby_card_follows_the_table_as_players_join_and_leave(
    harness: BotHarness,
) -> None:
    """With 4 mafia saved, the card shows the deal for each table size."""
    on, off = harness.t("lobby.on_label"), harness.t("lobby.off_label")

    def adjusted(rule: str, requested: str, players: int) -> str:
        return harness.t(
            "lobby.rule_adjusted", rule=rule, requested=requested, players=players
        )

    def expected(players: int) -> list[str]:
        mafia = {1: 1, 2: 1, 3: 1, 4: 1, 5: 1, 6: 2}[players]
        return [
            adjusted(f"Mafia Count: {mafia}", "4", players),
            f"Doctor: {on}" if players >= 5 else adjusted(f"Doctor: {off}", on, players),
            f"Detective: {on}"
            if players >= 6
            else adjusted(f"Detective: {off}", on, players),
        ]

    def assert_card(lobby: dict[str, Any], players: int) -> None:
        rules = text(refresh_message(harness, lobby)).splitlines()
        for line in expected(players):
            assert line in rules, (players, line, rules)

    lobby = await create_lobby(harness, harness.alice, "mafia")
    lobby = await apply_lobby_settings(harness.alice, lobby, {"mafia_count": 4})
    assert_card(lobby, 1)
    joiners = [harness.bob, harness.carol, harness.dave, harness.eve, harness.owner]
    for players, joiner in enumerate(joiners, start=2):
        lobby = await join_lobby(harness, lobby, joiner)
        assert_card(lobby, players)
    await harness.owner.click(refresh_message(harness, lobby), source="leave")
    lobby = refresh_message(harness, lobby)
    assert not shows_user(lobby, harness.owner)
    assert_card(lobby, 5)


@pytest.mark.timeout(90)
async def test_six_player_default_deal_matches_the_lobby(harness: BotHarness) -> None:
    humans = [
        harness.alice,
        harness.bob,
        harness.carol,
        harness.dave,
        harness.eve,
        harness.owner,
    ]
    lobby = await _open_lobby(harness, humans)
    on = harness.t("lobby.on_label")
    rules = text(lobby).splitlines()
    for line in ("Mafia Count: 2", f"Doctor: {on}", f"Detective: {on}"):
        assert line in rules, (line, rules)
    thread = await _ready_and_thread(harness, lobby, humans)
    try:
        counts = Counter((await _user_roles(harness, thread.id, humans)).values())
        assert counts["mafia"] == 2, counts
        assert counts["doctor"] == 1, counts
        assert counts["detective"] == 1, counts
    finally:
        await _end(harness, thread.id, humans)


@pytest.mark.timeout(90)
async def test_detective_learns_nothing_when_the_target_dies_that_night(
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
    roles = await _user_roles(harness, thread.id, humans)
    by_role: dict[str, list[FakeUser]] = {}
    for human in humans:
        by_role.setdefault(roles[human.id], []).append(human)
    mafia = by_role["mafia"][0]
    doctor = by_role["doctor"][0]
    detective = by_role["detective"][0]
    villagers = by_role["villager"]
    victim = villagers[0]
    other = villagers[1] if len(villagers) > 1 else doctor

    await _night_act(mafia, thread.id, "kill", victim)
    await _night_act(doctor, thread.id, "protect", other)
    await _night_act(detective, thread.id, "investigate", victim)
    await _wait_source(harness, thread.id, "vote")

    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    reveals = [
        move
        for move in await harness.moves(int(row["id"]))
        if move["source"] == "detective_reveal"
    ]
    public = all_public_text(harness, thread.id)
    night = next(
        move
        for move in await harness.moves(int(row["id"]))
        if move["source"] == "night_outcome"
    )
    seats = await harness.player_seats(int(row["id"]))
    assert _as_dict(night["arguments"]).get("victim") == seats[victim.id]
    assert "is **TOWN**" not in public
    assert "is **MAFIA**" not in public
    for human in humans:
        if human is detective:
            continue
        assert "is **TOWN**" not in private_blob(human)
    # The investigation and the kill are the same night. The detective still
    # has to learn that the dead player was town; death does not reveal a role.
    assert reveals, private_blob(detective)
    assert "is **TOWN**" in private_blob(detective)

    for human in humans:
        if human is victim:
            continue
        await _vote(human, thread.id, mafia)
    await harness.wait_for(
        lambda: "town wins" in all_public_text(harness, thread.id).lower(),
        timeout=20.0,
        message="town did not win after the lynch",
    )


@pytest.mark.timeout(90)
async def test_closed_dms_drop_the_detective_result(harness: BotHarness) -> None:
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

    async def _dms_ready() -> bool:
        return all(_role_from_private(private_blob(human)) for human in humans)

    await harness.wait_for(_dms_ready, timeout=8.0, message="role DMs were not delivered")
    by_role: dict[str, list[FakeUser]] = {}
    for human in humans:
        by_role.setdefault(roles[human.id], []).append(human)
    mafia = by_role["mafia"][0]
    doctor = by_role["doctor"][0]
    detective = by_role["detective"][0]
    victim = by_role["villager"][0]
    harness.discord.close_dms(detective.id)

    await _night_act(mafia, thread.id, "kill", victim)
    await _night_act(doctor, thread.id, "protect", doctor)
    await _night_act(detective, thread.id, "investigate", mafia)
    await _wait_source(harness, thread.id, "vote")

    board = _msg_with_source(detective.visible_messages(thread.id), "peek")
    peeked = await detective.click(board, source="peek")
    public = all_public_text(harness, thread.id)
    assert "is **MAFIA**" not in public
    assert "is **TOWN**" not in public
    for human in humans:
        if human is detective:
            continue
        assert "is **MAFIA**" not in private_blob(human)
    recoverable = "is **MAFIA**" in private_blob(detective) or "is **MAFIA**" in peeked.text()
    assert recoverable, (
        f"detective could not recover the result\n"
        f"peek={peeked.text()!r}\n"
        f"private={private_blob(detective)!r}\n"
        f"public={public[-1500:]}"
    )


@pytest.mark.timeout(120)
async def test_join_order_does_not_determine_roles(harness: BotHarness) -> None:
    """The creator and the next player to join must not be the mafia every game."""
    humans = [
        harness.alice,
        harness.bob,
        harness.carol,
        harness.dave,
        harness.eve,
        harness.owner,
    ]
    fixed = ["mafia", "mafia", "doctor", "detective", "villager", "villager"]
    deals: list[list[str]] = []
    for _ in range(2):
        thread = await start_match(
            harness,
            "mafia",
            creator=humans[0],
            joiners=humans[1:],
            settings={
                "mafia_count": 2,
                "enable_doctor": True,
                "enable_detective": True,
            },
        )
        try:
            roles = await _user_roles(harness, thread.id, humans)
            deals.append([roles[human.id] for human in humans])
        finally:
            await _end(harness, thread.id, humans)
            await assert_released(harness, *humans)
    assert deals != [fixed, fixed], deals


async def _logged_seat_roles(harness: BotHarness, thread_id: int) -> dict[int, str]:
    """Seat roles from this match's ``roles_assigned`` row."""

    async def _ready() -> bool:
        return await _move(harness, thread_id, "roles_assigned") is not None

    await harness.wait_for(_ready, timeout=8.0, message="roles_assigned was not logged")
    move = await _move(harness, thread_id, "roles_assigned")
    assert move is not None
    raw = _as_dict(move["arguments"]).get("roles") or {}
    return {int(seat): str(role) for seat, role in raw.items()}


@pytest.mark.timeout(150)
async def test_last_human_forfeit_names_a_faction(harness: BotHarness) -> None:
    """One human and five bots, two mafia. The human leaves with a mafia bot alive."""
    # Seating is random, so Alice is one of the two mafia in a third of deals.
    # Restart until she is; as mafia she still has to act, so night 1 waits.
    for _attempt in range(30):
        thread = await start_match(
            harness,
            "mafia",
            creator=harness.alice,
            joiners=[],
            bots=5,
            settings={
                "mafia_count": 2,
                "enable_doctor": True,
                "enable_detective": True,
            },
        )
        row = await harness.match_row(thread_id=thread.id)
        assert row is not None
        match_id = int(row["id"])
        seat_roles = await _logged_seat_roles(harness, thread.id)
        alice_seat = (await harness.player_seats(match_id))[harness.alice.id]
        if seat_roles[alice_seat] == "mafia":
            break
        current = await harness.match_row(match_id=match_id)
        if current is not None and current["status"] == "live":
            await forfeit(harness.alice, thread.id)
        await harness.wait_status(match_id, "completed", "abandoned")
        await assert_released(harness, harness.alice)
    else:
        raise AssertionError("Alice was never dealt mafia")
    mafia_seats = {seat for seat, role in seat_roles.items() if role == "mafia"}
    assert mafia_seats - {alice_seat}, (alice_seat, seat_roles)
    current = await harness.match_row(match_id=match_id)
    assert current is not None and current["status"] == "live", current
    await forfeit(harness.alice, thread.id)
    finished = await wait_finished(harness, int(row["id"]))
    public = all_public_text(harness, thread.id).lower()
    outcome = _as_dict(finished["outcome"])
    summary = _as_dict(outcome.get("summary"))
    results = _int_key_map(_as_dict(outcome.get("results")))
    winners = {seat for seat, result in results.items() if result == "win"}
    winner_factions = {seat_roles[seat] == "mafia" for seat in winners if seat in seat_roles}
    assert summary.get("winning_faction") in {"town", "mafia"}, summary
    assert winner_factions != {True, False}, (results, seat_roles)
    assert "unknown wins" not in public, public[-2000:]


@pytest.mark.timeout(90)
async def test_forged_teammate_kill_is_rejected(harness: BotHarness) -> None:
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
            "mafia_count": 2,
            "enable_doctor": True,
            "enable_detective": True,
        },
    )
    roles = await _user_roles(harness, thread.id, humans)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    seats = await harness.player_seats(int(row["id"]))
    mafia = [human for human in humans if roles[human.id] == "mafia"]
    assert len(mafia) == 2, roles
    doctor = next(human for human in humans if roles[human.id] == "doctor")
    detective = next(human for human in humans if roles[human.id] == "detective")
    villager = next(human for human in humans if roles[human.id] == "villager")

    async def _offered(user: FakeUser) -> list[str]:
        message = _kill_message(user)
        if message is None:
            board = _msg_with_source(user.visible_messages(thread.id), "night_act")
            opened = await user.click(board, source="night_act")
            message = opened.message or user.ephemerals()[-1]
            message = user.harness.discord.get_message(int(message["id"])) or message
        for sel in selects(message):
            if sel.source == "kill":
                return [value for _label, value in sel.options]
        return []

    for killer, teammate in (mafia[0], mafia[1]), (mafia[1], mafia[0]):
        offered = await _offered(killer)
        forged = str(seats[teammate.id])
        assert forged not in offered, offered
        await _select_kill(killer, thread.id, forged)

    await _night_act(doctor, thread.id, "protect", villager)
    await _night_act(detective, thread.id, "investigate", villager)

    async def _resolved() -> bool:
        return await _move(harness, thread.id, "night_outcome") is not None

    await harness.wait_for(_resolved, timeout=15.0, message="forged night never resolved")
    night = await _move(harness, thread.id, "night_outcome")
    assert night is not None
    victim = _as_dict(night["arguments"]).get("victim")
    seat_roles = await _seat_roles(harness, thread.id)
    assert victim is None or seat_roles[int(victim)] != "mafia", (victim, seat_roles)


@pytest.mark.timeout(90)
async def test_villager_cannot_submit_the_mafia_kill(harness: BotHarness) -> None:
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
    roles = await _user_roles(harness, thread.id, humans)
    mafia = next(human for human in humans if roles[human.id] == "mafia")
    villager = next(human for human in humans if roles[human.id] == "villager")

    async def _kill_ready() -> bool:
        return _kill_message(mafia) is not None

    await harness.wait_for(_kill_ready, timeout=8.0, message="mafia kill select missing")
    message = _kill_message(mafia)
    assert message is not None
    target = next(
        value
        for sel in selects(message)
        if sel.source == "kill"
        for _label, value in sel.options
    )
    stolen = await villager.select(message, [target], source="kill")
    blob = stolen.text().lower()
    assert "cannot act" in blob or "not allowed" in blob, blob
    assert await _move(harness, thread.id, "night_outcome") is None
    await _end(harness, thread.id, humans)


@pytest.mark.timeout(90)
async def test_dead_player_and_second_click_do_not_vote(harness: BotHarness) -> None:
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
    roles = await _user_roles(harness, thread.id, humans)
    mafia = next(human for human in humans if roles[human.id] == "mafia")
    town = [human for human in humans if human is not mafia]
    victim = town[0]
    await _night_act(mafia, thread.id, "kill", victim)
    await _wait_source(harness, thread.id, "vote")

    board = _msg_with_source(harness.thread_messages(thread.id), "vote")
    stolen = await victim.select(board, ["skip"], source="vote")
    assert "cannot act" in stolen.text().lower() or "not allowed" in stolen.text().lower()

    first = await _vote(town[1], thread.id, mafia)
    assert "cannot act" not in first.text().lower()
    again = await _vote(town[1], thread.id, mafia)
    assert "cannot act" in again.text().lower() or "not allowed" in again.text().lower()

    await _vote(mafia, thread.id, mafia)
    await _vote(town[2], thread.id, mafia)

    async def _lynched() -> bool:
        day = await _move(harness, thread.id, "day_outcome")
        return day is not None

    await harness.wait_for(_lynched, timeout=15.0, message="day never resolved")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    seats = await harness.player_seats(int(row["id"]))
    day = await _move(harness, thread.id, "day_outcome")
    assert day is not None
    votes = _as_dict(_as_dict(day["arguments"]).get("votes"))
    assert str(seats[victim.id]) not in {str(key) for key in votes}
    assert seats[victim.id] not in votes
    assert str(votes.get(seats[town[1].id], votes.get(str(seats[town[1].id])))) == str(
        seats[mafia.id]
    )


@pytest.mark.timeout(90)
async def test_duplicate_nicks_are_distinguishable_in_the_kill_list(
    harness: BotHarness,
) -> None:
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
    try:
        roles = await _user_roles(harness, thread.id, humans)
        mafia = next(human for human in humans if roles[human.id] == "mafia")

        async def _ready() -> bool:
            return _kill_message(mafia) is not None

        await harness.wait_for(_ready, timeout=8.0, message="kill select missing")
        message = _kill_message(mafia)
        assert message is not None
        labels = [
            label
            for sel in selects(message)
            if sel.source == "kill"
            for label, _value in sel.options
        ]
        assert len(labels) >= 2, labels
        assert len(set(labels)) == len(labels), labels
    finally:
        await _end(harness, thread.id, humans)


@pytest.mark.timeout(90)
async def test_night_timeout_skips_without_a_public_kill(boot) -> None:
    harness = await boot(
        defaults={
            "turn_timeout_seconds": 3,
            "turn_warning_seconds": 1,
            "play_hang_seconds": 40,
        },
        games={"mafia": {"turn_timeout_seconds": 3}},
    )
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
    roles = await _user_roles(harness, thread.id, humans)
    mafia = next(human for human in humans if roles[human.id] == "mafia")
    await _wait_source(harness, thread.id, "vote")

    # Moves are written in the background, so the day can show first.
    async def _night_logged() -> bool:
        return await _move(harness, thread.id, "night_outcome") is not None

    await harness.wait_for(_night_logged, timeout=8.0, message="night_outcome was not logged")
    night = await _move(harness, thread.id, "night_outcome")
    assert night is not None
    assert _as_dict(night["arguments"]).get("victim") is None
    public = all_public_text(harness, thread.id).lower()
    assert "was eliminated" not in public
    assert "pick a victim" not in public
    assert "choose a target as" not in public
    for human in humans:
        await _vote(human, thread.id, mafia)
    await harness.wait_for(
        lambda: "town wins" in all_public_text(harness, thread.id).lower(),
        timeout=20.0,
        message="town did not win after the skipped night",
    )
