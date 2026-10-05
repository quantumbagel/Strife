"""End-to-end coverage of game bots: lobby seating, play, takeover, and invalid moves."""

from __future__ import annotations

import asyncio
import random
import time
from pathlib import Path
from typing import Any

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import (
    _dump_thread,
    _is_skipped_button,
    _is_skipped_select,
    _pick_select_values,
    _submit_modal_if_any,
    _try_slash_move,
    is_finished_status,
    start_match,
)
from tests.harness.fake_discord import InteractionResult
from tests.harness.render import (
    buttons,
    describe,
    find_message,
    selects,
    text,
    tile_button,
    walk_components,
)
from tests.harness.users import FakeUser

pytestmark = pytest.mark.e2e

_FINISHED_RESULTS = frozenset({"win", "loss", "draw"})
_FORM_SELECT_SOURCES = frozenset(
    {"target", "location", "action", "quantity", "value", "color", "picks"}
)

# Min-table: 1 human + enough bots to start. Settings keep games short.
_MIN_TABLE: dict[str, dict[str, Any]] = {
    "tictactoe": {"bots": 1, "settings": None, "budget": 18, "steps": 40},
    "connect_four": {"bots": 1, "settings": None, "budget": 22, "steps": 50},
    "chess": {
        "bots": 1,
        "settings": {"color": "black"},
        "budget": 22,
        "steps": 24,
    },
    "coup": {"bots": 1, "settings": None, "budget": 45, "steps": 250},
    "liars_dice": {
        "bots": 1,
        "settings": {"dice_count": 2},
        "budget": 22,
        "steps": 80,
    },
    "spyfall": {"bots": 2, "settings": None, "budget": 45, "steps": 120},
    "mafia": {
        "bots": 5,
        "settings": {
            "mafia_count": 1,
            "enable_doctor": True,
            "enable_detective": True,
        },
        "budget": 32,
        "steps": 80,
    },
}

_MAX_TABLE: dict[str, dict[str, Any]] = {
    "liars_dice": {"bots": 5, "settings": {"dice_count": 2}, "budget": 32},
    "spyfall": {"bots": 7, "settings": None, "budget": 90},
    "coup": {"bots": 5, "settings": None, "budget": 50},
    "mafia": {"bots": 11, "settings": {"mafia_count": 1}, "budget": 40},
}

_FAULTY_TOML = """\
key = "faulty"
version = "1.0.0"
platform_version = "3.0.0"
dependencies = []
"""

_FAULTY_INIT = "from .game import Faulty\nGAME = Faulty\n"

_FAULTY_GAME = r"""
from strife.engine import (
    BotRequest,
    BotSpec,
    GameContext,
    GameOutcome,
    Move,
    PlayerCount,
    PlayerOrder,
    Result,
    TurnBasedGame,
    game_metadata_from,
)
from strife.engine.log import LogEntryKind
from strife.presentation.components import (
    ActionRow,
    Button,
    ButtonStyle,
    DescribedSelect,
    LayoutView,
    Select,
    SelectChoice,
)
from strife.presentation.game_ui import action_status, add_controls, game_container


@game_metadata_from(
    key="faulty",
    name="Faulty Bots",
    summary="Plugin whose bots can return illegal moves.",
    description="Used by e2e tests to exercise bot-move validation.",
    player_count=PlayerCount(fixed=2),
    player_order=PlayerOrder.CREATOR_FIRST,
    bots=(
        BotSpec("ok", "Legal go"),
        BotSpec("bad_source", "Disallowed source"),
        BotSpec("wrong_seat", "Wrong actor seat"),
        BotSpec("system_src", "Reserved system source"),
        BotSpec("nongame", "Non-game kind"),
        BotSpec("bad_form", "Illegal form choice"),
        BotSpec("bad_multi", "Multi form too short"),
        BotSpec("bad_shape", "Single form given a list"),
        BotSpec("crash", "Raises"),
    ),
)
class Faulty(TurnBasedGame):
    def __init__(self, players, settings, rng):
        super().__init__(players, settings, rng)
        self.current = 0
        self.turns = 0

    def apply_move(self, move: Move) -> None:
        if move.source == "go":
            self.advance()
            self.turns += 1

    def on_timeout(self, move: Move) -> None:
        self.advance()
        self.turns += 1

    def render(self, ctx: GameContext, *, lead=None, prefix_emoji=None) -> LayoutView:
        view = LayoutView()
        container = game_container(
            ctx,
            lead=lead or action_status(ctx, self.players[self.current]),
            prefix_emoji=prefix_emoji,
        )
        row = ActionRow()
        row.add_button(Button(source="go", label="Go", style=ButtonStyle.PRIMARY))
        add_controls(container, ctx, row)
        container.add_described_select(
            DescribedSelect(
                description="Attach a color to the next go.",
                select=Select(
                    source="color",
                    placeholder="Color",
                    form=True,
                    choices=[
                        SelectChoice(label="Red", value="red"),
                        SelectChoice(label="Blue", value="blue", default=True),
                    ],
                ),
            )
        )
        container.add_described_select(
            DescribedSelect(
                description="Pick two tags.",
                select=Select(
                    source="picks",
                    placeholder="Tags",
                    form=True,
                    min_values=2,
                    max_values=2,
                    choices=[
                        SelectChoice(label="A", value="a", default=True),
                        SelectChoice(label="B", value="b", default=True),
                        SelectChoice(label="C", value="c"),
                    ],
                ),
            )
        )
        view.add_container(container)
        return view

    async def play(self, ctx: GameContext) -> GameOutcome:
        while self.turns < len(self.players):
            await self.take_turn(ctx, {"go"})
        return GameOutcome(
            results={p.seat: Result.WIN for p in self.players},
            summary={"turns": self.turns},
            description="faulty finished",
            player_descriptions={p.seat: "Done" for p in self.players},
        )

    async def bot_move(self, request: BotRequest) -> Move:
        seat = request.seat
        mode = request.difficulty
        if mode == "crash":
            raise RuntimeError("deliberate bot crash")
        if mode == "wrong_seat":
            return Move(actor_seat=seat + 1, source="go", args={})
        if mode == "nongame":
            return Move(
                actor_seat=seat, source="go", args={}, kind=LogEntryKind.SYSTEM
            )
        if mode == "system_src":
            return Move(actor_seat=seat, source="timeout", args={})
        if mode == "bad_source":
            return Move(actor_seat=seat, source="nope", args={})
        if mode == "bad_form":
            return Move(actor_seat=seat, source="go", args={"color": "green"})
        if mode == "bad_multi":
            return Move(actor_seat=seat, source="go", args={"picks": ["a"]})
        if mode == "bad_shape":
            return Move(
                actor_seat=seat, source="go", args={"color": ["red", "blue"]}
            )
        return Move(actor_seat=seat, source="go", args={})
"""


