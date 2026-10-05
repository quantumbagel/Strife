"""Live matches survive bot restarts: same board, private state, abandon, timeouts."""

from __future__ import annotations

import asyncio
import shutil
import time
from pathlib import Path
from typing import Any

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import start_match
from tests.harness.render import buttons, selects, text, tile_button
from tests.harness.users import FakeUser

pytestmark = pytest.mark.e2e

_REPO = Path(__file__).resolve().parents[2]
_TEMPLATE = _REPO / "templates" / "game-plugin"

_TTT_WIN = (
    (0, 0),
    (1, 0),
    (1, 1),
    (2, 0),
    (2, 2),
)

_FINISHED = frozenset({"completed", "abandoned", "cancelled", "errored"})


def _thread_blob(harness: BotHarness, thread_id: int) -> str:
    return "\n".join(text(m) for m in harness.thread_messages(thread_id))


def _actor_to_move(harness: BotHarness, message: dict[str, Any]) -> FakeUser:
    blob = text(message)
    marker = blob.lower().find("to act")
    if marker < 0:
        marker = blob.lower().find("to bid")
    window = blob[: marker if marker >= 0 else len(blob)]
    for user in (harness.alice, harness.bob, harness.carol):
        if user.mention in window or user.name in window:
            return user
    raise AssertionError(f"could not see whose turn it is:\n{blob}")


async def _board_for(harness: BotHarness, thread_id: int) -> dict[str, Any]:
    async def _ready() -> bool:
        row = await harness.match_row(thread_id=thread_id)
        if row is None or not row["board_message_id"]:
            return False
        return harness.discord.get_message(int(row["board_message_id"])) is not None

    await harness.wait_for(
        _ready, timeout=8.0, message=f"no board for thread {thread_id}"
    )
    row = await harness.match_row(thread_id=thread_id)
    assert row is not None
    payload = harness.discord.get_message(int(row["board_message_id"]))
    assert payload is not None
    return payload


async def _wait_same_board(
    harness: BotHarness, thread_id: int, board_id: int, *, clickable_prefix: str | None
) -> dict[str, Any]:
    await harness.wait_for(
        lambda: harness.shows(
            _thread_blob(harness, thread_id), "match.session_resumed"
        ),
        timeout=8.0,
        message="resume notice never posted",
    )

    async def _ready() -> bool:
        payload = harness.discord.get_message(board_id)
        if payload is None:
            return False
        if clickable_prefix is None:
            return True
        return any(
            (b.source or "").startswith(clickable_prefix) and not b.disabled
            for b in buttons(payload)
        )

    await harness.wait_for(
        _ready, timeout=8.0, message="resumed board never became ready"
    )
    payload = harness.discord.get_message(board_id)
    assert payload is not None, "board message missing after restart"
    return payload


def _assert_contiguous(moves: list[Any]) -> None:
    indexes = [int(row["turn_index"]) for row in moves]
    assert indexes, "match has no moves"
    assert indexes == list(range(indexes[0], indexes[0] + len(indexes))), indexes
    assert len(indexes) == len(set(indexes)), f"duplicate turn_index values: {indexes}"


async def _assert_replay(harness: BotHarness, code: str) -> None:
    result = await harness.alice.slash(
        "strife", subcommand="replay", match=code, channel=harness.games_channel_id
    )
    payloads = [
        p for p in (result.message, *result.followups, *harness.alice.ephemerals()) if p
    ]
    blob = "\n".join(text(p) for p in payloads)
    assert code in blob
    assert harness.shows(blob, "replay.action_label") or any(
        buttons(p) for p in payloads
    ), blob


async def _assert_single_finished(
    harness: BotHarness, *, match_id: int, game_key: str
) -> Any:
    rows = await harness.db.fetch("SELECT * FROM matches WHERE game_key = $1", game_key)
    assert len(rows) == 1, f"expected one {game_key} match, got {rows}"
    assert rows[0]["id"] == match_id
    assert rows[0]["status"] in _FINISHED, rows[0]["status"]
    return rows[0]


async def _player_results(harness: BotHarness, match_id: int) -> dict[int, str]:
    rows = await harness.db.fetch(
        "SELECT user_id, result FROM match_players WHERE match_id = $1 AND user_id IS NOT NULL",
        match_id,
    )
    return {int(r["user_id"]): r["result"] for r in rows}


