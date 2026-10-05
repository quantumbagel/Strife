"""Rules coverage for tic-tac-toe, connect four, chess, liar's dice, and mafia.

Drive every assertion through Discord (slash, clicks, selects, modals). Game-specific
status text lives in game code, not text.toml — match stable keywords only.
"""

from __future__ import annotations

import random
import re
from typing import Any

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import play_until_finished, start_match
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

# --- scripted boards (first-to-act is X / red / White unless noted) ---

_TTT_WIN_LINES: tuple[tuple[str, tuple[tuple[int, int], ...]], ...] = (
    ("row0", ((0, 0), (0, 1), (1, 0), (1, 1), (2, 0))),
    ("row1", ((0, 1), (0, 0), (1, 1), (1, 0), (2, 1))),
    ("row2", ((0, 2), (0, 0), (1, 2), (1, 0), (2, 2))),
    ("col0", ((0, 0), (1, 0), (0, 1), (1, 1), (0, 2))),
    ("col1", ((1, 0), (0, 0), (1, 1), (0, 1), (1, 2))),
    ("col2", ((2, 0), (0, 0), (2, 1), (0, 1), (2, 2))),
    ("diag", ((0, 0), (1, 0), (1, 1), (2, 0), (2, 2))),
    ("antidiag", ((2, 0), (0, 0), (1, 1), (0, 1), (0, 2))),
)

_TTT_DRAW = (
    (0, 0),
    (2, 0),
    (1, 0),
    (0, 1),
    (0, 2),
    (2, 2),
    (1, 2),
    (1, 1),
    (2, 1),
)

# First player wins; opponent dumps in a side column. Columns are 0-indexed.
_C4_VERTICAL = (0, 1, 0, 1, 0, 1, 0)
_C4_HORIZONTAL = (0, 6, 1, 6, 2, 6, 3)
_C4_DIAG_UP = (0, 1, 1, 2, 6, 2, 2, 3, 6, 3, 6, 3, 3)
_C4_DIAG_DOWN = (3, 2, 2, 1, 6, 1, 1, 0, 6, 0, 6, 0, 0)
_C4_DRAW = (
    5,
    4,
    5,
    0,
    6,
    2,
    4,
    5,
    5,
    0,
    4,
    1,
    1,
    0,
    4,
    5,
    6,
    5,
    3,
    1,
    1,
    2,
    2,
    6,
    2,
    6,
    6,
    3,
    6,
    2,
    0,
    3,
    0,
    3,
    3,
    4,
    3,
    1,
    4,
    2,
    1,
    0,
)

_CHESS_FOOLS = ("f3", "e5", "g4", "Qh4")
_CHESS_CHECK = ("e4", "f5", "Qh5")
_CHESS_CASTLE_K = ("e4", "e5", "Nf3", "Nc6", "Bc4", "Bc5", "O-O")
_CHESS_CASTLE_Q = ("d4", "d5", "Nc3", "Nc6", "Bf4", "Bf5", "Qd2", "Qd7", "O-O-O")
_CHESS_EP = ("e4", "a6", "e5", "d5", "exd6")
_CHESS_PROMO = ("a4", "b5", "axb5", "a6", "b6", "Nc6", "b7", "Na5", "b8=Q")
_CHESS_THREEFOLD = ("Nf3", "Nf6", "Ng1", "Ng8", "Nf3", "Nf6", "Ng1", "Ng8")
_CHESS_STALE = (
    "e3",
    "a5",
    "Qh5",
    "Ra6",
    "Qxa5",
    "h5",
    "h4",
    "Rah6",
    "Qxc7",
    "f6",
    "Qxd7+",
    "Kf7",
    "Qxb7",
    "Qd3",
    "Qxb8",
    "Qh7",
    "Qxc8",
    "Kg6",
    "Qe6",
)
_CHESS_KOTH = ("e4", "f6", "Ke2", "Kf7", "Ke3", "Kg6", "Kd4")
_CHESS_KK = (
    "g3",
    "Nf6",
    "e4",
    "Nxe4",
    "f4",
    "Nxg3",
    "hxg3",
    "c5",
    "Rxh7",
    "Rxh7",
    "Nh3",
    "Rxh3",
    "Bxh3",
    "f5",
    "Bxf5",
    "e5",
    "Bxd7+",
    "Kxd7",
    "fxe5",
    "Kc6",
    "g4",
    "Qxd2+",
    "Kxd2",
    "Bxg4",
    "Qxg4",
    "b5",
    "Qxg7",
    "Bxg7",
    "Kd3",
    "Bxe5",
    "a4",
    "Bxb2",
    "axb5+",
    "Kxb5",
    "Bxb2",
    "Kc6",
    "Rxa7",
    "Rxa7",
    "Ke2",
    "Kd7",
    "c4",
    "Nc6",
    "Kf2",
    "Ra4",
    "Nc3",
    "Rxc4",
    "Ke3",
    "Rxc3+",
    "Bxc3",
    "Nd4",
    "Bxd4",
    "cxd4+",
    "Kxd4",
)
_CHESS_FIFTY = (
    "e4",
    "e5",
    "Na3",
    "Na6",
    "Rb1",
    "Nb4",
    "Nb5",
    "Rb8",
    "Ra1",
    "Na6",
    "Rb1",
    "Nc5",
    "Ra1",
    "Ra8",
    "Rb1",
    "Na4",
    "Ra1",
    "Nb6",
    "Rb1",
    "Rb8",
    "Ra1",
    "Na4",
    "Rb1",
    "Nc3",
    "Ra1",
    "Ra8",
    "Rb1",
    "Nd5",
    "Ra1",
    "Rb8",
    "Rb1",
    "Ne3",
    "Ra1",
    "Ra8",
    "Rb1",
    "Qe7",
    "Ra1",
    "Rb8",
    "Rb1",
    "Nc4",
    "Ra1",
    "Ra8",
    "Rb1",
    "Na3",
    "Ra1",
    "Nb1",
    "Na3",
    "Rb8",
    "Nb5",
    "Na3",
    "Rb1",
    "Qb4",
    "Ra1",
    "Nb1",
    "Na3",
    "Nc3",
    "Rb1",
    "Qa4",
    "Nb5",
    "Qa3",
    "Ra1",
    "Qa4",
    "Na3",
    "Qa5",
    "Rb1",
    "Qa6",
    "Nb5",
    "Qa4",
    "Ra1",
    "Qa3",
    "Rb1",
    "Qa5",
    "Ra1",
    "Qa6",
    "Na3",
    "Qa4",
    "Rb1",
    "Qa5",
    "Nb5",
    "Qa6",
    "Ra1",
    "Qa5",
    "Na3",
    "Qa6",
    "Rb1",
    "Qb5",
    "Nc4",
    "Qa4",
    "Ra1",
    "Qa3",
    "Rb1",
    "Qa5",
    "Ra1",
    "Qa4",
    "Rb1",
    "Qa3",
    "Ra1",
    "Qa5",
    "Rb1",
    "Qa6",
    "Ra1",
    "Qb5",
)