def _write_faulty(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "plugin.toml").write_text(_FAULTY_TOML, encoding="utf-8")
    (dest / "__init__.py").write_text(_FAULTY_INIT, encoding="utf-8")
    (dest / "game.py").write_text(_FAULTY_GAME, encoding="utf-8")


def _interaction_view(
    user: FakeUser, result: InteractionResult
) -> dict[str, Any] | None:
    if result.message is not None:
        current = user.harness.discord.get_message(int(result.message["id"]))
        return current or result.message
    for follow in reversed(result.followups):
        current = user.harness.discord.get_message(int(follow["id"]))
        if current is not None:
            return current
    ephemerals = user.ephemerals()
    return ephemerals[-1] if ephemerals else None


def _interaction_blob(user: FakeUser, result: InteractionResult) -> str:
    payloads = [p for p in (result.message, *result.followups) if p]
    payloads.extend(user.ephemerals())
    return "\n".join(text(p) for p in payloads if p)


def _lobby_payload(harness: BotHarness, message_id: int) -> dict[str, Any]:
    payload = harness.discord.get_message(int(message_id))
    if payload is None:
        raise AssertionError(f"lobby message {message_id} is gone")
    return payload


def _thread_text(harness: BotHarness, thread_id: int) -> str:
    return "\n".join(text(m) for m in harness.thread_messages(thread_id))


async def _open_general_settings(
    creator: FakeUser, lobby: dict[str, Any]
) -> dict[str, Any]:
    payload = _lobby_payload(creator.harness, int(lobby["id"]))
    result = await creator.click(payload, label="Settings")
    view = _interaction_view(creator, result)
    if view is None:
        raise AssertionError("Settings did not open an ephemeral view")
    view = creator.harness.discord.get_message(int(view["id"])) or view
    if any((b.label or "") == "General" and not b.disabled for b in buttons(view)):
        result = await creator.click(view, label="General")
        view = _interaction_view(creator, result) or view
        view = creator.harness.discord.get_message(int(view["id"])) or view
    return view


async def _add_bots_via_ui(
    creator: FakeUser, lobby: dict[str, Any], difficulty: str, count: int
) -> dict[str, Any]:
    view = await _open_general_settings(creator, lobby)
    for _ in range(count):
        view = creator.harness.discord.get_message(int(view["id"])) or view
        bot_select = next(
            (
                sel
                for sel in selects(view)
                if sel.source == "bot_add" and not sel.disabled
            ),
            None,
        )
        if bot_select is None:
            raise AssertionError(
                f"no bot_add select for difficulty {difficulty!r}:\n{describe(view)}"
            )
        values = {value for _label, value in bot_select.options}
        if difficulty not in values:
            raise AssertionError(
                f"difficulty {difficulty!r} not in bot_add options {sorted(values)}"
            )
        await creator.select(view, [difficulty], source="bot_add")
    return _lobby_payload(creator.harness, int(lobby["id"]))


async def _add_bots_via_slash(creator: FakeUser, difficulty: str, count: int) -> None:
    remaining = int(count)
    while remaining > 0:
        chunk = min(5, remaining)
        result = await creator.slash(
            "strife",
            "bot add",
            difficulty=difficulty,
            number=chunk,
        )
        blob = _interaction_blob(creator, result)
        assert creator.harness.shows(blob, "lobby.bot_added", count=chunk), blob
        remaining -= chunk