async def _stats(harness: BotHarness, game_key: str) -> dict[int, Any]:
    rows = await harness.db.fetch(
        "SELECT user_id, wins, losses, draws, played FROM user_game_stats WHERE game_key = $1",
        game_key,
    )
    return {int(r["user_id"]): r for r in rows}


async def _assert_occupancy_released(harness: BotHarness, *users: FakeUser) -> None:
    sessions = harness.bot.sessions
    for user in users:
        loc = sessions.location_of(user.id)
        assert loc is None, f"{user.name} still occupied: {loc}"


async def _click_tile(
    user: FakeUser, board: dict[str, Any], col: int, row: int
) -> dict[str, Any]:
    tile = tile_button(board, col, row)
    await user.click(board, custom_id=tile.custom_id)
    updated = user.harness.discord.get_message(int(board["id"]))
    assert updated is not None
    return updated


async def _click_col(user: FakeUser, board: dict[str, Any], col: int) -> dict[str, Any]:
    await user.click(board, source=f"col_{col}")
    updated = user.harness.discord.get_message(int(board["id"]))
    assert updated is not None
    return updated


async def _chess_move(user: FakeUser, thread_id: int, move: str) -> None:
    await user.slash("chess", "move", channel=thread_id, move=move)


async def _peek(user: FakeUser, board: dict[str, Any]) -> str:
    before = list(user.ephemerals())
    await user.click(board, source="peek")
    await user.harness.wait_for(
        lambda: len(user.ephemerals()) > len(before),
        message=f"{user.name} peek did not open an ephemeral",
    )
    return text(user.ephemerals()[-1])


async def _select_form(
    user: FakeUser, board: dict[str, Any], source: str, value: str
) -> dict[str, Any]:
    payload = user.harness.discord.get_message(int(board["id"])) or board
    for sel in selects(payload):
        if sel.source == source and not sel.disabled:
            await user.select(payload, [value], custom_id=sel.custom_id)
            return user.harness.discord.get_message(int(board["id"])) or payload
    raise AssertionError(f"no enabled select source={source!r} on board {board['id']}")


async def _coup_income(user: FakeUser, board: dict[str, Any]) -> dict[str, Any]:
    payload = await _select_form(user, board, "action", "income")
    await user.click(payload, source="submit_action")
    updated = user.harness.discord.get_message(int(board["id"]))
    assert updated is not None
    return updated


async def _liars_bid(
    user: FakeUser, board: dict[str, Any], *, quantity: str, value: str
) -> dict[str, Any]:
    payload = await _select_form(user, board, "quantity", quantity)
    payload = await _select_form(user, payload, "value", value)
    await user.click(payload, source="bid")
    updated = user.harness.discord.get_message(int(board["id"]))
    assert updated is not None
    return updated


async def _forfeit_and_finish(
    harness: BotHarness, match_id: int, *users: FakeUser
) -> None:
    """Forfeit seated humans until the match leaves ``live``.

    A forfeit only unblocks ``play()`` when it is the waiting seat's answer, so
    try the current actor first, then everyone else.
    """
    for user in users:
        row = await harness.match_row(match_id=match_id)
        if row is None or row["status"] != "live":
            return
        loc = harness.bot.sessions.location_of(user.id)
        if loc is None or loc.kind != "game":
            continue
        await user.slash("strife", subcommand="forfeit", channel=loc.thread_id)
        await harness.settle()

    async def _done() -> bool:
        row = await harness.match_row(match_id=match_id)
        return row is not None and row["status"] != "live"

    await harness.wait_for(
        _done, timeout=10.0, message="match still live after forfeit"
    )


def _install_template(dest: Path) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(_TEMPLATE, dest)