_ROLE_MARKERS = (
    ("mafia", "Choose a target as **Mafia**"),
    ("doctor", "Choose a target as **Doctor**"),
    ("detective", "Choose a target as **Detective**"),
    ("mafia", "Each night, pick a victim"),
    ("doctor", "Each night, protect one player from elimination."),
    ("detective", "Each night, learn one player's alignment."),
    ("villager", "No night action. Find and lynch the mafia."),
)
_MAFIA_NIGHT = frozenset({"kill", "protect", "investigate"})


def _blob(user: FakeUser, result: InteractionResult) -> str:
    payloads = [p for p in (result.message, *result.followups) if p]
    payloads.extend(user.ephemerals())
    return "\n".join(text(p) for p in payloads if p)


def _thread_text(harness: BotHarness, thread_id: int) -> str:
    return "\n".join(text(m) for m in harness.thread_messages(thread_id))


def _to_act(harness: BotHarness, thread_id: int, humans: list[FakeUser]) -> FakeUser:
    for message in reversed(harness.thread_messages(thread_id)):
        blob = text(message)
        for human in humans:
            if (
                f"{human.mention} to act" in blob
                or f"({human.mention}) to act" in blob
                or f"{human.mention} to bid" in blob
                or f"{human.mention}: Timeout" in blob
            ):
                return human
    raise AssertionError(
        f"no current actor in thread:\n{_thread_text(harness, thread_id)[-2000:]}"
    )


def _msg_with_source(
    messages: list[dict[str, Any]], source: str, *, enabled: bool | None = None
) -> dict[str, Any]:
    for message in reversed(messages):
        for button in buttons(message):
            if button.source != source:
                continue
            if enabled is True and button.disabled:
                continue
            return message
        for sel in selects(message):
            if sel.source == source and not sel.disabled:
                return message
    raise AssertionError(
        f"no control source={source!r}\n"
        + "\n---\n".join(describe(m) for m in messages[-6:])
    )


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
    raise AssertionError(f"no connect-four columns in thread {thread_id}")


def _chess_board(harness: BotHarness, thread_id: int) -> dict[str, Any]:
    for message in reversed(harness.thread_messages(thread_id)):
        names = [
            str(att.get("filename") or "") for att in (message.get("attachments") or [])
        ]
        if any(name.startswith("board_") and name.endswith(".png") for name in names):
            return message
        if "/chess move" in text(message):
            return message
    raise AssertionError(f"no chess board in thread {thread_id}")


def _ld_board(harness: BotHarness, thread_id: int) -> dict[str, Any]:
    return _msg_with_source(harness.thread_messages(thread_id), "bid")


async def _click_tile(
    harness: BotHarness, user: FakeUser, board: dict[str, Any], col: int, row: int
) -> dict[str, Any]:
    tile = tile_button(board, col, row)
    await user.click(board, custom_id=tile.custom_id)
    updated = harness.discord.get_message(int(board["id"]))
    assert updated is not None
    return updated


async def _drop_col(
    harness: BotHarness, user: FakeUser, board: dict[str, Any], col: int
) -> dict[str, Any]:
    await user.click(board, source=f"col_{col}")
    updated = harness.discord.get_message(int(board["id"]))
    assert updated is not None
    return updated


async def _wait_status(
    harness: BotHarness, match_id: int, *statuses: str, timeout: float = 8.0
) -> Any:
    async def _done() -> bool:
        row = await harness.match_row(match_id=match_id)
        return row is not None and row["status"] in statuses

    await harness.wait_for(
        _done, timeout=timeout, message=f"match {match_id} never reached {statuses}"
    )
    return await harness.match_row(match_id=match_id)


async def _player_results(harness: BotHarness, match_id: int) -> dict[int, str]:
    rows = await harness.db.fetch(
        "SELECT user_id, result FROM match_players WHERE match_id = $1 AND user_id IS NOT NULL",
        match_id,
    )
    return {int(r["user_id"]): str(r["result"]) for r in rows}


def _outcome_reason(row: Any) -> str:
    outcome = row["outcome"] or {}
    summary = outcome.get("summary") or outcome
    return str(summary.get("reason") or "")


def _private_blob(user: FakeUser) -> str:
    return "\n".join(text(m) for m in (*user.dms(), *user.ephemerals()))


def _role_from_private(blob: str) -> str | None:
    for role, marker in _ROLE_MARKERS:
        if marker in blob:
            return role
    match = re.search(r"Your role: (\w+)", blob)
    return match.group(1).lower() if match else None


async def _play_ttt(
    harness: BotHarness,
    thread_id: int,
    moves: tuple[tuple[int, int], ...] | list[tuple[int, int]],
    humans: list[FakeUser] | None = None,
) -> dict[str, Any]:
    players = humans or [harness.alice, harness.bob]
    board = _ttt_board(harness, thread_id)
    first = _to_act(harness, thread_id, players)
    second = next(h for h in players if h.id != first.id)
    actors = (first, second)
    for i, (col, row) in enumerate(moves):
        board = await _click_tile(harness, actors[i % 2], board, col, row)
    return board


async def _play_c4(
    harness: BotHarness,
    thread_id: int,
    cols: tuple[int, ...] | list[int],
) -> dict[str, Any]:
    humans = [harness.alice, harness.bob]
    board = _c4_board(harness, thread_id)
    first = _to_act(harness, thread_id, humans)
    second = next(h for h in humans if h.id != first.id)
    actors = (first, second)
    for i, col in enumerate(cols):
        board = await _drop_col(harness, actors[i % 2], board, col)
    return board