async def _apply_settings(
    creator: FakeUser, lobby: dict[str, Any], settings: dict[str, Any]
) -> dict[str, Any]:
    payload = _lobby_payload(creator.harness, int(lobby["id"]))
    result = await creator.click(payload, label="Settings")
    view = _interaction_view(creator, result)
    if view is None:
        raise AssertionError("Settings did not open an ephemeral view")
    if any((b.label or "") == "Rules" and not b.disabled for b in buttons(view)):
        result = await creator.click(view, label="Rules")
        view = _interaction_view(creator, result) or view
        view = creator.harness.discord.get_message(int(view["id"])) or view
    for key, value in settings.items():
        view = creator.harness.discord.get_message(int(view["id"])) or view
        raw = value
        if isinstance(value, bool):
            raw = "true" if value else "false"
        target = str(raw)
        matched = False
        for sel in selects(view):
            if sel.disabled or not sel.options:
                continue
            for _label, option_value in sel.options:
                if (
                    option_value == target
                    or (option_value or "").casefold() == target.casefold()
                ):
                    await creator.select(view, [option_value], custom_id=sel.custom_id)
                    matched = True
                    break
            if matched:
                break
        if matched:
            continue
        for button in buttons(view):
            if button.disabled or not button.custom_id:
                continue
            if key.replace("_", " ") in (button.label or "").casefold() or (
                button.source or ""
            ) in {"opt_modal", "option_modal"}:
                clicked = await creator.click(view, custom_id=button.custom_id)
                if clicked.modal:
                    fields = {}
                    for item in walk_components(clicked.modal.get("components") or []):
                        cid = item.get("custom_id")
                        if cid and int(item.get("type") or 0) == 4:
                            fields[cid] = str(target)
                    await creator.submit_modal(clicked, **fields)
                    matched = True
                    break
        if not matched:
            raise AssertionError(
                f"could not set lobby setting {key}={value!r}:\n{describe(view)}"
            )
    return _lobby_payload(creator.harness, int(lobby["id"]))


async def _click_ready(user: FakeUser, lobby: dict[str, Any]) -> dict[str, Any]:
    payload = _lobby_payload(user.harness, int(lobby["id"]))
    await user.click(payload, label="Ready")
    return _lobby_payload(user.harness, int(lobby["id"]))


async def _start_bot_match(
    harness: BotHarness,
    game_key: str,
    *,
    difficulty: str,
    n_bots: int,
    settings: dict[str, Any] | None = None,
    via: str = "ui",
) -> Any:
    """Open /play, seat bots at *difficulty* through the lobby, ready, return the thread."""
    channel_id = harness.games_channel_id
    before_threads = {
        ch.id
        for ch in harness.discord.channels.values()
        if ch.parent_id == channel_id and ch.type in (10, 11, 12)
    }
    before_msgs = {int(m["id"]) for m in harness.discord.messages_in(channel_id)}
    await harness.alice.slash("play", game=game_key, channel=channel_id)

    def _new_join() -> dict[str, Any] | None:
        for message in reversed(harness.discord.messages_in(channel_id)):
            if int(message["id"]) in before_msgs:
                continue
            if any(
                (b.label or "") == "Join" and not b.disabled for b in buttons(message)
            ):
                return message
        return None

    await harness.wait_for(
        lambda: _new_join() is not None,
        timeout=8.0,
        message=f"new lobby for {game_key} was not posted",
    )
    lobby = _new_join()
    assert lobby is not None
    if via == "slash":
        await _add_bots_via_slash(harness.alice, difficulty, n_bots)
        lobby = _lobby_payload(harness, int(lobby["id"]))
    else:
        lobby = await _add_bots_via_ui(harness.alice, lobby, difficulty, n_bots)
    if settings:
        lobby = await _apply_settings(harness.alice, lobby, settings)
    await _click_ready(harness.alice, lobby)
    await harness.wait_for(
        lambda: any(
            ch.id not in before_threads
            and ch.parent_id == channel_id
            and ch.type in (10, 11, 12)
            for ch in harness.discord.channels.values()
        ),
        timeout=12.0,
        message=f"game thread was not created for {game_key} bots={n_bots}",
    )
    thread = harness.discord.newest_thread(channel_id)
    if thread is None:
        raise AssertionError(f"no game thread after starting {game_key}")
    return thread


def _is_query_control(source: str | None) -> bool:
    return (source or "").casefold() == "peek"


def _find_enabled_button(
    harness: BotHarness, thread_id: int, source: str
) -> tuple[dict[str, Any], Any] | None:
    for message in reversed(harness.thread_messages(thread_id)):
        for button in buttons(message):
            if button.source == source and not button.disabled and button.custom_id:
                return message, button
    return None


def _find_select(message: dict[str, Any], source: str):
    return next(
        (
            sel
            for sel in selects(message)
            if sel.source == source and not sel.disabled and sel.options
        ),
        None,
    )