async def test_tictactoe_survives_restart_to_completion(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = await _board_for(harness, thread.id)
    board_id = int(board["id"])
    board = await _click_tile(harness.alice, board, *_TTT_WIN[0])
    board = await _click_tile(harness.bob, board, *_TTT_WIN[1])
    match = await harness.match_row(thread_id=thread.id)
    assert match is not None and match["status"] == "live"
    match_id = int(match["id"])

    await harness.restart()
    board = await _wait_same_board(
        harness, thread.id, board_id, clickable_prefix="tile_"
    )
    assert int(board["id"]) == board_id

    for i, (col, row) in enumerate(_TTT_WIN[2:]):
        actor = harness.alice if i % 2 == 0 else harness.bob
        board = await _click_tile(actor, board, col, row)
        assert int(board["id"]) == board_id

    await harness.wait_for(
        lambda: "won" in text(harness.discord.get_message(board_id) or {}).lower(),
        message="tictactoe never showed a winner after resume",
    )
    finished = await _assert_single_finished(
        harness, match_id=match_id, game_key="tictactoe"
    )
    assert finished["status"] == "completed"
    results = await _player_results(harness, match_id)
    assert results[harness.alice.id] == "win"
    assert results[harness.bob.id] == "loss"
    stats = await _stats(harness, "tictactoe")
    assert stats[harness.alice.id]["wins"] == 1
    assert stats[harness.alice.id]["played"] == 1
    assert stats[harness.bob.id]["losses"] == 1
    moves = await harness.moves(match_id)
    _assert_contiguous(moves)
    tiles = [m["source"] for m in moves if str(m["source"]).startswith("tile_")]
    assert tiles == [f"tile_{c}{r}" for c, r in _TTT_WIN]
    await _assert_replay(harness, finished["code"])


async def test_connect_four_survives_restart_to_completion(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "connect_four", creator=harness.alice, joiners=[harness.bob]
    )
    board = await _board_for(harness, thread.id)
    board_id = int(board["id"])
    first = _actor_to_move(harness, board)
    second = harness.bob if first is harness.alice else harness.alice

    board = await _click_col(first, board, 0)
    board = await _click_col(second, board, 1)
    match = await harness.match_row(thread_id=thread.id)
    assert match is not None and match["status"] == "live"
    match_id = int(match["id"])

    await harness.restart()
    board = await _wait_same_board(
        harness, thread.id, board_id, clickable_prefix="col_"
    )
    assert int(board["id"]) == board_id

    board = await _click_col(first, board, 0)
    board = await _click_col(second, board, 1)
    board = await _click_col(first, board, 0)
    board = await _click_col(second, board, 1)
    board = await _click_col(first, board, 0)

    await harness.wait_for(
        lambda: "won" in text(harness.discord.get_message(board_id) or {}).lower(),
        message="connect four never showed a winner after resume",
    )
    finished = await _assert_single_finished(
        harness, match_id=match_id, game_key="connect_four"
    )
    assert finished["status"] == "completed"
    results = await _player_results(harness, match_id)
    assert results[first.id] == "win"
    assert results[second.id] == "loss"
    stats = await _stats(harness, "connect_four")
    assert stats[first.id]["wins"] == 1
    assert stats[second.id]["losses"] == 1
    moves = await harness.moves(match_id)
    _assert_contiguous(moves)
    cols = [m["source"] for m in moves if str(m["source"]).startswith("col_")]
    assert cols == ["col_0", "col_1", "col_0", "col_1", "col_0", "col_1", "col_0"]
    await _assert_replay(harness, finished["code"])


async def test_chess_survives_restart_to_completion(harness: BotHarness) -> None:
    thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"color": "white"},
    )
    board = await _board_for(harness, thread.id)
    board_id = int(board["id"])
    blob = text(board)
    assert harness.alice.mention in blob or harness.alice.name in blob

    await _chess_move(harness.alice, thread.id, "f2f3")
    await _chess_move(harness.bob, thread.id, "e7e5")
    match = await harness.match_row(thread_id=thread.id)
    assert match is not None and match["status"] == "live"
    match_id = int(match["id"])

    await harness.restart()
    board = await _wait_same_board(harness, thread.id, board_id, clickable_prefix=None)
    assert int(board["id"]) == board_id

    await _chess_move(harness.alice, thread.id, "g2g4")
    await _chess_move(harness.bob, thread.id, "d8h4")

    async def _finished() -> bool:
        row = await harness.match_row(match_id=match_id)
        return row is not None and row["status"] != "live"

    await harness.wait_for(
        _finished, timeout=10.0, message="chess did not finish after fool's mate"
    )
    finished = await _assert_single_finished(
        harness, match_id=match_id, game_key="chess"
    )
    assert finished["status"] == "completed"
    results = await _player_results(harness, match_id)
    assert results[harness.bob.id] == "win"
    assert results[harness.alice.id] == "loss"
    stats = await _stats(harness, "chess")
    assert stats[harness.bob.id]["wins"] == 1
    assert stats[harness.alice.id]["losses"] == 1
    moves = await harness.moves(match_id)
    _assert_contiguous(moves)
    played = []
    for move in moves:
        if move["source"] == "move":
            played.append(str((move["arguments"] or {}).get("move") or ""))
        else:
            played.append(str(move["source"]))
    assert any(p.replace(" ", "").lower() in {"f2f3", "f3"} for p in played), played
    assert any(p.replace(" ", "").lower() in {"e7e5", "e5"} for p in played), played
    assert any(p.replace(" ", "").lower() in {"g2g4", "g4"} for p in played), played
    assert any(p.replace(" ", "").lower() in {"d8h4", "qh4", "qdh4"} for p in played), (
        played
    )
    outcome = finished["outcome"] or {}
    desc = str(outcome.get("description") or "").lower()
    thread_blob = _thread_blob(harness, thread.id).lower()
    final_board = harness.discord.get_message(board_id)
    final_text = text(final_board or {}).lower()
    assert (
        "won" in desc
        or "checkmate" in desc
        or "won" in thread_blob
        or "checkmate" in thread_blob
        or "won" in final_text
        or "checkmate" in final_text
    ), (desc, final_text, thread_blob)
    await _assert_replay(harness, finished["code"])