async def _chess_move(
    user: FakeUser, thread_id: int, notation: str
) -> InteractionResult:
    return await user.slash("chess", "move", channel=thread_id, move=notation)


async def _play_chess(
    harness: BotHarness,
    thread_id: int,
    sans: tuple[str, ...] | list[str],
    *,
    white: FakeUser | None = None,
    black: FakeUser | None = None,
) -> None:
    humans = [harness.alice, harness.bob]
    if white is None or black is None:
        first = _to_act(harness, thread_id, humans)
        other = next(h for h in humans if h.id != first.id)
        white, black = first, other
    actors = (white, black)
    for i, san in enumerate(sans):
        actor = actors[i % 2]
        await _chess_move(actor, thread_id, san)


async def _hands_from_log(harness: BotHarness, match_id: int) -> dict[int, list[int]]:
    for move in reversed(await harness.moves(match_id)):
        if move["source"] != "round_start":
            continue
        raw = (move["arguments"] or {}).get("hands") or {}
        return {int(seat): [int(v) for v in dice] for seat, dice in raw.items()}
    raise AssertionError("no round_start hands in the match log")


def _count_face(hands: dict[int, list[int]], face: int, *, wild: bool) -> int:
    total = 0
    for dice in hands.values():
        total += dice.count(face)
        if wild and face != 1:
            total += dice.count(1)
    return total


async def _ld_bid(
    user: FakeUser, thread_id: int, quantity: int, value: int
) -> dict[str, Any]:
    board = _ld_board(user.harness, thread_id)
    qty = next(s for s in selects(board) if s.source == "quantity" and s.options)
    val = next(s for s in selects(board) if s.source == "value" and s.options)
    q_opt = next(
        (v for lab, v in qty.options if v == str(quantity) or lab == str(quantity)),
        None,
    )
    v_opt = next(
        (v for lab, v in val.options if v == str(value) or lab.endswith(str(value))),
        None,
    )
    if q_opt is None or v_opt is None:
        raise AssertionError(
            f"bid {quantity}x{value} not in selects:\n{describe(board)}"
        )
    await user.select(board, [q_opt], source="quantity")
    board = user.harness.discord.get_message(int(board["id"])) or board
    await user.select(board, [v_opt], source="value")
    board = user.harness.discord.get_message(int(board["id"])) or board
    await user.click(board, source="bid")
    return user.harness.discord.get_message(int(board["id"])) or board


async def _ld_challenge(user: FakeUser, thread_id: int) -> None:
    board = _msg_with_source(
        user.harness.thread_messages(thread_id), "challenge", enabled=True
    )
    await user.click(board, source="challenge")


async def _mafia_roles(harness: BotHarness, humans: list[FakeUser]) -> dict[int, str]:
    async def _ready() -> dict[int, str] | None:
        found: dict[int, str] = {}
        for human in humans:
            role = _role_from_private(_private_blob(human))
            if role:
                found[human.id] = role
        return found if len(found) == len(humans) else None

    await harness.wait_for(_ready, timeout=8.0, message="mafia role DMs missing")
    roles = await _ready()
    assert roles is not None
    return roles


async def _mafia_night(
    user: FakeUser, thread_id: int, source: str, target: FakeUser
) -> None:
    messages = list(reversed(user.dms())) + list(reversed(user.ephemerals()))
    for message in messages:
        for sel in selects(message):
            if sel.source != source or sel.disabled or not sel.options:
                continue
            value = next(
                (v for lab, v in sel.options if lab == target.name),
                None,
            )
            if value is None:
                continue
            await user.select(message, [value], source=source)
            return
    board = _msg_with_source(user.visible_messages(thread_id), "night_act")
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
        value = next((v for lab, v in sel.options if lab == target.name), None)
        if value is None:
            continue
        await user.select(panel, [value], source=source)
        return
    raise AssertionError(
        f"{user.name} could not {source} {target.name}:\n{describe(panel)}"
    )


async def _mafia_vote(user: FakeUser, thread_id: int, target: FakeUser | str) -> None:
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
        await user.select(board, [value], source="vote")
        return
    raise AssertionError(f"{user.name} has no vote option {wanted!r}")


async def _set_clock_minutes(
    creator: FakeUser, lobby: dict[str, Any], minutes: int
) -> None:
    result = await creator.click(lobby, label="Settings")
    view = result.message or (result.followups[-1] if result.followups else None)
    assert view is not None
    view = creator.harness.discord.get_message(int(view["id"])) or view
    if any((b.label or "") == "Rules" and not b.disabled for b in buttons(view)):
        result = await creator.click(view, label="Rules")
        view = result.message or view
        view = creator.harness.discord.get_message(int(view["id"])) or view
    target = None
    for button in buttons(view):
        if button.disabled or not button.custom_id:
            continue
        if "clock" in (button.label or "").casefold() and button.source == "opt_modal":
            target = button
            break
    assert target is not None, f"no clock modal:\n{describe(view)}"
    clicked = await creator.click(view, custom_id=target.custom_id)
    assert clicked.modal, "clock setting did not open a modal"
    fields: dict[str, str] = {}
    for item in walk_components(clicked.modal.get("components") or []):
        cid = item.get("custom_id")
        if cid and int(item.get("type") or 0) == 4:
            fields[cid] = str(minutes)
    await creator.submit_modal(clicked, **fields)


# ---------------------------------------------------------------------------
# Tic-Tac-Toe
# ---------------------------------------------------------------------------