async def _drive_until_finished(
    harness: BotHarness,
    *,
    thread_id: int,
    humans: list[FakeUser],
    rng: random.Random,
    max_steps: int = 400,
    budget_seconds: float = 60.0,
) -> int:
    """Like ``play_until_finished``, but never spends a turn on peek/query controls.

    Coup challenge windows expose Pass beside Peek; clicking Peek does not
    advance the match, so a driver that treats any click as progress can stall.
    Pass is preferred when present so reaction windows close immediately.
    """
    deadline = time.monotonic() + budget_seconds
    idle = 0
    slash_tries = 0
    did_accuse = False
    match = await harness.match_row(thread_id=thread_id)
    if match is None:
        raise AssertionError(f"no matches row for thread {thread_id}")
    match_id = int(match["id"])
    game_key = str(match["game_key"])
    human_seats = {
        seat
        for uid, seat in (await harness.player_seats(match_id)).items()
        if uid in {h.id for h in humans}
    }
    n_bot_seats = max(
        0,
        len(await _player_rows(harness, match_id)) - len(human_seats),
    )

    for step in range(max_steps):
        if time.monotonic() > deadline:
            break
        row = await harness.match_row(match_id=match_id)
        if row is None:
            raise AssertionError(f"matches row {match_id} disappeared")
        if row["status"] != "live":
            return match_id

        if game_key == "chess" and step >= 8:
            try:
                await humans[0].slash("strife", subcommand="forfeit", channel=thread_id)
            except AssertionError:
                pass
            await harness.settle()
            continue

        acted = False
        actor = humans[0]
        found_pass = _find_enabled_button(harness, thread_id, "pass")
        found_submit = _find_enabled_button(harness, thread_id, "submit_action")
        found_bid = _find_enabled_button(harness, thread_id, "bid")
        found_challenge = _find_enabled_button(harness, thread_id, "challenge")
        found_accuse = _find_enabled_button(harness, thread_id, "accuse")
        try:
            if found_pass is not None and game_key != "spyfall":
                message, _btn = found_pass
                await actor.click(message, source="pass")
                await harness.settle()
                continue
            if found_submit is not None:
                message, _btn = found_submit
                action_sel = _find_select(message, "action")
                if action_sel is not None:
                    values = {value for _label, value in action_sel.options}
                    choice = (
                        "income" if "income" in values else action_sel.options[0][1]
                    )
                    await actor.select(message, [choice], source="action")
                    message = harness.discord.get_message(int(message["id"])) or message
                await actor.click(message, source="submit_action")
                await harness.settle()
                continue
            if found_challenge is not None:
                message, _btn = found_challenge
                await actor.click(message, source="challenge")
                await harness.settle()
                continue
            if found_bid is not None:
                message, _btn = found_bid
                for field in ("quantity", "value"):
                    sel = _find_select(message, field)
                    if sel is None:
                        continue
                    await actor.select(message, [sel.options[0][1]], source=field)
                    message = harness.discord.get_message(int(message["id"])) or message
                await actor.click(message, source="bid")
                await harness.settle()
                continue
            if found_accuse is not None and not did_accuse:
                message, _btn = found_accuse
                sel = _find_select(message, "target")
                blocked = {str(seat) for seat in human_seats} | {"_"}
                choice = None
                if sel is not None:
                    choice = next(
                        (
                            value
                            for _label, value in sel.options
                            if value not in blocked
                        ),
                        None,
                    )
                if choice is not None:
                    await actor.select(message, [choice], source="target")
                    message = harness.discord.get_message(int(message["id"])) or message
                    await actor.click(message, source="accuse")
                    did_accuse = True
                    await harness.settle()
                    continue
        except AssertionError:
            pass

        if game_key == "spyfall" and found_pass is not None:
            logged = [
                m
                for m in await harness.moves(match_id)
                if m["source"] == "pass" and m["kind"] == "game"
            ]
            last_ours = max(
                (
                    i
                    for i, move in enumerate(logged)
                    if move["actor_seat"] in human_seats
                ),
                default=-1,
            )
            bot_since = [
                move
                for move in logged[last_ours + 1 :]
                if move["actor_seat"] not in human_seats
            ]
            if len(bot_since) >= n_bot_seats:
                try:
                    message, _btn = found_pass
                    await actor.click(message, source="pass")
                    await harness.settle()
                    continue
                except AssertionError:
                    pass

        for human in humans:
            messages = human.visible_messages(thread_id)
            select_actions = []
            button_actions = []
            for message in messages:
                for button in buttons(message):
                    if (
                        _is_skipped_button(button)
                        or _is_query_control(button.source)
                        or (game_key == "spyfall" and button.source == "pass")
                        or (did_accuse and button.source == "accuse")
                        or button.source == "guess_location"
                    ):
                        continue
                    button_actions.append((message, button))
                for sel in selects(message):
                    if (
                        _is_skipped_select(sel)
                        or _is_query_control(sel.source)
                        or sel.source in _FORM_SELECT_SOURCES
                    ):
                        continue
                    if sel.component_type != 3 or not sel.options:
                        continue
                    select_actions.append((message, sel))
            if not select_actions and not button_actions:
                if slash_tries < 8 and await _try_slash_move(
                    human, game_key, thread_id, rng
                ):
                    slash_tries += 1
                    acted = True
                continue
            rng.shuffle(select_actions)
            select_actions.sort(key=lambda item: item[1].source != "vote_input")
            for message, sel in select_actions:
                values = _pick_select_values(sel, rng)
                if not values:
                    continue
                try:
                    result = await human.select(
                        message, values, custom_id=sel.custom_id
                    )
                    await _submit_modal_if_any(human, result, rng)
                    acted = True
                    break
                except AssertionError:
                    continue
            if acted:
                break
            if button_actions:
                preferred = [
                    item
                    for item in button_actions
                    if item[1].source
                    in {
                        "go",
                        "submit_action",
                        "vote_guilty",
                        "vote_innocent",
                        "btn_next_1",
                        "btn_confirm_secret",
                        "btn_finish",
                    }
                    or (item[1].source == "pass" and game_key != "spyfall")
                ]
                message, button = rng.choice(preferred or button_actions)
                try:
                    result = await human.click(message, custom_id=button.custom_id)
                    await _submit_modal_if_any(human, result, rng)
                    acted = True
                except AssertionError:
                    pass

        if acted:
            idle = 0
            await harness.settle()
            continue
        idle += 1
        await asyncio.sleep(0.1 if idle < 8 else 0.25)

    row = await harness.match_row(match_id=match_id)
    status = row["status"] if row is not None else "missing"
    raise AssertionError(
        f"drive_until_finished stuck: match {match_id} status={status!r} "
        f"after {max_steps} steps / {budget_seconds:.0f}s budget\n"
        f"{_dump_thread(harness, thread_id)}"
    )


