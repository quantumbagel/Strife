"""Lobby and match lifecycle for every enabled game, through fake Discord."""

from __future__ import annotations

import contextlib
import json
import re
import secrets
from typing import Any
from unittest.mock import patch

import pytest

from strife.engine.metadata import OptionType
from strife.games.spyfall.game import Spyfall as SpyfallRules
from tests.harness.bot import BotHarness
from tests.harness.driver import (
    apply_lobby_settings,
    assert_released,
    create_lobby,
    forfeit,
    join_lobby,
    occupancy,
    open_settings,
    open_settings_tab,
    start_match,
    wait_resumed,
)
from tests.harness.render import (
    all_public_text,
    buttons,
    custom_id_for,
    find_live_rematch,
    modal_fields,
    private_blob,
    refresh_message,
    selects,
    shows_user,
    text,
)
from tests.harness.users import FakeUser

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(120)]


def _make_users(harness: BotHarness, names: list[str]) -> list[FakeUser]:
    users: list[FakeUser] = []
    for name in names:
        user_id = harness.discord.ids.next()
        harness.discord.add_user(user_id, name)
        harness.discord.add_member(harness.guild_id, user_id)
        users.append(FakeUser(harness, user_id, name, harness.guild_id))
    return users


def _thread_ids(harness: BotHarness, channel_id: int | None = None) -> set[int]:
    parent = int(channel_id or harness.games_channel_id)
    return {
        channel.id
        for channel in harness.discord.channels.values()
        if channel.parent_id == parent and channel.type in (10, 11, 12)
    }