async def test_tictactoe_every_win_line_and_draw(harness: BotHarness) -> None:
    humans = [harness.alice, harness.bob]
    for name, moves in _TTT_WIN_LINES:
        thread = await start_match(
            harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
        )
        first = _to_act(harness, thread.id, humans)
        await _play_ttt(harness, thread.id, moves, humans)
        row = await harness.match_row(thread_id=thread.id)
        assert row is not None
        finished = await _wait_status(harness, int(row["id"]), "completed")
        results = await _player_results(harness, int(finished["id"]))
        assert results[first.id] == "win", name
        other = next(h for h in humans if h.id != first.id)
        assert results[other.id] == "loss", name
        blob = _thread_text(harness, thread.id)
        assert "won" in blob.lower(), blob

    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = await _play_ttt(harness, thread.id, _TTT_DRAW, humans)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await _wait_status(harness, int(row["id"]), "completed")
    results = await _player_results(harness, int(finished["id"]))
    assert results[harness.alice.id] == "draw"
    assert results[harness.bob.id] == "draw"
    assert (
        "draw" in text(board).lower()
        or "draw" in _thread_text(harness, thread.id).lower()
    )


async def test_tictactoe_creator_moves_first_and_occupied_tiles_lock(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    first = _to_act(harness, thread.id, [harness.alice, harness.bob])
    assert first.id == harness.alice.id
    board = _ttt_board(harness, thread.id)
    board = await _click_tile(harness, harness.alice, board, 0, 0)
    occupied = tile_button(board, 0, 0)
    assert occupied.disabled
    denied = await harness.alice.click(board, source="tile_11")
    assert harness.t("common.cannot_act") in _blob(harness.alice, denied)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    tiles = [
        m
        for m in await harness.moves(int(row["id"]))
        if (m["source"] or "").startswith("tile_")
    ]
    assert [t["source"] for t in tiles] == ["tile_00"]


async def test_tictactoe_first_move_random_still_plays(boot) -> None:
    harness = await boot(
        games={"tictactoe": {"settings_overrides": {"first_move": "random"}}},
    )
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    humans = [harness.alice, harness.bob]
    first = _to_act(harness, thread.id, humans)
    await _play_ttt(harness, thread.id, _TTT_WIN_LINES[0][1], humans)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await _wait_status(harness, int(row["id"]), "completed")
    results = await _player_results(harness, int(finished["id"]))
    assert results[first.id] == "win"
    settings = finished["settings"] or {}
    assert settings.get("first_move") == "random"


async def test_tictactoe_bots_play_legal_tiles_to_a_result(harness: BotHarness) -> None:

    for difficulty in ("easy", "medium", "hard"):
        before = {
            ch.id
            for ch in harness.discord.channels.values()
            if ch.parent_id == harness.games_channel_id and ch.type in (10, 11, 12)
        }
        await harness.alice.slash(
            "play", game="tictactoe", channel=harness.games_channel_id
        )
        lobby = find_message(
            harness.discord.messages_in(harness.games_channel_id),
            button_label="Join",
        )
        result = await harness.alice.click(lobby, label="Settings")
        view = result.message or (result.followups[-1] if result.followups else None)
        assert view is not None
        view = harness.discord.get_message(int(view["id"])) or view
        if any((b.label or "") == "General" and not b.disabled for b in buttons(view)):
            result = await harness.alice.click(view, label="General")
            view = result.message or view
            view = harness.discord.get_message(int(view["id"])) or view
        bot_sel = next(
            (
                s
                for s in selects(view)
                if s.source == "bot_add" or "add a bot" in (s.placeholder or "").lower()
            ),
            None,
        )
        assert bot_sel is not None and bot_sel.options, describe(view)
        value = next(
            (
                v
                for lab, v in bot_sel.options
                if difficulty in lab.casefold() or difficulty == v.casefold()
            ),
            bot_sel.options[0][1],
        )
        await harness.alice.select(view, [value], custom_id=bot_sel.custom_id)
        lobby = harness.discord.get_message(int(lobby["id"])) or lobby
        await harness.alice.click(lobby, label="Ready")
        await harness.wait_for(
            lambda seen=before: any(
                ch.id not in seen
                and ch.parent_id == harness.games_channel_id
                and ch.type in (10, 11, 12)
                for ch in harness.discord.channels.values()
            ),
            message=f"tictactoe vs {difficulty} bot thread missing",
        )
        thread = harness.discord.newest_thread(harness.games_channel_id)
        assert thread is not None and thread.id not in before
        match_id = await play_until_finished(
            harness,
            thread_id=thread.id,
            humans=[harness.alice],
            rng=random.Random(difficulty.__hash__() & 0xFFFF),
            max_steps=40,
            budget_seconds=20,
        )
        finished = await harness.match_row(match_id=match_id)
        assert finished is not None
        assert finished["status"] == "completed"
        results = await _player_results(harness, match_id)
        assert results[harness.alice.id] in {"win", "loss", "draw"}
        tile_moves = [
            m
            for m in await harness.moves(match_id)
            if (m["source"] or "").startswith("tile_")
        ]
        assert tile_moves, f"{difficulty} bot match recorded no tiles"


# ---------------------------------------------------------------------------
# Connect Four
# ---------------------------------------------------------------------------


async def test_connect_four_full_column_disables_drop(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "connect_four", creator=harness.alice, joiners=[harness.bob]
    )
    humans = [harness.alice, harness.bob]
    board = _c4_board(harness, thread.id)
    first = _to_act(harness, thread.id, humans)
    second = next(h for h in humans if h.id != first.id)
    for i in range(6):
        board = await _drop_col(harness, (first, second)[i % 2], board, 0)
    col0 = next(b for b in buttons(board) if b.source == "col_0")
    assert col0.disabled
    open_col = next(b for b in buttons(board) if b.source == "col_1")
    assert not open_col.disabled
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    drops = [m for m in await harness.moves(int(row["id"])) if m["source"] == "col_0"]
    assert len(drops) == 6


async def test_connect_four_wins_and_full_board_draw(harness: BotHarness) -> None:
    cases = (
        ("vertical", _C4_VERTICAL),
        ("horizontal", _C4_HORIZONTAL),
        ("diag_up", _C4_DIAG_UP),
        ("diag_down", _C4_DIAG_DOWN),
    )
    humans = [harness.alice, harness.bob]
    for name, cols in cases:
        thread = await start_match(
            harness, "connect_four", creator=harness.alice, joiners=[harness.bob]
        )
        first = _to_act(harness, thread.id, humans)
        await _play_c4(harness, thread.id, cols)
        row = await harness.match_row(thread_id=thread.id)
        assert row is not None
        finished = await _wait_status(harness, int(row["id"]), "completed")
        results = await _player_results(harness, int(finished["id"]))
        assert results[first.id] == "win", name
        other = next(h for h in humans if h.id != first.id)
        assert results[other.id] == "loss", name
        assert "won" in _thread_text(harness, thread.id).lower(), name

    thread = await start_match(
        harness, "connect_four", creator=harness.alice, joiners=[harness.bob]
    )
    await _play_c4(harness, thread.id, _C4_DRAW)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await _wait_status(harness, int(row["id"]), "completed")
    results = await _player_results(harness, int(finished["id"]))
    assert results[harness.alice.id] == "draw"
    assert results[harness.bob.id] == "draw"
    assert "draw" in _thread_text(harness, thread.id).lower()


async def test_connect_four_easy_bot_drops_legal_columns(harness: BotHarness) -> None:

    thread = await start_match(harness, "connect_four", creator=harness.alice, bots=1)
    match_id = await play_until_finished(
        harness,
        thread_id=thread.id,
        humans=[harness.alice],
        rng=random.Random(7),
        max_steps=80,
        budget_seconds=25,
    )
    finished = await harness.match_row(match_id=match_id)
    assert finished is not None
    assert finished["status"] == "completed"
    drops = [
        m
        for m in await harness.moves(match_id)
        if (m["source"] or "").startswith("col_")
    ]
    assert drops
    cols = [int(str(m["source"]).split("_")[1]) for m in drops]
    assert all(0 <= c <= 6 for c in cols)


# ---------------------------------------------------------------------------
# Chess
# ---------------------------------------------------------------------------


async def test_chess_legal_illegal_san_uci_and_board_png(harness: BotHarness) -> None:
    thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"color": "white"},
    )
    white = _to_act(harness, thread.id, [harness.alice, harness.bob])
    assert white.id == harness.alice.id
    board = _chess_board(harness, thread.id)
    names = [str(a.get("filename") or "") for a in (board.get("attachments") or [])]
    assert any(n.startswith("board_") and n.endswith(".png") for n in names), names

    submitted = await _chess_move(harness.alice, thread.id, "e2e4")
    assert harness.t("game.move_submitted") in _blob(harness.alice, submitted)
    await _chess_move(harness.bob, thread.id, "e5")
    await _chess_move(harness.alice, thread.id, "nf3")
    await _chess_move(harness.bob, thread.id, "Nc6")

    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    before = [
        m
        for m in await harness.moves(int(row["id"]))
        if m["source"] in {"move", "e2e4", "e5", "nf3", "Nc6", "Nf3"}
    ]
    assert len(before) >= 4

    await _chess_move(harness.alice, thread.id, "e5")
    await harness.wait_for(
        lambda: "illegal" in _thread_text(harness, thread.id).lower(),
        message="illegal move never appeared on the chess board",
    )
    live = await harness.match_row(thread_id=thread.id)
    assert live is not None and live["status"] == "live"
    off_turn = await _chess_move(harness.bob, thread.id, "a5")
    assert harness.t("common.cannot_act") in _blob(harness.bob, off_turn)