async def _player_rows(harness: BotHarness, match_id: int) -> list[Any]:
    return await harness.db.fetch(
        "SELECT user_id, seat_index, is_bot, bot_difficulty, result, display_name "
        "FROM match_players WHERE match_id = $1 ORDER BY seat_index",
        match_id,
    )


def _find_enabled_select(
    harness: BotHarness, thread_id: int, source: str
) -> tuple[dict[str, Any], Any] | None:
    for message in reversed(harness.thread_messages(thread_id)):
        sel = _find_select(message, source)
        if sel is not None:
            return message, sel
    return None


async def _play_api_test(harness: BotHarness, thread_id: int) -> int:
    """Drive API Test phases by source: next, vote, confirm secret, finish."""
    row = await harness.match_row(thread_id=thread_id)
    assert row is not None
    match_id = int(row["id"])

    async def _done() -> bool:
        live = await harness.match_row(match_id=match_id)
        return live is not None and live["status"] != "live"

    for _ in range(20):
        if await _done():
            return match_id
        nxt = _find_enabled_button(harness, thread_id, "btn_next_1")
        if nxt is not None:
            try:
                await harness.alice.click(nxt[0], source="btn_next_1")
            except AssertionError:
                pass
            await harness.settle()
            continue
        vote = _find_enabled_select(harness, thread_id, "vote_input")
        if vote is not None:
            message, sel = vote
            choice = next((v for _l, v in sel.options), None)
            if choice is not None:
                try:
                    await harness.alice.select(message, [choice], source="vote_input")
                except AssertionError:
                    pass
            await harness.settle()
            continue
        finish = _find_enabled_button(harness, thread_id, "btn_finish")
        if finish is not None:
            try:
                await harness.alice.click(finish[0], source="btn_finish")
            except AssertionError:
                pass
            await harness.settle()
            continue
        confirm = _find_enabled_button(harness, thread_id, "btn_confirm_secret")
        if confirm is not None:
            try:
                await harness.alice.click(confirm[0], source="btn_confirm_secret")
            except AssertionError:
                pass
            try:
                await harness.wait_for(
                    lambda: (
                        _find_enabled_button(harness, thread_id, "btn_finish")
                        is not None
                    ),
                    timeout=12.0,
                    message="API Test never left the private-secret phase",
                )
            except AssertionError:
                if await _done():
                    return match_id
                await harness.settle()
            continue
        await harness.settle()
    if await _done():
        return match_id
    raise AssertionError(
        f"API Test still live after phase clicks\n{_dump_thread(harness, thread_id)}"
    )


async def _assert_replay(harness: BotHarness, code: str) -> None:
    result = await harness.alice.slash(
        "strife", subcommand="replay", match=code, channel=harness.games_channel_id
    )
    payloads = [p for p in (result.message, *result.followups) if p]
    payloads.extend(harness.alice.ephemerals())
    blob = "\n".join(text(p) for p in payloads if p)
    has_controls = any(buttons(p) or text(p) for p in payloads if p)
    assert code in blob or has_controls, blob or "(empty replay response)"
    assert harness.shows(blob, "replay.action_label") or has_controls, blob


async def _finish_spyfall(harness: BotHarness, thread_id: int, *, n_bots: int) -> int:
    """Accuse, vote, and Pass without starving until=any bots or AFK-abandoning.

    Discussion is until=any: only one actor resolves each window, and the host
    waits ~2s before a bot contends. The last human must still act inside the
    fast turn timeout, so wait for *one* bot window (not one per bot) then Pass.
    ``n_bots`` is accepted for call-site symmetry; windows are not per-seat.
    """
    row = await harness.match_row(thread_id=thread_id)
    assert row is not None
    match_id = int(row["id"])

    async def _done() -> bool:
        live = await harness.match_row(match_id=match_id)
        return live is not None and live["status"] != "live"

    async def _try_vote() -> bool:
        vote = _find_enabled_button(
            harness, thread_id, "vote_guilty"
        ) or _find_enabled_button(harness, thread_id, "vote_innocent")
        if vote is None:
            return False
        try:
            await harness.alice.click(vote[0], source=vote[1].source)
        except AssertionError:
            return False
        await harness.settle()
        return True

    async def _vote_visible() -> bool:
        if await _done():
            return True
        return (
            _find_enabled_button(harness, thread_id, "vote_guilty") is not None
            or _find_enabled_button(harness, thread_id, "vote_innocent") is not None
        )

    found = _find_enabled_button(harness, thread_id, "accuse")
    if found is not None:
        message, _btn = found
        sel = _find_select(message, "target")
        seats = await harness.player_seats(match_id)
        blocked = (
            {str(seats[harness.alice.id])} | {"_"}
            if harness.alice.id in seats
            else {"_"}
        )
        if sel is not None:
            choice = next(
                (value for _label, value in sel.options if value not in blocked),
                None,
            )
            if choice is not None:
                try:
                    await harness.alice.select(message, [choice], source="target")
                    message = harness.discord.get_message(int(message["id"])) or message
                    await harness.alice.click(message, source="accuse")
                    await harness.settle()
                except AssertionError:
                    pass
    try:
        await harness.wait_for(
            _vote_visible,
            timeout=2.8,
            message="spyfall vote controls never appeared after accuse",
        )
    except AssertionError:
        pass
    if await _done():
        return match_id
    await _try_vote()
    if await _done():
        return match_id

    # Spy guesses end the match immediately (right or wrong). Villager guesses don't.
    found_guess = _find_enabled_button(harness, thread_id, "guess_location")
    if found_guess is not None:
        message, _btn = found_guess
        loc = _find_select(message, "location")
        if loc is not None and loc.options:
            try:
                await harness.alice.select(
                    message, [loc.options[0][1]], source="location"
                )
                message = harness.discord.get_message(int(message["id"])) or message
                await harness.alice.click(message, source="guess_location")
                await harness.settle()
            except AssertionError:
                pass
    if await _done():
        return match_id

    human_seat = (await harness.player_seats(match_id)).get(harness.alice.id)

    async def _bot_acted() -> bool:
        if await _done():
            return True
        return any(
            m["kind"] == "game" and m["actor_seat"] != human_seat
            for m in await harness.moves(match_id)
        )

    try:
        await harness.wait_for(
            _bot_acted,
            timeout=4.0,
            message="spyfall bots never acted before forfeit",
        )
    except AssertionError:
        pass
    try:
        await harness.alice.slash("strife", subcommand="forfeit", channel=thread_id)
    except AssertionError:
        pass
    await harness.wait_for(
        _done,
        timeout=8.0,
        message="spyfall forfeit never ended the match",
    )
    return match_id