def _limit_issues(message: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    content = str(message.get("content") or "")
    if len(content) > 2000:
        issues.append(f"message content is {len(content)} chars")
    blob = text(message)
    if len(blob) > 4000:
        issues.append(f"rendered text is {len(blob)} chars")
    for button in buttons(message):
        label = button.label or ""
        if len(label) > 80:
            issues.append(f"button label {label!r} is {len(label)} chars")
    for sel in selects(message):
        if len(sel.options) > 25:
            issues.append(f"select {sel.source} has {len(sel.options)} options")
        for label, value in sel.options:
            if len(label) > 100:
                issues.append(f"select label is {len(label)} chars")
            if len(value) > 100:
                issues.append(f"select value is {len(value)} chars")
    return issues


def _card_shows_setting(
    harness: BotHarness, card: str, title: str, value: object, *, players: int
) -> bool:
    """The card's line for *title* shows the saved *value*.

    Either as played, or named as the saved value the table overrides.
    """
    lines = card.splitlines()
    if f"{title}: {value}" in lines:
        return True
    suffix = harness.t("lobby.rule_adjusted", rule="", requested=value, players=players)
    return any(
        line.startswith(f"{title}: ") and line.endswith(suffix) for line in lines
    )


async def _end_lobby(user: FakeUser) -> None:
    if occupancy(user.harness, user.id) is None:
        return
    await user.slash(
        "strife", subcommand="lobby end", channel=user.harness.games_channel_id
    )


async def _abandon(harness: BotHarness, thread_id: int, *users: FakeUser) -> None:
    harness.discord.user_delete_channel(int(thread_id))
    await harness.settle()

    async def _free() -> bool:
        return all(occupancy(harness, user.id) is None for user in users)

    await harness.wait_for(
        _free, timeout=10, message="players stayed seated after the thread was deleted"
    )


async def _wait_live(harness: BotHarness, thread_id: int):
    async def _ready() -> bool:
        row = await harness.match_row(thread_id=thread_id)
        return bool(row and row["status"] == "live" and row["board_message_id"])

    await harness.wait_for(
        _ready, timeout=25, message=f"thread {thread_id} did not go live"
    )
    return await harness.match_row(thread_id=thread_id)


async def _board_with(
    harness: BotHarness, thread_id: int, source: str
) -> dict[str, Any]:
    def _found() -> bool:
        for message in reversed(harness.thread_messages(thread_id)):
            if any(
                button.source == source and not button.disabled
                for button in buttons(message)
            ):
                return True
        return False

    await harness.wait_for(_found, timeout=15, message=f"no enabled {source} control")
    for message in reversed(harness.thread_messages(thread_id)):
        if any(
            button.source == source and not button.disabled
            for button in buttons(message)
        ):
            return message
    raise AssertionError(source)


async def _assigned_roles(
    harness: BotHarness, thread_id: int
) -> tuple[list[str], dict]:
    row = None

    async def _ready() -> bool:
        nonlocal row
        row = await harness.match_row(thread_id=thread_id)
        if row is None:
            return False
        moves = await harness.moves(int(row["id"]))
        return any(move["source"] == "roles_assigned" for move in moves)

    await harness.wait_for(_ready, timeout=15, message="roles_assigned was not logged")
    assert row is not None
    moves = await harness.moves(int(row["id"]))
    args = next(
        move["arguments"] for move in moves if move["source"] == "roles_assigned"
    )
    if isinstance(args, str):
        args = json.loads(args)
    roles = [str(value) for value in (args.get("roles") or {}).values()]
    settings = row["settings"] or {}
    if isinstance(settings, str):
        settings = json.loads(settings)
    return roles, dict(settings)


async def _peek(user: FakeUser, thread_id: int) -> str:
    board = await _board_with(user.harness, thread_id, "peek")
    result = await user.click(board, source="peek")
    blob = result.text().strip()
    return blob or private_blob(user)


async def _night(user: FakeUser, thread_id: int, source: str, target: FakeUser) -> None:
    messages = list(reversed(user.dms())) + list(reversed(user.ephemerals()))
    for message in messages:
        for sel in selects(message):
            if sel.source != source or sel.disabled or not sel.options:
                continue
            value = next(
                (item for label, item in sel.options if label == target.name), None
            )
            if value is None:
                continue
            await user.select(message, [value], source=source)
            return
    board = await _board_with(user.harness, thread_id, "night_act")
    result = await user.click(board, source="night_act")
    panel = result.message
    for follow in result.followups:
        panel = follow
    if panel is None and user.ephemerals():
        panel = user.ephemerals()[-1]
    assert panel is not None, f"{user.name} got no night-action panel"
    panel = user.harness.discord.get_message(int(panel["id"])) or panel
    for sel in selects(panel):
        if sel.source != source or not sel.options:
            continue
        value = next(
            (item for label, item in sel.options if label == target.name), None
        )
        if value is None:
            continue
        await user.select(panel, [value], source=source)
        return
    raise AssertionError(f"{user.name} could not {source} {target.name}")


def _choice_values(choices: list[dict[str, Any]]) -> set[str]:
    return {str(choice.get("value")) for choice in choices}


async def test_leaving_the_guild_releases_the_player(harness: BotHarness) -> None:
    problems: list[str] = []
    lobby = await create_lobby(harness, harness.alice, "tictactoe")
    await join_lobby(harness, lobby, harness.bob)
    assert occupancy(harness, harness.alice.id) is not None
    other = await harness.add_guild("Elsewhere", users=[harness.alice])
    harness.discord.member_leave(harness.guild_id, harness.alice.id)
    await harness.settle()
    if occupancy(harness, harness.alice.id) is not None:
        problems.append("lobby creator still seated after leaving the guild")
    reply = ""
    try:
        result = await harness.alice.slash(
            "play", game="connect_four", channel=other.games_channel_id
        )
        reply = result.text()
    except Exception as exc:  # noqa: BLE001
        reply = repr(exc)
    # A successful /play seats her again, in the other server's new lobby.
    seat = occupancy(harness, harness.alice.id)
    if seat is None or seat.guild_id != other.guild_id:
        problems.append(
            "lobby creator could not play in another server after leaving the guild; "
            f"/play there said {reply[:400]!r}"
        )
    if occupancy(harness, harness.bob.id) is not None:
        await harness.bob.slash("strife", subcommand="lobby leave")
        if occupancy(harness, harness.bob.id) is not None:
            problems.append("a remaining member could not leave that lobby")

    thread = await start_match(
        harness, "tictactoe", creator=harness.carol, joiners=[harness.dave]
    )
    await _wait_live(harness, thread.id)
    assert occupancy(harness, harness.dave.id) is not None
    harness.discord.member_leave(harness.guild_id, harness.dave.id)
    # The forfeit writes to the database before any REST call, so settle()
    # can return while the gateway handler is still running.
    with contextlib.suppress(AssertionError):
        await assert_released(harness, harness.dave)
    row = await harness.match_row(thread_id=thread.id)
    if occupancy(harness, harness.dave.id) is not None:
        status = None if row is None else row["status"]
        problems.append(
            f"match player still seated after leaving the guild (match status {status})"
        )
    assert not problems, "\n".join(problems)


async def test_mafia_lobby_rules_match_the_dealt_roles(harness: BotHarness) -> None:
    """The card and the thread both state the deal for the current table.

    Mafia are capped at ``max(1, (players - 2) // 2)``, a doctor needs five
    players and a detective six. The card names the saved value it overrides.
    """
    on = harness.t("lobby.on_label")
    off = harness.t("lobby.off_label")
    problems: list[str] = []

    def _adjusted(rule: str, requested: str, players: int) -> str:
        return harness.t(
            "lobby.rule_adjusted", rule=rule, requested=requested, players=players
        )

    def _expect_card_lines(card: str, label: str, lines: list[str]) -> None:
        shown = card.splitlines()
        for line in lines:
            if line not in shown:
                problems.append(f"{label} card did not show {line!r}\n{card[-700:]}")

    async def _dealt_setup(thread_id: int) -> str:
        await harness.wait_for(
            lambda: "dealt setup" in all_public_text(harness, thread_id).lower(),
            timeout=15,
            message="the dealt setup was not posted",
        )
        return all_public_text(harness, thread_id).lower()

    def _counts(roles: list[str]) -> dict[str, int]:
        return {
            role: roles.count(role)
            for role in ("mafia", "doctor", "detective", "villager")
        }

    async def _scenario(
        humans: list[FakeUser], settings: dict[str, Any] | None
    ) -> tuple[str, list[str]]:
        lobby = await create_lobby(harness, humans[0], "mafia")
        if len(humans) > 1:
            lobby = await join_lobby(harness, lobby, *humans[1:])
        if settings:
            lobby = await apply_lobby_settings(humans[0], lobby, settings)
        card = text(refresh_message(harness, lobby))
        before = _thread_ids(harness)
        for human in humans:
            current = refresh_message(harness, lobby)
            await human.click(current, source="ready")
        await harness.wait_for(
            lambda: bool(_thread_ids(harness) - before),
            timeout=20,
            message="mafia did not start",
        )
        thread = harness.discord.newest_thread(harness.games_channel_id)
        assert thread is not None
        roles, _saved = await _assigned_roles(harness, thread.id)
        return card, roles, thread

    four = [harness.alice, harness.bob, harness.carol, harness.dave]
    card, roles, thread = await _scenario(
        four,
        {"mafia_count": 4, "enable_doctor": True, "enable_detective": True},
    )
    _expect_card_lines(
        card,
        "4p",
        [
            _adjusted("Mafia Count: 1", "4", 4),
            _adjusted(f"Doctor: {off}", on, 4),
            _adjusted(f"Detective: {off}", on, 4),
        ],
    )
    expected = {"mafia": 1, "doctor": 0, "detective": 0, "villager": 3}
    if _counts(roles) != expected:
        problems.append(
            f"4p with 4 mafia requested should deal {expected}, dealt {roles}"
        )
    stated = await _dealt_setup(thread.id)
    for phrase in ("1 mafia (capped from 4)", "no doctor", "no detective"):
        if phrase not in stated:
            problems.append(f"4p thread did not state {phrase!r}\n{stated[-700:]}")
    public = all_public_text(harness, thread.id)
    if "Your role:" in public or "Mafia teammates" in public:
        problems.append("public mafia thread contains a private role briefing")
    try:
        board = await _board_with(harness, thread.id, "peek")
        peeked = await harness.owner.click(board, source="peek")
        if "Your role:" in peeked.text():
            problems.append(f"spectator peek showed a role: {peeked.text()[:240]}")
    except Exception as exc:  # noqa: BLE001
        problems.append(f"spectator peek failed: {exc}")
    await _abandon(harness, thread.id, *four)

    five = [*four, harness.eve]
    card, roles, thread = await _scenario(five, None)
    _expect_card_lines(
        card,
        "5p",
        [
            _adjusted("Mafia Count: 1", "2", 5),
            f"Doctor: {on}",
            _adjusted(f"Detective: {off}", on, 5),
        ],
    )
    expected = {"mafia": 1, "doctor": 1, "detective": 0, "villager": 3}
    if _counts(roles) != expected:
        problems.append(
            f"5p with default settings should deal {expected}, dealt {roles}"
        )
    stated = await _dealt_setup(thread.id)
    for phrase in ("1 mafia (capped from 2), doctor", "no detective"):
        if phrase not in stated:
            problems.append(f"5p thread did not state {phrase!r}\n{stated[-700:]}")
    if "no doctor" in stated:
        problems.append(
            f"5p thread said 'no doctor' but dealt {roles}\n{stated[-700:]}"
        )
    await _abandon(harness, thread.id, *five)
    assert not problems, "\n".join(problems)


async def test_access_lists_cover_every_user_within_discord_limits(
    harness: BotHarness,
) -> None:
    blocked = _make_users(
        harness, [f"bl{i:02d}" for i in range(25)] + ["ZzBlacklistTarget"]
    )
    approved = _make_users(
        harness, [f"pa{i:02d}" for i in range(25)] + ["ZzPreapproveTarget"]
    )
    pending = _make_users(
        harness, [f"rq{i:02d}" for i in range(25)] + ["ZzPendingTarget"]
    )
    lobby = await create_lobby(harness, harness.alice, "tictactoe", private=True)

    added = None
    for user in blocked:
        added = await harness.alice.slash(
            "strife", subcommand="lobby blacklist-add", user=user
        )
    assert added is not None
    assert harness.shows(added.text(), "lobby.blacklist_added"), added.text()

    pre_ok = None
    for user in approved:
        pre_ok = await harness.alice.slash(
            "strife", subcommand="lobby preapprove", user=user
        )
    assert pre_ok is not None
    assert harness.shows(pre_ok.text(), "lobby.player_preapproved"), pre_ok.text()

    for user in pending:
        await user.click(refresh_message(harness, lobby), source="join")
    lobby = refresh_message(harness, lobby)
    card = text(lobby)
    assert "(26)" in card, card[-500:]

    problems: list[str] = []
    approve_choices = await harness.alice.autocomplete(
        "strife",
        focused="user",
        subcommand="lobby approve",
        user="ZzPendingTarget",
    )
    if str(pending[-1].id) not in _choice_values(approve_choices):
        problems.append(
            f"approve autocomplete missed the 26th request: {approve_choices}"
        )
    approve = next((sel for sel in selects(lobby) if sel.source == "approve"), None)
    deny = next((sel for sel in selects(lobby) if sel.source == "deny"), None)
    if approve is None or not any(
        value == str(pending[-1].id) for _, value in approve.options
    ):
        count = 0 if approve is None else len(approve.options)
        problems.append(
            f"lobby approve menu omits ZzPendingTarget while the card counts 26 "
            f"(menu options={count})"
        )
    if deny is None or not any(
        value == str(pending[-1].id) for _, value in deny.options
    ):
        count = 0 if deny is None else len(deny.options)
        problems.append(f"lobby deny menu omits ZzPendingTarget (menu options={count})")

    first_block = await harness.alice.autocomplete(
        "strife",
        focused="user",
        subcommand="lobby blacklist-remove",
        user=blocked[0].name,
    )
    if str(blocked[0].id) not in _choice_values(first_block):
        problems.append(f"blacklist autocomplete missed the first user: {first_block}")
    last_choices = await harness.alice.autocomplete(
        "strife",
        focused="user",
        subcommand="lobby blacklist-remove",
        user="ZzBlacklistTarget",
    )
    if str(blocked[-1].id) not in _choice_values(last_choices):
        problems.append(
            f"blacklist autocomplete missed ZzBlacklistTarget: {last_choices}"
        )
    last_pre = await harness.alice.autocomplete(
        "strife",
        focused="user",
        subcommand="lobby revoke-approval",
        user="ZzPreapproveTarget",
    )
    if str(approved[-1].id) not in _choice_values(last_pre):
        problems.append(f"revoke autocomplete missed ZzPreapproveTarget: {last_pre}")

    try:
        view = await open_settings(harness.alice, lobby)
        access = await open_settings_tab(harness.alice, view, "access")
    except Exception as exc:  # noqa: BLE001
        problems.append(f"access tab failed to open: {exc}")
        access = None
    if access is not None:
        if harness.shows(text(access), "common.error"):
            problems.append(f"access tab returned an error: {text(access)[:400]}")
        for source, label in (
            ("remove_blacklist", "blacklist"),
            ("revoke_approval", "preapprove"),
        ):
            sel = next(
                (item for item in selects(access) if item.source == source), None
            )
            if sel is None:
                problems.append(f"access tab has no {source} menu")
                continue
            if len(sel.options) > 25:
                problems.append(f"{label} menu has {len(sel.options)} options")
            names = " ".join(lab for lab, _value in sel.options)
            if (
                blocked[0].name not in names
                and approved[0].name not in names
                and "User ID:" in names
            ):
                problems.append(
                    f"{label} menu shows raw user ids instead of names: {sel.options[:2]}"
                )
        for issue in _limit_issues(access):
            problems.append(f"access tab {issue}")
    assert not problems, "\n".join(problems)


@pytest.mark.timeout(150)
async def test_detective_result_is_delivered_when_dms_are_closed(boot) -> None:
    harness = await boot(
        defaults={
            "turn_timeout_seconds": 40,
            "turn_warning_seconds": 10,
            "play_hang_seconds": 50,
        },
        games={"mafia": {"turn_timeout_seconds": 40}},
    )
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
    thread = await start_match(harness, "mafia", creator=humans[0], joiners=humans[1:])
    roles, _settings = await _assigned_roles(harness, thread.id)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    seats = await harness.player_seats(int(row["id"]))
    by_seat = {
        seat: next(human for human in humans if human.id == user_id)
        for user_id, seat in seats.items()
    }
    # roles_assigned values are in seat order of the dict; map via the move args.
    moves = await harness.moves(int(row["id"]))
    args = next(
        move["arguments"] for move in moves if move["source"] == "roles_assigned"
    )
    if isinstance(args, str):
        args = json.loads(args)
    role_by_seat = {
        int(seat): str(role) for seat, role in (args.get("roles") or {}).items()
    }
    by_role: dict[str, list[FakeUser]] = {}
    for seat, role in role_by_seat.items():
        by_role.setdefault(role, []).append(by_seat[seat])
    assert by_role.get("detective"), roles
    assert by_role.get("mafia"), roles
    detective = by_role["detective"][0]
    villager = by_role.get("villager", by_role.get("doctor", []))[0]
    for mafia in by_role["mafia"]:
        await _night(mafia, thread.id, "kill", villager)
    if by_role.get("doctor"):
        await _night(by_role["doctor"][0], thread.id, "protect", villager)
    await _night(detective, thread.id, "investigate", by_role["mafia"][0])

    async def _revealed() -> bool:
        current = await harness.moves(int(row["id"]))
        return any(move["source"] == "detective_reveal" for move in current)

    await harness.wait_for(
        _revealed, timeout=20, message="detective investigation never resolved"
    )
    private = private_blob(detective)
    public = all_public_text(harness, thread.id)
    assert "is **TOWN**" not in public and "is **MAFIA**" not in public, public[-600:]
    assert "is **TOWN**" in private or "is **MAFIA**" in private, private[-800:]


@pytest.mark.timeout(150)
async def test_mafia_and_spyfall_resume_with_the_same_secrets(boot) -> None:
    harness = await boot(
        defaults={
            "turn_timeout_seconds": 60,
            "turn_warning_seconds": 15,
            "play_hang_seconds": 60,
        },
        games={
            "mafia": {"turn_timeout_seconds": 60},
            "spyfall": {"turn_timeout_seconds": 60},
        },
    )
    problems: list[str] = []
    humans = [harness.alice, harness.bob, harness.carol, harness.dave]
    thread = await start_match(harness, "mafia", creator=humans[0], joiners=humans[1:])
    before = await _peek(harness.alice, thread.id)
    role = re.search(r"Your role: ([A-Za-z]+)", before)
    assert role, before
    await harness.restart()
    try:
        await wait_resumed(harness, thread.id)
    except AssertionError:
        pass
    row = await harness.match_row(thread_id=thread.id)
    if row is None or row["status"] != "live":
        problems.append(f"mafia resume status {None if row is None else row['status']}")
    else:
        after = await _peek(harness.alice, thread.id)
        if role.group(1) not in after:
            problems.append(
                f"mafia role changed across restart: {before!r} -> {after!r}"
            )
    if any(occupancy(harness, user.id) is not None for user in humans):
        await _abandon(harness, thread.id, *humans)

    spy_humans = [harness.alice, harness.bob, harness.carol]
    thread = await start_match(
        harness, "spyfall", creator=spy_humans[0], joiners=spy_humans[1:]
    )
    board = await _board_with(harness, thread.id, "peek")
    location_menu = next(sel for sel in selects(board) if sel.source == "location")
    if len(location_menu.options) > 25:
        problems.append(
            f"spyfall location menu has {len(location_menu.options)} options"
        )
    public = all_public_text(harness, thread.id)
    if "You are the spy" in public or "Secret location:" in public:
        problems.append("spyfall public thread contains a private briefing")
    peeks = {user.id: await _peek(user, thread.id) for user in spy_humans}
    await harness.restart()
    try:
        await wait_resumed(harness, thread.id)
    except AssertionError:
        pass
    row = await harness.match_row(thread_id=thread.id)
    if row is None or row["status"] != "live":
        problems.append(
            f"spyfall resume status {None if row is None else row['status']}"
        )
    else:
        for user in spy_humans:
            again = await _peek(user, thread.id)
            if "You are the spy" in peeks[user.id]:
                if "You are the spy" not in again:
                    problems.append(f"{user.name} lost the spy briefing after restart")
            else:
                locations = [
                    loc for loc in SpyfallRules.LOCATIONS if loc in peeks[user.id]
                ]
                if not locations or locations[0] not in again:
                    problems.append(
                        f"{user.name} location changed across restart: {peeks[user.id]!r} -> {again!r}"
                    )
    assert not problems, "\n".join(problems)


@pytest.mark.timeout(180)
async def test_player_counts_and_setting_bounds_for_every_game(
    harness: BotHarness,
) -> None:
    base = [harness.bob, harness.carol, harness.dave, harness.eve, harness.owner]
    pool = base + _make_users(harness, [f"qa{i:02d}" for i in range(7)])
    problems: list[str] = []
    on = harness.t("lobby.on_label")
    off = harness.t("lobby.off_label")

    async def _rules(lobby: dict[str, Any]) -> dict[str, Any]:
        view = await open_settings(harness.alice, lobby)
        view = await open_settings_tab(harness.alice, view, "rules")
        return harness.discord.get_message(int(view["id"])) or view

    for meta in harness.enabled_games():
        key = meta.key
        minimum = meta.player_count.min_players
        maximum = meta.player_count.max_players
        try:
            lobby = await create_lobby(harness, harness.alice, key)
            before = _thread_ids(harness)
            current = refresh_message(harness, lobby)
            if any(
                button.source == "ready" and not button.disabled
                for button in buttons(current)
            ):
                await harness.alice.click(current, source="ready")
                await harness.settle()
            if _thread_ids(harness) - before:
                problems.append(f"{key} started with only the creator")
            if minimum > 2:
                extra = minimum - 2
                lobby = await join_lobby(harness, lobby, *pool[:extra])
                for user in [harness.alice, *pool[:extra]]:
                    current = refresh_message(harness, lobby)
                    if any(button.source == "ready" for button in buttons(current)):
                        await user.click(current, source="ready")
                await harness.settle()
                if _thread_ids(harness) - before:
                    problems.append(f"{key} started with {minimum - 1} players")
            await _end_lobby(harness.alice)
            for user in pool[: max(0, minimum - 2)]:
                if occupancy(harness, user.id) is not None:
                    await user.slash("strife", subcommand="lobby leave")

            if maximum is None or maximum > len(pool):
                problems.append(f"{key} max {maximum} exceeds the test pool")
            else:
                lobby = await create_lobby(harness, harness.alice, key)
                join_id = custom_id_for(lobby, "join")
                additional = maximum - 1
                if additional:
                    lobby = await join_lobby(harness, lobby, *pool[:additional])
                lobby = refresh_message(harness, lobby)
                for issue in _limit_issues(lobby):
                    problems.append(f"{key} full lobby {issue}")
                overflow = pool[additional]
                result = await overflow.click_custom_id(lobby, join_id)
                lobby = refresh_message(harness, lobby)
                if shows_user(lobby, overflow):
                    problems.append(f"{key} seated a player past the maximum")
                if not harness.shows(result.text(), "errors.lobby_full"):
                    problems.append(f"{key} overflow reply: {result.text()[:240]}")
                await _end_lobby(harness.alice)
                for user in pool[:additional]:
                    if occupancy(harness, user.id) is not None:
                        await user.slash("strife", subcommand="lobby leave")

            if not meta.settings:
                continue
            lobby = await create_lobby(harness, harness.alice, key)
            for option in meta.settings:
                view = await _rules(lobby)
                title = (
                    "Host Color" if option.title == "Creator Color" else option.title
                )
                if option.type == OptionType.BOOL:
                    for raw, label in (("false", off), ("true", on)):
                        view = await _rules(lobby)
                        sel = next(
                            item
                            for item in selects(view)
                            if item.source == "opt"
                            and title.lower() in (item.placeholder or "").lower()
                        )
                        await harness.alice.select(view, [raw], custom_id=sel.custom_id)
                        card = text(refresh_message(harness, lobby))
                        if not _card_shows_setting(
                            harness, card, title, label, players=1
                        ):
                            problems.append(
                                f"{key} {title} did not stick at {label}: {card[-300:]}"
                            )
                    view = await _rules(lobby)
                    sel = next(
                        item
                        for item in selects(view)
                        if item.source == "opt"
                        and title.lower() in (item.placeholder or "").lower()
                    )
                    forged = await harness.bob.select(
                        view, ["false"], custom_id=sel.custom_id
                    )
                    card = text(refresh_message(harness, lobby))
                    if not harness.shows(forged.text(), "lobby.creator_only"):
                        problems.append(f"{key} missing host-only error for {title}")
                    if not _card_shows_setting(harness, card, title, on, players=1):
                        problems.append(f"{key} non-host changed {title}")
                    view = await _rules(lobby)
                    sel = next(
                        item
                        for item in selects(view)
                        if item.source == "opt"
                        and title.lower() in (item.placeholder or "").lower()
                    )
                    forged = await harness.alice.select(
                        view, ["yes"], custom_id=sel.custom_id
                    )
                    card = text(refresh_message(harness, lobby))
                    if _card_shows_setting(
                        harness, card, title, off, players=1
                    ) and not harness.shows(forged.text(), "common.error"):
                        problems.append(
                            f"{key} forged bool 'yes' stored {title} as off"
                        )
                    rejected = await harness.alice.slash(
                        "strife", subcommand="lobby option", key=option.key, value="yes"
                    )
                    if not harness.shows(rejected.text(), "lobby.invalid_option_value"):
                        problems.append(
                            f"{key} slash bool 'yes': {rejected.text()[:200]}"
                        )
                elif option.type == OptionType.INT:
                    minimum_i, maximum_i = (
                        int(option.minimum or 0),
                        int(option.maximum or 0),
                    )
                    span = maximum_i - minimum_i + 1
                    modal_label = harness.t(
                        "lobby.set_int_option_button", title=title.partition(" (")[0]
                    )
                    for bound in (minimum_i, maximum_i):
                        if span <= 25:
                            view = await _rules(lobby)
                            sel = next(
                                item
                                for item in selects(view)
                                if item.source == "opt"
                                and title.lower() in (item.placeholder or "").lower()
                            )
                            await harness.alice.select(
                                view, [str(bound)], custom_id=sel.custom_id
                            )
                        else:
                            view = await _rules(lobby)
                            button = next(
                                item
                                for item in buttons(view)
                                if item.source == "opt_modal"
                                and item.label == modal_label
                            )
                            opened = await harness.alice.click(
                                view, custom_id=button.custom_id
                            )
                            assert opened.modal, f"{key} {title} did not open a modal"
                            await harness.alice.submit_modal(
                                opened, **modal_fields(opened.modal, str(bound))
                            )
                        card = text(refresh_message(harness, lobby))
                        if not _card_shows_setting(
                            harness, card, title, bound, players=1
                        ):
                            problems.append(
                                f"{key} {title} did not stick at {bound}: {card[-300:]}"
                            )
                    for bad in (str(minimum_i - 1), str(maximum_i + 1), "abc"):
                        rejected = await harness.alice.slash(
                            "strife",
                            subcommand="lobby option",
                            key=option.key,
                            value=bad,
                        )
                        ok = harness.shows(
                            rejected.text(), "lobby.int_option_out_of_range"
                        ) or harness.shows(rejected.text(), "lobby.invalid_int_option")
                        if not ok:
                            problems.append(
                                f"{key} slash {title}={bad}: {rejected.text()[:200]}"
                            )
                    if span > 25:
                        view = await _rules(lobby)
                        button = next(
                            item
                            for item in buttons(view)
                            if item.source == "opt_modal" and item.label == modal_label
                        )
                        opened = await harness.alice.click(
                            view, custom_id=button.custom_id
                        )
                        rejected = await harness.alice.submit_modal(
                            opened, **modal_fields(opened.modal, "abc")
                        )
                        if (
                            not harness.shows(
                                rejected.text(), "lobby.invalid_int_option"
                            )
                            and "whole number" not in rejected.text().lower()
                        ):
                            problems.append(
                                f"{key} modal {title}=abc: {rejected.text()[:200]}"
                            )
                        opened = await harness.alice.click(
                            harness.discord.get_message(int(view["id"])) or view,
                            custom_id=button.custom_id,
                        )
                        rejected = await harness.alice.submit_modal(
                            opened, **modal_fields(opened.modal, str(maximum_i + 1))
                        )
                        if (
                            not harness.shows(
                                rejected.text(), "lobby.int_option_out_of_range"
                            )
                            and "between" not in rejected.text().lower()
                        ):
                            problems.append(
                                f"{key} modal {title}={maximum_i + 1}: {rejected.text()[:200]}"
                            )
                else:
                    for value in (option.choices or ())[:1] + (option.choices or ())[
                        -1:
                    ]:
                        view = await _rules(lobby)
                        sel = next(
                            item
                            for item in selects(view)
                            if item.source == "opt"
                            and title.lower() in (item.placeholder or "").lower()
                        )
                        label = "Host" if value == "creator" else value.capitalize()
                        if (label, value) not in sel.options:
                            problems.append(
                                f"{key} {title} missing choice {label}={value}"
                            )
                        await harness.alice.select(
                            view, [value], custom_id=sel.custom_id
                        )
                        card = text(refresh_message(harness, lobby))
                        if not _card_shows_setting(
                            harness, card, title, label, players=1
                        ):
                            problems.append(
                                f"{key} {title} did not stick at {value}: {card[-300:]}"
                            )
                    rejected = await harness.alice.slash(
                        "strife",
                        subcommand="lobby option",
                        key=option.key,
                        value="not-a-real-choice",
                    )
                    if not harness.shows(rejected.text(), "lobby.invalid_option_value"):
                        problems.append(
                            f"{key} slash bad choice: {rejected.text()[:200]}"
                        )
            await _end_lobby(harness.alice)
        except Exception as exc:  # noqa: BLE001
            problems.append(f"{key} setup failed: {type(exc).__name__}: {exc}")
            if occupancy(harness, harness.alice.id) is not None:
                try:
                    await _end_lobby(harness.alice)
                except Exception:  # noqa: BLE001
                    pass
            for user in [harness.alice, *pool]:
                if occupancy(harness, user.id) is not None:
                    try:
                        await user.slash("strife", subcommand="lobby leave")
                    except Exception:  # noqa: BLE001
                        pass
    assert not problems, "\n".join(problems)


@pytest.mark.timeout(180)
async def test_forfeit_stats_replay_and_board_limits_for_every_game(
    harness: BotHarness,
) -> None:
    problems: list[str] = []
    for meta in harness.enabled_games():
        key = meta.key
        bots = meta.player_count.min_players - 1
        try:
            with contextlib.ExitStack() as patches:
                if key == "mafia":
                    # The first draw is the lobby ID. Seed 3 gives Alice the night
                    # action so bots cannot eliminate her before she can forfeit.
                    entropy = patches.enter_context(
                        patch("strife.matchmaking.lobby_flow.secrets")
                    )
                    entropy.randbits.side_effect = (secrets.randbits(63), 3)
                thread = await start_match(
                    harness, key, creator=harness.alice, bots=bots
                )
            row = await _wait_live(harness, thread.id)
        except Exception as exc:  # noqa: BLE001
            problems.append(f"{key} did not start: {type(exc).__name__}: {exc}")
            if occupancy(harness, harness.alice.id) is not None:
                try:
                    await _end_lobby(harness.alice)
                except Exception:  # noqa: BLE001
                    pass
            continue
        match_id = int(row["id"])
        code = str(row["code"])
        board = harness.discord.get_message(int(row["board_message_id"]))
        if board is None or (not text(board).strip() and not board.get("attachments")):
            problems.append(f"{key} live board is empty")
        if board is not None:
            for issue in _limit_issues(board):
                problems.append(f"{key} board {issue}")
            for message in harness.thread_messages(thread.id):
                for issue in _limit_issues(message):
                    problems.append(f"{key} thread {issue}")
        live_replay = await harness.alice.slash(
            "strife", subcommand="replay", match=code, channel=harness.games_channel_id
        )
        if not harness.shows(live_replay.text(), "common.replay_still_live"):
            problems.append(
                f"{key} live replay was not refused: {live_replay.text()[:240]}"
            )
        reply = await forfeit(harness.alice, thread.id)
        try:
            finished = await harness.wait_status(
                match_id, "completed", "abandoned", timeout=25
            )
        except AssertionError as exc:
            problems.append(
                f"{key} did not finish after forfeit ({reply[:160]!r}): {exc}"
            )
            harness.discord.user_delete_channel(thread.id)
            await harness.settle()
            continue
        results = await harness.player_results(match_id)
        if results.get(harness.alice.id) != "loss":
            problems.append(
                f"{key} forfeiter result {results} status {finished['status']}"
            )
        stats = await harness.db.fetchrow(
            "SELECT wins, losses, draws, played FROM user_game_stats "
            "WHERE user_id = $1 AND game_key = $2",
            harness.alice.id,
            key,
        )
        if stats is None or int(stats["played"]) != 1 or int(stats["losses"]) != 1:
            problems.append(f"{key} stats {None if stats is None else dict(stats)}")
        bot_stats = await harness.db.fetch(
            "SELECT user_id FROM user_game_stats WHERE game_key = $1 AND user_id <> $2",
            key,
            harness.alice.id,
        )
        if bot_stats:
            problems.append(
                f"{key} wrote stats for other users {[row['user_id'] for row in bot_stats]}"
            )
        profile = await harness.alice.slash("strife", subcommand="profile", game=key)
        if harness.shows(profile.text(), "common.error") or not profile.text().strip():
            problems.append(f"{key} profile: {profile.text()[:240]}")
        replay = await harness.alice.slash(
            "strife", subcommand="replay", match=code, channel=harness.games_channel_id
        )
        if harness.shows(replay.text(), "common.match_not_found") or harness.shows(
            replay.text(), "common.error"
        ):
            problems.append(f"{key} finished replay: {replay.text()[:240]}")
        if occupancy(harness, harness.alice.id) is not None:
            problems.append(f"{key} alice still seated after forfeit")
            harness.discord.user_delete_channel(thread.id)
            await harness.settle()
    assert not problems, "\n".join(problems)


async def test_one_session_thread_delete_rematch_and_afk(harness: BotHarness) -> None:
    problems: list[str] = []
    await create_lobby(harness, harness.alice, "tictactoe")
    second = await harness.alice.slash("play", game="chess")
    if not harness.shows(second.text(), "errors.already_in_session"):
        problems.append(f"second /play while hosting: {second.text()[:240]}")
    bob_lobby = await create_lobby(harness, harness.bob, "connect_four")
    if occupancy(harness, harness.bob.id) is None:
        problems.append("bob could not host a lobby while alice was hosting")
    joined = await harness.alice.click(bob_lobby, source="join")
    if not harness.shows(joined.text(), "errors.already_in_session"):
        problems.append(f"join while hosting: {joined.text()[:240]}")
    if shows_user(refresh_message(harness, bob_lobby), harness.alice):
        problems.append("alice was seated in a second lobby")
    await harness.alice.slash("strife", subcommand="lobby leave")
    if occupancy(harness, harness.alice.id) is not None:
        problems.append("leaving the lobby did not release alice")
    else:
        await harness.alice.click(refresh_message(harness, bob_lobby), source="join")
        if not shows_user(refresh_message(harness, bob_lobby), harness.alice):
            problems.append("alice could not join after leaving her own lobby")
    await _end_lobby(harness.bob)
    await _end_lobby(harness.alice)

    thread = await start_match(
        harness, "tictactoe", creator=harness.carol, joiners=[harness.dave]
    )
    await _wait_live(harness, thread.id)
    harness.discord.user_delete_channel(thread.id)
    await harness.settle()
    row = await harness.match_row(thread_id=thread.id)
    if row is not None and row["status"] == "live":
        problems.append("deleting the game thread left the match live")
    if (
        occupancy(harness, harness.carol.id) is not None
        or occupancy(harness, harness.dave.id) is not None
    ):
        problems.append("deleting the game thread left a player seated")

    if (
        occupancy(harness, harness.alice.id) is None
        and occupancy(harness, harness.bob.id) is None
    ):
        thread = await start_match(
            harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
        )
        await _wait_live(harness, thread.id)
        before = {
            int(message["id"])
            for message in harness.discord.messages_in(harness.games_channel_id)
        }
        await forfeit(harness.alice, thread.id)
        await harness.wait_status(
            int((await harness.match_row(thread_id=thread.id))["id"]),
            "completed",
            "abandoned",
        )
        try:
            vote = find_live_rematch(harness)
        except AssertionError as exc:
            problems.append(str(exc))
            vote = None
        if vote is not None:
            first = await harness.alice.click(vote, source="vote")
            second = await harness.bob.click(
                refresh_message(harness, vote), source="vote"
            )
            await harness.settle()
            vote_text = f"{first.text()[:180]} | {second.text()[:180]}"

            def _new_lobbies() -> list[dict[str, Any]]:
                found = []
                for message in harness.discord.messages_in(harness.games_channel_id):
                    if int(message["id"]) in before:
                        continue
                    sources = {button.source for button in buttons(message)}
                    if sources & {"join", "ready", "leave"}:
                        found.append(message)
                return found

            try:
                await harness.wait_for(
                    lambda: len(_new_lobbies()) >= 1,
                    timeout=10,
                    message=f"no rematch lobby after votes: {vote_text}",
                )
            except AssertionError as exc:
                problems.append(str(exc))
            lobbies = _new_lobbies()
            if len(lobbies) != 1:
                problems.append(f"rematch created {len(lobbies)} lobbies ({vote_text})")
            elif "First Move: Host" not in text(lobbies[0]):
                problems.append(
                    f"rematch did not keep first move: {text(lobbies[0])[-300:]}"
                )
            await _end_lobby(harness.alice)
            await _end_lobby(harness.bob)

    if (
        occupancy(harness, harness.eve.id) is None
        and occupancy(harness, harness.owner.id) is None
    ):
        thread = await start_match(
            harness, "tictactoe", creator=harness.eve, joiners=[harness.owner]
        )
        await _wait_live(harness, thread.id)

        async def _afk_done() -> bool:
            current = await harness.match_row(thread_id=thread.id)
            return bool(
                current
                and current["status"] != "live"
                and occupancy(harness, harness.eve.id) is None
                and occupancy(harness, harness.owner.id) is None
            )

        try:
            await harness.wait_for(
                _afk_done,
                timeout=45,
                message="AFK tic-tac-toe did not finish and release both players",
            )
        except AssertionError as exc:
            problems.append(str(exc))
    assert not problems, "\n".join(problems)