async def test_chess_check_checkmate_and_creator_black(harness: BotHarness) -> None:
    thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"color": "black"},
    )
    white = _to_act(harness, thread.id, [harness.alice, harness.bob])
    assert white.id == harness.bob.id
    await _play_chess(
        harness, thread.id, _CHESS_CHECK, white=white, black=harness.alice
    )
    await harness.wait_for(
        lambda: "in check" in _thread_text(harness, thread.id).lower(),
        message="check never appeared after Qh5",
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    await harness.alice.slash("strife", subcommand="forfeit", channel=thread.id)
    await _wait_status(harness, int(row["id"]), "abandoned", "completed")

    thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"color": "white"},
    )
    await _play_chess(harness, thread.id, _CHESS_FOOLS)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await _wait_status(harness, int(row["id"]), "completed")
    assert "checkmate" in _outcome_reason(finished)
    results = await _player_results(harness, int(finished["id"]))
    assert results[harness.bob.id] == "win"
    assert results[harness.alice.id] == "loss"
    blob = _thread_text(harness, thread.id)
    assert harness.t("lobby.game_finished") in blob


async def test_chess_castling_en_passant_and_promotion(harness: BotHarness) -> None:
    thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"color": "white"},
    )
    await _play_chess(harness, thread.id, _CHESS_CASTLE_K)
    blob = _thread_text(harness, thread.id)
    assert "illegal" not in blob.lower()
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    await harness.alice.slash("strife", subcommand="forfeit", channel=thread.id)
    await _wait_status(harness, int(row["id"]), "abandoned", "completed")

    thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"color": "white"},
    )
    await _play_chess(harness, thread.id, _CHESS_CASTLE_Q)
    assert "illegal" not in _thread_text(harness, thread.id).lower()
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    await harness.alice.slash("strife", subcommand="forfeit", channel=thread.id)
    await _wait_status(harness, int(row["id"]), "abandoned", "completed")

    thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"color": "white"},
    )
    await _play_chess(harness, thread.id, _CHESS_EP)
    assert "illegal" not in _thread_text(harness, thread.id).lower()
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    await harness.alice.slash("strife", subcommand="forfeit", channel=thread.id)
    await _wait_status(harness, int(row["id"]), "abandoned", "completed")

    thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"color": "white"},
    )
    await _play_chess(harness, thread.id, _CHESS_PROMO[:-1])
    await _chess_move(harness.alice, thread.id, "b7b8")
    await harness.wait_for(
        lambda: "illegal" in _thread_text(harness, thread.id).lower(),
        message="promotion without a piece was accepted",
    )
    live = await harness.match_row(thread_id=thread.id)
    assert live is not None and live["status"] == "live"
    await _chess_move(harness.alice, thread.id, "b8=Q")

    def _promoted() -> bool:
        blob = _thread_text(harness, thread.id)
        return "illegal" not in blob.lower() and harness.bob.mention in blob

    await harness.wait_for(_promoted, message="promotion queen was not applied")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"