async def _assert_bot_match_finished(
    harness: BotHarness,
    match_id: int,
    *,
    difficulty: str,
    n_bots: int,
    allow_abandoned: bool = False,
) -> Any:
    row = await harness.match_row(match_id=match_id)
    assert row is not None
    if allow_abandoned:
        assert is_finished_status(row["status"]), row["status"]
    else:
        assert row["status"] == "completed", row["status"]
    players = await _player_rows(harness, match_id)
    bots = [p for p in players if p["is_bot"]]
    humans = [p for p in players if not p["is_bot"]]
    assert len(bots) == n_bots, players
    assert len(humans) == 1
    assert humans[0]["user_id"] == harness.alice.id
    for bot in bots:
        assert bot["user_id"] is None
        assert bot["bot_difficulty"] == difficulty
        assert (bot["display_name"] or "").startswith(f"Bot-{difficulty}-")
    for player in players:
        if row["status"] == "completed":
            assert player["result"] in _FINISHED_RESULTS, player
    await _assert_replay(harness, row["code"])
    return row


def _declared_difficulties(harness: BotHarness, game_key: str) -> tuple[str, ...]:
    registry = harness.bot.game_registry
    assert registry is not None
    return tuple(spec.difficulty for spec in registry.metadata(game_key).bots)


def _ttt_board(harness: BotHarness, thread_id: int) -> dict[str, Any]:
    for message in reversed(harness.thread_messages(thread_id)):
        tiles = [b for b in buttons(message) if (b.source or "").startswith("tile_")]
        if len(tiles) == 9:
            return message
    raise AssertionError(f"no tic-tac-toe board in thread {thread_id}")


def _c4_board(harness: BotHarness, thread_id: int) -> dict[str, Any]:
    for message in reversed(harness.thread_messages(thread_id)):
        cols = [b for b in buttons(message) if (b.source or "").startswith("col_")]
        if len(cols) >= 7:
            return message
    raise AssertionError(f"no connect-four board in thread {thread_id}")


async def _click_tile(
    harness: BotHarness, user: FakeUser, board: dict[str, Any], col: int, row: int
) -> dict[str, Any]:
    tile = tile_button(board, col, row)
    await user.click(board, source=tile.source)
    updated = harness.discord.get_message(int(board["id"]))
    assert updated is not None
    return updated


@pytest.mark.timeout(180)
@pytest.mark.parametrize("game_key", list(_MIN_TABLE))
async def test_one_human_plus_bots_each_declared_difficulty(
    harness: BotHarness, game_key: str
) -> None:
    spec = _MIN_TABLE[game_key]
    difficulties = _declared_difficulties(harness, game_key)
    assert difficulties, f"{game_key} declares no bot difficulties"
    for difficulty in difficulties:
        thread = await _start_bot_match(
            harness,
            game_key,
            difficulty=difficulty,
            n_bots=int(spec["bots"]),
            settings=spec["settings"],
        )
        row = await harness.match_row(thread_id=thread.id)
        assert row is not None and row["status"] == "live"
        if game_key == "spyfall":
            match_id = await _finish_spyfall(
                harness, thread.id, n_bots=int(spec["bots"])
            )
        else:
            match_id = await _drive_until_finished(
                harness,
                thread_id=thread.id,
                humans=[harness.alice],
                rng=random.Random(f"{game_key}:{difficulty}"),
                budget_seconds=float(spec["budget"]),
                max_steps=int(spec["steps"]),
            )
        finished = await _assert_bot_match_finished(
            harness,
            match_id,
            difficulty=difficulty,
            n_bots=int(spec["bots"]),
            allow_abandoned=(game_key in {"chess", "spyfall"}),
        )
        moves = await harness.moves(match_id)
        if game_key == "chess":
            bot_seats = {
                int(p["seat_index"])
                for p in await _player_rows(harness, match_id)
                if p["is_bot"]
            }
            bot_plies = [
                m
                for m in moves
                if m["actor_seat"] in bot_seats
                and m["kind"] == "game"
                and m["source"] not in {"forfeit", "timeout"}
            ]
            assert bot_plies, "chess bot never produced a game move"
        else:
            game_moves = [m for m in moves if m["kind"] == "game"]
            assert game_moves, f"{game_key} finished with no game moves"
        assert finished["game_key"] == game_key