async def test_coup_survives_restart_private_state_and_finish(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "coup", creator=harness.alice, joiners=[harness.bob]
    )
    board = await _board_for(harness, thread.id)
    board_id = int(board["id"])
    actor = _actor_to_move(harness, board)
    board = await _coup_income(actor, board)
    match = await harness.match_row(thread_id=thread.id)
    assert match is not None and match["status"] == "live"
    match_id = int(match["id"])

    await harness.restart()
    board = await _wait_same_board(harness, thread.id, board_id, clickable_prefix=None)
    assert int(board["id"]) == board_id
    await harness.wait_for(
        lambda: any(
            (b.source or "") == "peek"
            for b in buttons(harness.discord.get_message(board_id) or {})
        ),
        message="coup peek missing after resume",
    )
    board = harness.discord.get_message(board_id)
    assert board is not None

    alice_peek = await _peek(harness.alice, board)
    bob_peek = await _peek(harness.bob, board)
    assert (
        "your cards" in alice_peek.lower()
        or "duke" in alice_peek.lower()
        or "assassin" in alice_peek.lower()
        or "captain" in alice_peek.lower()
        or "ambassador" in alice_peek.lower()
        or "contessa" in alice_peek.lower()
    ), alice_peek
    public = _thread_blob(harness, thread.id).lower()
    for secret in ("your cards",):
        assert secret not in public
    # Each peek is that player's own ephemeral; the other player never receives it.
    alice_eph_ids = {int(m["id"]) for m in harness.alice.ephemerals()}
    bob_eph_ids = {int(m["id"]) for m in harness.bob.ephemerals()}
    assert alice_eph_ids.isdisjoint(bob_eph_ids)
    alice_dms = "\n".join(text(m) for m in harness.alice.dms()).lower()
    bob_dms = "\n".join(text(m) for m in harness.bob.dms()).lower()
    assert alice_peek.lower() not in bob_dms
    assert bob_peek.lower() not in alice_dms

    board = harness.discord.get_message(board_id)
    assert board is not None
    assert any(
        b.source == "submit_action" and not b.disabled for b in buttons(board)
    ) or any(s.source == "action" and not s.disabled for s in selects(board)), text(
        board
    )
    nxt = _actor_to_move(harness, board)
    board = await _coup_income(nxt, board)
    assert int(board["id"]) == board_id

    current = _actor_to_move(harness, harness.discord.get_message(board_id) or board)
    leftover = harness.bob if current is harness.alice else harness.alice
    await _forfeit_and_finish(harness, match_id, current, leftover)
    finished = await _assert_single_finished(
        harness, match_id=match_id, game_key="coup"
    )
    results = await _player_results(harness, match_id)
    assert set(results.values()) <= {"win", "loss", "draw"}
    assert any(value in {"win", "loss"} for value in results.values()), results
    stats = await _stats(harness, "coup")
    assert stats[current.id]["played"] == 1
    assert stats[leftover.id]["played"] == 1
    moves = await harness.moves(match_id)
    _assert_contiguous(moves)
    await _assert_replay(harness, finished["code"])