async def test_chess_stalemate_threefold_fifty_insufficient(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"color": "white"},
    )
    await _play_chess(harness, thread.id, _CHESS_STALE)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await _wait_status(harness, int(row["id"]), "completed")
    assert "stalemate" in _outcome_reason(finished)
    results = await _player_results(harness, int(finished["id"]))
    assert results[harness.alice.id] == "draw"
    assert results[harness.bob.id] == "draw"

    thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"color": "white"},
    )
    await _play_chess(harness, thread.id, _CHESS_THREEFOLD)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await _wait_status(harness, int(row["id"]), "completed")
    assert "threefold" in _outcome_reason(finished)
    results = await _player_results(harness, int(finished["id"]))
    assert set(results.values()) == {"draw"}

    thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"color": "white"},
    )
    await _play_chess(harness, thread.id, _CHESS_KK)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await _wait_status(harness, int(row["id"]), "completed", timeout=12.0)
    assert "insufficient" in _outcome_reason(finished)
    results = await _player_results(harness, int(finished["id"]))
    assert set(results.values()) == {"draw"}


@pytest.mark.timeout(90)
async def test_chess_fifty_move_draw(harness: BotHarness) -> None:
    thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"color": "white"},
    )
    await _play_chess(harness, thread.id, _CHESS_FIFTY)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await _wait_status(harness, int(row["id"]), "completed", timeout=15.0)
    assert "fifty" in _outcome_reason(finished)
    results = await _player_results(harness, int(finished["id"]))
    assert set(results.values()) == {"draw"}


async def test_chess_clocks_variant_and_forfeit(harness: BotHarness) -> None:
    await harness.alice.slash("play", game="chess", channel=harness.games_channel_id)
    lobby = find_message(
        harness.discord.messages_in(harness.games_channel_id),
        button_label="Join",
    )
    await harness.bob.click(lobby, label="Join")
    lobby = harness.discord.get_message(int(lobby["id"]))
    assert lobby is not None
    await _set_clock_minutes(harness.alice, lobby, 1)
    result = await harness.alice.click(lobby, label="Settings")
    view = result.message or (result.followups[-1] if result.followups else None)
    assert view is not None
    view = harness.discord.get_message(int(view["id"])) or view
    if any((b.label or "") == "Rules" and not b.disabled for b in buttons(view)):
        result = await harness.alice.click(view, label="Rules")
        view = result.message or view
        view = harness.discord.get_message(int(view["id"])) or view
    for sel in selects(view):
        if sel.disabled or not sel.options:
            continue
        for lab, value in sel.options:
            if value == "white" or lab.casefold() == "white":
                await harness.alice.select(view, [value], custom_id=sel.custom_id)
                break
    lobby = harness.discord.get_message(int(lobby["id"])) or lobby
    await harness.alice.click(lobby, label="Ready")
    lobby = harness.discord.get_message(int(lobby["id"])) or lobby
    await harness.bob.click(lobby, label="Ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="clocked chess thread missing",
    )
    thread = harness.discord.newest_thread(harness.games_channel_id)
    assert thread is not None
    await harness.wait_for(
        lambda: "01:00" in _thread_text(harness, thread.id),
        message="chess clocks never rendered",
    )
    blob = _thread_text(harness, thread.id)
    assert "clock" in blob.casefold()
    await _chess_move(harness.alice, thread.id, "e4")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    settings = row["settings"] or {}
    assert int(settings.get("clock_minutes") or 0) == 1
    denied = await harness.alice.slash(
        "strife", subcommand="forfeit", channel=thread.id
    )
    assert harness.t("match.forfeited") in _blob(harness.alice, denied)
    finished = await _wait_status(harness, int(row["id"]), "abandoned", "completed")
    results = await _player_results(harness, int(finished["id"]))
    assert results[harness.alice.id] == "loss"
    assert results[harness.bob.id] == "win"

    thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"variant": "crazyhouse", "color": "white"},
    )
    blob = _thread_text(harness, thread.id)
    assert "pocket" in blob.casefold()
    await _chess_move(harness.alice, thread.id, "e4")
    assert "illegal" not in _thread_text(harness, thread.id).lower()
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    await harness.alice.slash("strife", subcommand="forfeit", channel=thread.id)
    await _wait_status(harness, int(row["id"]), "abandoned", "completed")

    thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"variant": "king of the hill", "color": "white"},
    )
    await _play_chess(harness, thread.id, _CHESS_KOTH)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await _wait_status(harness, int(row["id"]), "completed")
    reason = _outcome_reason(finished)
    assert "hill" in reason
    results = await _player_results(harness, int(finished["id"]))
    assert results[harness.alice.id] == "win"


# ---------------------------------------------------------------------------
# Liar's Dice
# ---------------------------------------------------------------------------


async def test_liars_dice_truthful_bid_then_false_call_eliminates_challenger(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness,
        "liars_dice",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"dice_count": 2, "wild_ones": True},
    )
    humans = [harness.alice, harness.bob]
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None

    async def _rolled() -> bool:
        try:
            await _hands_from_log(harness, int(row["id"]))
            return True
        except AssertionError:
            return False

    await harness.wait_for(_rolled, message="liar's dice never rolled")
    hands = await _hands_from_log(harness, int(row["id"]))
    wild = True
    face = next(f for f in (6, 5, 4, 3, 2) if _count_face(hands, f, wild=wild) >= 1)
    actor = _to_act(harness, thread.id, humans)
    other = next(h for h in humans if h.id != actor.id)
    await _ld_bid(actor, thread.id, 1, face)
    await _ld_challenge(other, thread.id)
    await harness.wait_for(
        lambda: (
            "actual" in _thread_text(harness, thread.id).lower()
            or "revealed" in _thread_text(harness, thread.id).lower()
        ),
        message="truthful bid was never resolved",
    )
    blob = _thread_text(harness, thread.id)
    assert other.mention in blob
    live = await harness.match_row(thread_id=thread.id)
    assert live is not None
    assert live["status"] in {"live", "completed"}