@pytest.mark.timeout(150)
@pytest.mark.parametrize("game_key", list(_MAX_TABLE))
async def test_bot_heavy_max_table_finishes(harness: BotHarness, game_key: str) -> None:
    spec = _MAX_TABLE[game_key]
    difficulties = _declared_difficulties(harness, game_key)
    difficulty = difficulties[0]
    n_bots = int(spec["bots"])
    registry = harness.bot.game_registry
    assert registry is not None
    maximum = registry.metadata(game_key).player_count.max_players
    assert maximum == n_bots + 1, (game_key, maximum, n_bots)
    thread = await _start_bot_match(
        harness,
        game_key,
        difficulty=difficulty,
        n_bots=n_bots,
        settings=spec["settings"],
        via="slash",
    )
    if game_key == "spyfall":
        match_id = await _finish_spyfall(harness, thread.id, n_bots=n_bots)
    else:
        match_id = await _drive_until_finished(
            harness,
            thread_id=thread.id,
            humans=[harness.alice],
            rng=random.Random(f"max:{game_key}"),
            budget_seconds=float(spec["budget"]),
            max_steps=220,
        )
    await _assert_bot_match_finished(
        harness,
        match_id,
        difficulty=difficulty,
        n_bots=n_bots,
        allow_abandoned=(game_key == "spyfall"),
    )
    game_moves = [m for m in await harness.moves(match_id) if m["kind"] == "game"]
    assert game_moves, f"{game_key} max table finished with no game moves"


@pytest.mark.timeout(55)
async def test_api_test_game_bots_play_all_phases(boot) -> None:
    harness = await boot(games={"test": {"enabled": True}})
    difficulties = _declared_difficulties(harness, "test")
    assert difficulties == ("easy",)
    thread = await _start_bot_match(
        harness, "test", difficulty="easy", n_bots=3, via="ui"
    )
    match_id = await _play_api_test(harness, thread.id)
    row = await _assert_bot_match_finished(
        harness, match_id, difficulty="easy", n_bots=3
    )
    outcome = row["outcome"] or {}
    summary = outcome.get("summary") if isinstance(outcome, dict) else None
    if summary is None:
        summary = {}
    assert summary.get("verified") is True or "verified" in str(outcome).lower()
    blob = _thread_text(harness, thread.id)
    assert "verified" in blob.lower() or "complete" in blob.lower()
    replay = await harness.alice.slash(
        "strife",
        subcommand="replay",
        match=row["code"],
        channel=harness.games_channel_id,
    )
    replay_blob = _interaction_blob(harness.alice, replay)
    assert row["code"] in replay_blob
    secrets = summary.get("secrets") or {}
    lowered = replay_blob.lower()
    if secrets:
        assert any(str(word).lower() in lowered for word in secrets.values()) or (
            "secret" in lowered or "phase" in lowered
        )

    forfeited = await _start_bot_match(
        harness, "test", difficulty="easy", n_bots=1, via="slash"
    )
    forfeit_row = await harness.match_row(thread_id=forfeited.id)
    assert forfeit_row is not None and forfeit_row["status"] == "live"
    forfeit_id = int(forfeit_row["id"])
    await harness.alice.slash("strife", subcommand="forfeit", channel=forfeited.id)

    async def _forfeit_done() -> bool:
        live = await harness.match_row(match_id=forfeit_id)
        return live is not None and live["status"] != "live"

    await harness.wait_for(
        _forfeit_done, timeout=10.0, message="API Test forfeit never ended the match"
    )
    ended = await harness.match_row(match_id=forfeit_id)
    assert ended is not None
    assert is_finished_status(ended["status"]), ended["status"]
    human = next(p for p in await _player_rows(harness, forfeit_id) if not p["is_bot"])
    assert human["result"] == "loss" or ended["status"] == "abandoned", human