async def test_liars_dice_survives_restart_private_state_and_finish(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "liars_dice", creator=harness.alice, joiners=[harness.bob]
    )
    board = await _board_for(harness, thread.id)
    board_id = int(board["id"])
    actor = _actor_to_move(harness, board)
    board = await _liars_bid(actor, board, quantity="1", value="2")
    match = await harness.match_row(thread_id=thread.id)
    assert match is not None and match["status"] == "live"
    match_id = int(match["id"])

    await harness.restart()
    board = await _wait_same_board(harness, thread.id, board_id, clickable_prefix=None)
    assert int(board["id"]) == board_id
    await harness.wait_for(
        lambda: any(
            (b.source or "") == "peek"
            for b in buttons(harness.discord.get_message(board_id) or {})
        ),
        message="liars dice peek missing after resume",
    )
    board = harness.discord.get_message(board_id)
    assert board is not None

    alice_peek = await _peek(harness.alice, board)
    bob_peek = await _peek(harness.bob, board)
    dice_faces = "⚀⚁⚂⚃⚄⚅"
    assert "your dice" in alice_peek.lower() or any(
        ch in alice_peek for ch in dice_faces
    ), alice_peek
    assert "your dice" in bob_peek.lower() or any(
        ch in bob_peek for ch in dice_faces
    ), bob_peek
    public = _thread_blob(harness, thread.id)
    assert "rolled hand" not in public.lower()
    alice_eph_ids = {int(m["id"]) for m in harness.alice.ephemerals()}
    bob_eph_ids = {int(m["id"]) for m in harness.bob.ephemerals()}
    assert alice_eph_ids.isdisjoint(bob_eph_ids)

    board = harness.discord.get_message(board_id)
    assert board is not None
    assert any(b.source == "bid" and not b.disabled for b in buttons(board)), text(
        board
    )
    nxt = _actor_to_move(harness, board)
    await _liars_bid(nxt, board, quantity="1", value="3")
    assert harness.discord.get_message(board_id) is not None

    current = _actor_to_move(harness, harness.discord.get_message(board_id) or board)
    leftover = harness.bob if current is harness.alice else harness.alice
    await _forfeit_and_finish(harness, match_id, current, leftover)
    finished = await _assert_single_finished(
        harness, match_id=match_id, game_key="liars_dice"
    )
    results = await _player_results(harness, match_id)
    assert set(results.values()) <= {"win", "loss", "draw"}
    assert any(value in {"win", "loss"} for value in results.values()), results
    stats = await _stats(harness, "liars_dice")
    assert stats[current.id]["played"] == 1
    assert stats[leftover.id]["played"] == 1
    moves = await harness.moves(match_id)
    _assert_contiguous(moves)
    await _assert_replay(harness, finished["code"])


async def test_until_any_bot_race_shutdown_is_prompt(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "spyfall", creator=harness.alice, joiners=[harness.bob], bots=1
    )
    board = await _board_for(harness, thread.id)
    board_id = int(board["id"])
    match = await harness.match_row(thread_id=thread.id)
    assert match is not None and match["status"] == "live"
    match_id = int(match["id"])
    assert any((b.source or "") == "pass" and not b.disabled for b in buttons(board)), (
        text(board)
    )

    started = time.monotonic()
    await harness.restart()
    elapsed = time.monotonic() - started
    assert elapsed < 15.0, f"restart hung for {elapsed:.1f}s during until=any bot race"

    board = await _wait_same_board(harness, thread.id, board_id, clickable_prefix=None)
    row = await harness.match_row(match_id=match_id)
    assert row is not None
    assert row["status"] == "live", row["status"]
    assert int(board["id"]) == board_id

    alice_peek = await _peek(harness.alice, board)
    bob_peek = await _peek(harness.bob, board)
    public = _thread_blob(harness, thread.id)
    peeks = (alice_peek, bob_peek)
    spy_peeks = [p for p in peeks if "You are the spy" in p]
    loc_peeks = [
        p.split("**")[1].strip()
        for p in peeks
        if "Secret location" in p and "You are the spy" not in p and "**" in p
    ]
    assert len(spy_peeks) + len(loc_peeks) == 2, (alice_peek, bob_peek)
    assert len(spy_peeks) <= 1, spy_peeks
    assert loc_peeks, (alice_peek, bob_peek)
    assert len(set(loc_peeks)) == 1, loc_peeks
    location = loc_peeks[0]
    for spy_blob in spy_peeks:
        assert location not in spy_blob
    assert "You are the spy" not in public
    assert "Secret location:" not in public
    alice_eph_ids = {int(m["id"]) for m in harness.alice.ephemerals()}
    bob_eph_ids = {int(m["id"]) for m in harness.bob.ephemerals()}
    assert alice_eph_ids.isdisjoint(bob_eph_ids)

    board = harness.discord.get_message(board_id)
    assert board is not None
    row = await harness.match_row(match_id=match_id)
    assert row is not None
    assert row["status"] == "live"