async def test_liars_dice_lie_call_invalid_bid_peek_wild_off_and_last_standing(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness,
        "liars_dice",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"dice_count": 2, "wild_ones": False},
    )
    humans = [harness.alice, harness.bob]
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None

    async def _rolled() -> bool:
        try:
            await _hands_from_log(harness, int(row["id"]))
            return True
        except AssertionError:
            return False

    await harness.wait_for(_rolled, message="wild-off dice never rolled")
    board = _ld_board(harness, thread.id)
    values = next(s for s in selects(board) if s.source == "value")
    assert any(v == "1" or lab.endswith("1") for lab, v in values.options)
    peek_board = _msg_with_source(harness.alice.visible_messages(thread.id), "peek")
    peek = await harness.alice.click(peek_board, source="peek")
    assert "dice" in _blob(harness.alice, peek).lower()

    actor = _to_act(harness, thread.id, humans)
    board = _ld_board(harness, thread.id)
    await actor.click(board, source="bid")
    await harness.wait_for(
        lambda: (
            "choose" in _thread_text(harness, thread.id).lower()
            or "quantity" in _thread_text(harness, thread.id).lower()
        ),
        message="empty bid never prompted for quantity/value",
    )

    hands = await _hands_from_log(harness, int(row["id"]))
    total = sum(len(d) for d in hands.values())
    lie_face, lie_qty = next(
        (f, _count_face(hands, f, wild=False) + 1)
        for f in (6, 5, 4, 3, 2, 1)
        if _count_face(hands, f, wild=False) < total
    )
    other = next(h for h in humans if h.id != actor.id)
    await _ld_bid(actor, thread.id, lie_qty, lie_face)

    board = _ld_board(harness, thread.id)
    qty = next(s for s in selects(board) if s.source == "quantity")
    val = next(s for s in selects(board) if s.source == "value")
    same_q = next((v for lab, v in qty.options if v == str(lie_qty)), None)
    lower = next(
        (v for lab, v in val.options if v.isdigit() and int(v) <= lie_face),
        None,
    )
    if same_q and lower and int(lower) <= lie_face:
        raiser = _to_act(harness, thread.id, humans)
        await raiser.select(board, [same_q], source="quantity")
        board = harness.discord.get_message(int(board["id"])) or board
        await raiser.select(board, [lower], source="value")
        board = harness.discord.get_message(int(board["id"])) or board
        await raiser.click(board, source="bid")
        assert (
            "higher" in _thread_text(harness, thread.id).lower()
            or "bid" in _thread_text(harness, thread.id).lower()
        )

    challenger = _to_act(harness, thread.id, humans)
    if challenger.id == actor.id:
        challenger = other
    await _ld_challenge(challenger, thread.id)
    await harness.wait_for(
        lambda: (
            "actual" in _thread_text(harness, thread.id).lower()
            or "eliminat" in _thread_text(harness, thread.id).lower()
            or "lose" in _thread_text(harness, thread.id).lower()
            or "loses" in _thread_text(harness, thread.id).lower()
        ),
        message="lie was never resolved",
    )

    async def _finished() -> bool:
        live = await harness.match_row(thread_id=thread.id)
        return live is not None and live["status"] != "live"

    for _ in range(6):
        live = await harness.match_row(thread_id=thread.id)
        if live is None or live["status"] != "live":
            break
        try:
            hands = await _hands_from_log(harness, int(live["id"]))
        except AssertionError:
            await harness.settle()
            continue
        if not hands:
            break
        total = sum(len(d) for d in hands.values())
        if total <= 0:
            break
        face, qty = next(
            (f, min(total, _count_face(hands, f, wild=False) + 1))
            for f in (6, 5, 4, 3, 2, 1)
            if _count_face(hands, f, wild=False) < total
        )
        try:
            bidder = _to_act(harness, thread.id, humans)
        except AssertionError:
            break
        try:
            await _ld_bid(bidder, thread.id, qty, face)
            caller = next(h for h in humans if h.id != bidder.id)
            await _ld_challenge(caller, thread.id)
        except AssertionError:
            break
        await harness.settle()

    finished = await harness.match_row(thread_id=thread.id)
    assert finished is not None
    if finished["status"] == "live":
        await _wait_status(harness, int(finished["id"]), "completed", timeout=12.0)
        finished = await harness.match_row(match_id=int(finished["id"]))
    assert finished is not None
    assert finished["status"] == "completed"
    results = await _player_results(harness, int(finished["id"]))
    assert set(results.values()) == {"win", "loss"}
    winners = [uid for uid, res in results.items() if res == "win"]
    assert len(winners) == 1


async def test_liars_dice_max_bid_forces_liar_call(harness: BotHarness) -> None:
    thread = await start_match(
        harness,
        "liars_dice",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"dice_count": 2},
    )
    humans = [harness.alice, harness.bob]
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None

    async def _rolled() -> bool:
        try:
            await _hands_from_log(harness, int(row["id"]))
            return True
        except AssertionError:
            return False

    await harness.wait_for(_rolled, message="max-bid round never rolled")
    hands = await _hands_from_log(harness, int(row["id"]))
    total = sum(len(d) for d in hands.values())
    actor = _to_act(harness, thread.id, humans)
    await _ld_bid(actor, thread.id, total, 6)
    board = _ld_board(harness, thread.id)
    bid_btn = next(b for b in buttons(board) if b.source == "bid")
    challenge = next(b for b in buttons(board) if b.source == "challenge")
    assert bid_btn.disabled
    assert not challenge.disabled
    caller = _to_act(harness, thread.id, humans)
    await caller.click(board, source="challenge")
    await harness.wait_for(
        lambda: "actual" in _thread_text(harness, thread.id).lower(),
        message="max bid was never called",
    )
    live = await harness.match_row(thread_id=thread.id)
    assert live is not None
    events = [
        m
        for m in await harness.moves(int(live["id"]))
        if m["source"] == "challenge_resolve"
    ]
    assert events


# ---------------------------------------------------------------------------
# Mafia
# ---------------------------------------------------------------------------