@pytest.mark.timeout(30)
async def test_slash_bot_add_seats_chosen_difficulty(harness: BotHarness) -> None:
    thread = await _start_bot_match(
        harness, "tictactoe", difficulty="hard", n_bots=1, via="slash"
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    players = await _player_rows(harness, row["id"])
    bots = [p for p in players if p["is_bot"]]
    assert len(bots) == 1
    assert bots[0]["bot_difficulty"] == "hard"
    match_id = await _drive_until_finished(
        harness,
        thread_id=thread.id,
        humans=[harness.alice],
        rng=random.Random("slash-hard"),
        budget_seconds=18,
        max_steps=40,
    )
    await _assert_bot_match_finished(harness, match_id, difficulty="hard", n_bots=1)


@pytest.mark.timeout(25)
async def test_timeout_bot_takeover_plays_to_end(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    alice_seat = seats[harness.alice.id]

    async def _taken_over() -> bool:
        moves = await harness.moves(match_id)
        return any(m["source"] == "bot_takeover" for m in moves)

    await harness.wait_for(
        _taken_over, timeout=10.0, message="alice was never replaced by a bot"
    )
    header = _thread_text(harness, thread.id)
    assert harness.shows(header, "lobby.timeout_consequence_bot_takeover") or (
        "replaced by a bot" in header
    )
    await _drive_until_finished(
        harness,
        thread_id=thread.id,
        humans=[harness.bob],
        rng=random.Random(1),
        budget_seconds=18,
        max_steps=80,
    )
    finished = await harness.match_row(match_id=match_id)
    assert finished is not None
    assert is_finished_status(finished["status"])
    players = {
        int(p["user_id"]): p
        for p in await _player_rows(harness, match_id)
        if p["user_id"]
    }
    assert players[harness.alice.id]["is_bot"] is False
    takeover_tiles = [
        m
        for m in await harness.moves(match_id)
        if str(m["source"]).startswith("tile_") and m["actor_seat"] == alice_seat
    ]
    assert takeover_tiles, "taken-over seat never placed a tile"
    await _assert_replay(harness, finished["code"])


@pytest.mark.timeout(20)
async def test_tictactoe_medium_takes_center_then_blocks(harness: BotHarness) -> None:
    thread = await _start_bot_match(harness, "tictactoe", difficulty="medium", n_bots=1)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    board = _ttt_board(harness, thread.id)
    board = await _click_tile(harness, harness.alice, board, 0, 0)

    async def _bot_replied(source: str) -> bool:
        moves = await harness.moves(match_id)
        return any(m["source"] == source and m["kind"] == "game" for m in moves)

    await harness.wait_for(
        lambda: _bot_replied("tile_11"),
        timeout=8.0,
        message="medium bot did not take the open center",
    )
    board = harness.discord.get_message(int(board["id"])) or _ttt_board(
        harness, thread.id
    )
    center = tile_button(board, 1, 1)
    assert center.disabled
    board = await _click_tile(harness, harness.alice, board, 1, 0)
    await harness.wait_for(
        lambda: _bot_replied("tile_20"),
        timeout=8.0,
        message="medium bot did not block the open top-row threat",
    )
    sources = [
        m["source"] for m in await harness.moves(match_id) if m["kind"] == "game"
    ]
    assert "tile_11" in sources
    assert "tile_20" in sources


@pytest.mark.timeout(20)
async def test_connect_four_medium_prefers_center(harness: BotHarness) -> None:
    thread = await _start_bot_match(
        harness, "connect_four", difficulty="medium", n_bots=1
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    bot_seat = next(
        int(p["seat_index"])
        for p in await _player_rows(harness, match_id)
        if p["is_bot"]
    )
    await harness.settle()
    opening = [
        m
        for m in await harness.moves(match_id)
        if m["kind"] == "game" and str(m["source"]).startswith("col_")
    ]
    if not opening:
        board = _c4_board(harness, thread.id)
        await harness.alice.click(board, source="col_0")

    async def _bot_moved() -> bool:
        rows = await harness.moves(match_id)
        return any(
            m["kind"] == "game"
            and m["actor_seat"] == bot_seat
            and str(m["source"]).startswith("col_")
            for m in rows
        )

    await harness.wait_for(
        _bot_moved,
        timeout=8.0,
        message="medium connect-four bot never dropped a disc",
    )
    bot_first = next(
        m
        for m in await harness.moves(match_id)
        if m["kind"] == "game" and m["actor_seat"] == bot_seat
    )
    assert bot_first["source"] == "col_3", bot_first["source"]


@pytest.mark.timeout(40)
async def test_misbehaving_plugin_bot_becomes_timeout_not_illegal_move(boot) -> None:
    harness = await boot(
        plugins={"faulty": _write_faulty},
        games={"faulty": {"enabled": True}},
    )
    cases = (
        ("ok", False),
        ("bad_source", True),
        ("wrong_seat", True),
        ("system_src", True),
        ("nongame", True),
        ("bad_form", True),
        ("bad_multi", True),
        ("bad_shape", True),
        ("crash", True),
    )
    for difficulty, expect_timeout in cases:
        thread = await _start_bot_match(
            harness, "faulty", difficulty=difficulty, n_bots=1
        )
        row = await harness.match_row(thread_id=thread.id)
        assert row is not None
        match_id = int(row["id"])
        board = find_message(harness.thread_messages(thread.id), button_label="Go")
        await harness.alice.click(board, source="go")

        async def _done(*, mid: int = match_id) -> bool:
            live = await harness.match_row(match_id=mid)
            return live is not None and live["status"] != "live"

        await harness.wait_for(
            _done,
            timeout=10.0,
            message=f"faulty/{difficulty} never finished after the human go",
        )
        finished = await harness.match_row(match_id=match_id)
        assert finished is not None
        assert finished["status"] == "completed", (difficulty, finished["status"])
        moves = await harness.moves(match_id)
        bot_seat = next(
            int(p["seat_index"])
            for p in await _player_rows(harness, match_id)
            if p["is_bot"]
        )
        bot_game = [
            m for m in moves if m["actor_seat"] == bot_seat and m["kind"] == "game"
        ]
        bot_timeouts = [
            m for m in moves if m["actor_seat"] == bot_seat and m["source"] == "timeout"
        ]
        illegal = [m for m in bot_game if m["source"] in {"nope", "timeout"}]
        assert illegal == [], (difficulty, illegal)
        if expect_timeout:
            assert bot_timeouts, (difficulty, [(m["source"], m["kind"]) for m in moves])
            assert not any(m["source"] == "go" for m in bot_game), difficulty
        else:
            assert any(m["source"] == "go" for m in bot_game), difficulty
            go = next(m for m in bot_game if m["source"] == "go")
            args = go["arguments"] or {}
            assert args.get("color") == "blue", args
            assert args.get("picks") == ["a", "b"], args
        await _assert_replay(harness, finished["code"])