async def test_click_during_resume_applied_once_or_retry(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = await _board_for(harness, thread.id)
    board_id = int(board["id"])
    board = await _click_tile(harness.alice, board, *_TTT_WIN[0])
    board = await _click_tile(harness.bob, board, *_TTT_WIN[1])
    match = await harness.match_row(thread_id=thread.id)
    assert match is not None
    match_id = int(match["id"])
    third = tile_button(board, *_TTT_WIN[2])
    old_bot = harness.bot
    click_result: list[Any] = []

    async def _click_as_soon_as_new_bot() -> None:
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if harness.bot is not old_bot and not harness.bot.is_closed():
                try:
                    click_result.append(
                        await harness.alice.click(board, custom_id=third.custom_id)
                    )
                except AssertionError as exc:
                    click_result.append(exc)
                return
            await asyncio.sleep(0.01)
        click_result.append(AssertionError("new bot never appeared during restart"))

    task = asyncio.create_task(_click_as_soon_as_new_bot())
    await harness.restart()
    await asyncio.wait_for(task, timeout=5.0)

    board = harness.discord.get_message(board_id)
    assert board is not None, "board disappeared after in-flight click"
    row = await harness.match_row(match_id=match_id)
    assert row is not None
    tiles_disabled = all(
        b.disabled for b in buttons(board) if (b.source or "").startswith("tile_")
    )
    if tiles_disabled or harness.shows(text(board), "lobby.game_finished"):
        assert row["status"] in _FINISHED, row["status"]
    else:
        assert row["status"] == "live", row["status"]

    moves = await harness.moves(match_id)
    tiles = [m["source"] for m in moves if str(m["source"]).startswith("tile_")]
    assert tiles.count(f"tile_{_TTT_WIN[2][0]}{_TTT_WIN[2][1]}") <= 1, tiles

    assert click_result, "in-flight click never attempted"
    retry_text = ""
    if not isinstance(click_result[0], Exception):
        result = click_result[0]
        retry_text = "\n".join(
            text(p)
            for p in (result.message, *result.followups, *harness.alice.ephemerals())
            if p
        )
    else:
        retry_text = str(click_result[0])

    applied = f"tile_{_TTT_WIN[2][0]}{_TTT_WIN[2][1]}" in tiles
    rejected = harness.shows(retry_text, "errors.match_resuming") or harness.shows(
        retry_text, "errors_help.match_resuming"
    )
    assert applied or rejected, (
        f"in-flight click neither applied nor rejected with retry text; "
        f"tiles={tiles} click={click_result!r} blob={retry_text!r}"
    )

    remaining = _TTT_WIN[3:] if applied else _TTT_WIN[2:]
    board = await _wait_same_board(
        harness, thread.id, board_id, clickable_prefix="tile_"
    )
    start_parity = 1 if applied else 0
    for i, (col, row_i) in enumerate(remaining):
        actor = harness.alice if (i + start_parity) % 2 == 0 else harness.bob
        board = await _click_tile(actor, board, col, row_i)

    await harness.wait_for(
        lambda: "won" in text(harness.discord.get_message(board_id) or {}).lower(),
        message="tictactoe did not finish after in-flight resume click",
    )
    finished = await _assert_single_finished(
        harness, match_id=match_id, game_key="tictactoe"
    )
    assert finished["status"] == "completed"
    moves = await harness.moves(match_id)
    _assert_contiguous(moves)
    tiles = [m["source"] for m in moves if str(m["source"]).startswith("tile_")]
    assert tiles == [f"tile_{c}{r}" for c, r in _TTT_WIN], tiles
    await _assert_replay(harness, finished["code"])


async def test_plugin_build_change_abandons_and_releases(boot) -> None:
    harness = await boot(
        plugins={"my_game": _install_template},
        games={"my_game": {"enabled": True}},
    )
    thread = await start_match(
        harness, "my_game", creator=harness.alice, joiners=[harness.bob]
    )
    match = await harness.match_row(thread_id=thread.id)
    assert match is not None and match["status"] == "live"
    match_id = int(match["id"])
    first_build = harness.bot.plugin_manager.build_for("my_game")
    assert first_build

    async def _mutate(_db_url, _config_dir, plugins_dir: Path) -> None:
        path = plugins_dir / "my_game" / "game.py"
        path.write_text(
            path.read_text(encoding="utf-8") + "\n# fingerprint-change\n",
            encoding="utf-8",
        )

    await harness.restart(before_boot=_mutate)
    second = harness.bot.plugin_manager.build_for("my_game")
    assert second and second != first_build

    await harness.wait_for(
        lambda: harness.shows(_thread_blob(harness, thread.id), "match.interrupted"),
        timeout=8.0,
        message="interrupted notice never posted after plugin build change",
    )
    row = await harness.match_row(match_id=match_id)
    assert row is not None
    assert row["status"] == "abandoned", row["status"]
    assert await harness.db.fetchval("SELECT count(*) FROM matches") == 1
    await _assert_occupancy_released(harness, harness.alice, harness.bob)
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    lobby = next(
        m
        for m in reversed(harness.discord.messages_in(harness.games_channel_id))
        if any(b.source == "join" for b in buttons(m))
    )
    assert lobby is not None


async def test_deleted_thread_while_down_abandons(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = await _board_for(harness, thread.id)
    await _click_tile(harness.alice, board, 0, 0)
    match = await harness.match_row(thread_id=thread.id)
    assert match is not None and match["status"] == "live"
    match_id = int(match["id"])
    thread_id = thread.id

    async def _delete_while_down(_db_url, _config_dir, _plugins_dir: Path) -> None:
        harness.discord.delete_channel_silently(thread_id)

    await harness.restart(before_boot=_delete_while_down)

    async def _abandoned() -> bool:
        row = await harness.match_row(match_id=match_id)
        return row is not None and row["status"] == "abandoned"

    await harness.wait_for(
        _abandoned, timeout=8.0, message="deleted-thread match was not abandoned"
    )
    assert await harness.db.fetchval("SELECT count(*) FROM matches") == 1
    await _assert_occupancy_released(harness, harness.alice, harness.bob)
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    lobby = next(
        m
        for m in reversed(harness.discord.messages_in(harness.games_channel_id))
        if any(b.source == "join" for b in buttons(m))
    )
    assert lobby is not None


async def test_pending_timeout_honored_after_resume(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = await _board_for(harness, thread.id)
    board_id = int(board["id"])
    match = await harness.match_row(thread_id=thread.id)
    assert match is not None and match["status"] == "live"
    match_id = int(match["id"])
    assert harness.alice.mention in text(board) or harness.alice.name in text(board)

    await harness.restart()
    board = await _wait_same_board(
        harness, thread.id, board_id, clickable_prefix="tile_"
    )
    row = await harness.match_row(match_id=match_id)
    assert row is not None and row["status"] == "live"

    deadline = time.monotonic() + 0.4
    while time.monotonic() < deadline:
        still = await harness.match_row(match_id=match_id)
        assert still is not None and still["status"] == "live"
        mid = await harness.moves(match_id)
        timeout_sources = {"timeout", "bot_takeover", "timeout_strike", "game_end"}
        early = [m["source"] for m in mid if m["source"] in timeout_sources]
        assert not early, f"timeout fired instantly on resume: {early}"
        await harness.settle()
    live_board = harness.discord.get_message(board_id)
    assert live_board is not None
    assert any(
        (b.source or "").startswith("tile_") and not b.disabled
        for b in buttons(live_board)
    )

    async def _timeout_landed() -> bool:
        moves = await harness.moves(match_id)
        if any(m["source"] in timeout_sources for m in moves):
            return True
        row_now = await harness.match_row(match_id=match_id)
        return row_now is not None and row_now["status"] != "live"

    await harness.wait_for(
        _timeout_landed,
        timeout=8.0,
        message="turn deadline never fired after resume (timer reset forever?)",
    )
    moves = await harness.moves(match_id)
    _assert_contiguous(moves)
    sources = [m["source"] for m in moves]
    assert any(s in timeout_sources or s == "bot_takeover" for s in sources), sources
    row = await harness.match_row(match_id=match_id)
    assert row is not None
    assert row["id"] == match_id