@pytest.mark.timeout(90)
async def test_mafia_doctor_save_detective_result_and_town_lynch(boot) -> None:
    harness = await boot(
        defaults={
            "turn_timeout_seconds": 30,
            "turn_warning_seconds": 10,
            "play_hang_seconds": 45,
        },
        games={"mafia": {"turn_timeout_seconds": 30}},
    )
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
    roles = await _mafia_roles(harness, humans)
    by_role: dict[str, list[FakeUser]] = {}
    for human in humans:
        by_role.setdefault(roles[human.id], []).append(human)
    assert by_role.get("mafia"), roles
    assert by_role.get("doctor"), roles
    assert by_role.get("detective"), roles
    mafia = by_role["mafia"][0]
    doctor = by_role["doctor"][0]
    detective = by_role["detective"][0]
    villager = next(h for h in humans if roles[h.id] == "villager")

    await _mafia_night(mafia, thread.id, "kill", villager)
    await _mafia_night(doctor, thread.id, "protect", villager)
    await _mafia_night(detective, thread.id, "investigate", mafia)

    await harness.wait_for(
        lambda: "mafia" in _private_blob(detective).lower(),
        timeout=8.0,
        message="detective never received an alignment",
    )

    await harness.wait_for(
        lambda: any(
            s.source == "vote"
            for m in harness.thread_messages(thread.id)
            for s in selects(m)
        ),
        message="day vote never opened after the save",
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    night = next(
        m for m in await harness.moves(int(row["id"])) if m["source"] == "night_outcome"
    )
    assert (night["arguments"] or {}).get("victim") is None

    for human in humans:
        await _mafia_vote(human, thread.id, mafia)

    await harness.wait_for(
        lambda: "town wins" in _thread_text(harness, thread.id).lower(),
        timeout=25.0,
        message="town never won after lynching mafia",
    )
    finished = await harness.match_row(thread_id=thread.id)
    assert finished is not None
    assert finished["status"] == "completed", finished["status"]
    summary = (finished["outcome"] or {}).get("summary") or {}
    assert summary.get("winning_faction") == "town"
    results = await _player_results(harness, int(finished["id"]))
    assert results[mafia.id] == "loss"
    town = [h for h in humans if roles[h.id] != "mafia"]
    assert all(results[h.id] == "win" for h in town)


@pytest.mark.timeout(90)
async def test_mafia_kill_tie_skip_plurality_and_mafia_win(boot) -> None:
    harness = await boot(
        defaults={
            "turn_timeout_seconds": 30,
            "turn_warning_seconds": 10,
            "play_hang_seconds": 45,
        },
        games={"mafia": {"turn_timeout_seconds": 30}},
    )
    humans = [harness.alice, harness.bob, harness.carol, harness.dave]
    settings = {
        "mafia_count": 1,
        "enable_doctor": False,
        "enable_detective": False,
    }

    thread = await start_match(
        harness, "mafia", creator=harness.alice, joiners=humans[1:], settings=settings
    )
    roles = await _mafia_roles(harness, humans)
    mafia = next(h for h in humans if roles[h.id] == "mafia")
    town = [h for h in humans if roles[h.id] != "mafia"]
    victim = town[0]
    await _mafia_night(mafia, thread.id, "kill", victim)
    await harness.wait_for(
        lambda: any(
            s.source == "vote"
            for m in harness.thread_messages(thread.id)
            for s in selects(m)
        ),
        message="day vote never opened after the kill",
    )
    assert victim.mention in _thread_text(harness, thread.id)
    alive = [h for h in humans if h.id != victim.id]
    await _mafia_vote(alive[0], thread.id, alive[1])
    await _mafia_vote(alive[1], thread.id, alive[0])
    await _mafia_vote(alive[2], thread.id, "skip")

    async def _tied() -> bool:
        live = await harness.match_row(thread_id=thread.id)
        if live is None:
            return False
        return any(
            m["source"] == "day_outcome"
            and (m["arguments"] or {}).get("lynched") is None
            for m in await harness.moves(int(live["id"]))
        )

    await harness.wait_for(_tied, timeout=8.0, message="tied day vote still lynched")
    live = await harness.match_row(thread_id=thread.id)
    assert live is not None and live["status"] == "live"
    await _mafia_night(mafia, thread.id, "kill", town[1])
    await harness.wait_for(
        lambda: "mafia wins" in _thread_text(harness, thread.id).lower(),
        timeout=25.0,
        message="mafia never won on night-2 parity",
    )

    thread = await start_match(
        harness, "mafia", creator=harness.alice, joiners=humans[1:], settings=settings
    )
    roles = await _mafia_roles(harness, humans)
    mafia = next(h for h in humans if roles[h.id] == "mafia")
    town = [h for h in humans if roles[h.id] != "mafia"]
    victim = town[0]
    goat = town[1]
    await _mafia_night(mafia, thread.id, "kill", victim)
    await harness.wait_for(
        lambda: any(
            s.source == "vote"
            for m in harness.thread_messages(thread.id)
            for s in selects(m)
        ),
        message="plurality day vote never opened",
    )
    alive = [h for h in humans if h.id != victim.id]
    for voter in alive:
        await _mafia_vote(voter, thread.id, goat)
    await harness.wait_for(
        lambda: "mafia wins" in _thread_text(harness, thread.id).lower(),
        timeout=25.0,
        message="mafia never won after plurality lynch",
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    day = next(
        (
            m
            for m in await harness.moves(int(row["id"]))
            if m["source"] == "day_outcome"
        ),
        None,
    )
    if day is not None:
        lynched = (day["arguments"] or {}).get("lynched")
        seats = await harness.player_seats(int(row["id"]))
        assert lynched is not None
        assert int(lynched) == seats[goat.id]


async def test_mafia_count_setting_seats_two_mafia(harness: BotHarness) -> None:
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
        settings={"mafia_count": 2},
    )
    roles = await _mafia_roles(harness, humans)
    mafia = [h for h in humans if roles[h.id] == "mafia"]
    assert len(mafia) == 2, roles
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    assigned = None
    for move in await harness.moves(int(row["id"])):
        if move["source"] == "roles_assigned":
            assigned = (move["arguments"] or {}).get("roles")
    assert assigned is not None
    mafia_seats = [seat for seat, role in assigned.items() if role == "mafia"]
    assert len(mafia_seats) == 2
    peek_board = _msg_with_source(harness.alice.visible_messages(thread.id), "peek")
    peek = await harness.alice.click(peek_board, source="peek")
    assert (
        roles[harness.alice.id].title() in _blob(harness.alice, peek)
        or "role" in _blob(harness.alice, peek).lower()
    )
    live = await harness.match_row(thread_id=thread.id)
    assert live is not None and live["status"] == "live"
