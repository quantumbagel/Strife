"""Adversarial end-to-end tic-tac-toe through the fake Discord harness.

These tests assert the behavior a player should see. A failure here is a
repro, not a fix.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import (
    click_tile,
    create_lobby,
    forfeit,
    open_settings,
    open_settings_tab,
    start_match,
)
from tests.harness.render import (
    buttons,
    find_board,
    find_live_rematch,
    private_blob,
    selects,
    text,
    tile_button,
    walk_components,
)
from tests.harness.users import FakeUser

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(120)]

# X completes the top row and the left column on the ninth move.
_DOUBLE_LINE = (
    (1, 0),
    (1, 1),
    (2, 0),
    (2, 1),
    (0, 1),
    (1, 2),
    (0, 2),
    (2, 2),
    (0, 0),
)
_DRAW = (
    (0, 0),
    (1, 0),
    (2, 0),
    (1, 1),
    (0, 1),
    (0, 2),
    (1, 2),
    (2, 2),
    (2, 1),
)
_O_WIN = (
    (0, 1),
    (0, 0),
    (1, 1),
    (1, 0),
    (2, 2),
    (2, 0),
)
_SUCCESS = 3


def _mark(emoji: str | None) -> str:
    """Map a rendered tile emoji back to ``x`` or ``o``."""
    if not emoji:
        return ""
    if "❌" in emoji or "tictactoe_x" in emoji.lower():
        return "x"
    if "⭕" in emoji or "tictactoe_o" in emoji.lower():
        return "o"
    return emoji.lower()


def _to_act(harness: BotHarness, thread_id: int, humans: list[FakeUser]) -> FakeUser:
    board = find_board(harness, thread_id, source_prefix="tile_", count=9)
    blob = text(board)
    for human in humans:
        if f"{human.mention} to act" in blob:
            return human
    raise AssertionError(f"no actor on the board:\n{blob}")


def _tile_buttons(board: dict[str, Any]) -> list[Any]:
    return [b for b in buttons(board) if (b.source or "").startswith("tile_")]


async def _tile_moves(harness: BotHarness, match_id: int) -> list[Any]:
    return [
        row
        for row in await harness.moves(match_id)
        if str(row["source"] or "").startswith("tile_")
    ]


async def _wait_free(harness: BotHarness) -> None:
    registries = harness.bot.lobby.registries
    await harness.wait_for(
        lambda: registries.location_of(harness.alice.id) is None
        and registries.location_of(harness.bob.id) is None,
        message="players were still seated after the match ended",
    )


async def _play(
    harness: BotHarness, thread_id: int, moves: tuple[tuple[int, int], ...]
) -> dict[str, Any]:
    humans = [harness.alice, harness.bob]
    board = find_board(harness, thread_id, source_prefix="tile_", count=9)
    for col, row in moves:
        actor = _to_act(harness, thread_id, humans)
        board = await click_tile(actor, board, col, row)
    return harness.discord.get_message(int(board["id"])) or board


async def _open_replay_last(user: FakeUser, code: str, channel: int) -> dict[str, Any]:
    result = await user.slash(
        "strife", subcommand="replay", match=code, channel=channel
    )
    view = result.view()
    if any(b.source == "last" and not b.disabled for b in buttons(view)):
        stepped = await user.click(view, source="last")
        view = stepped.view()
    return view


def _assert_discord_limits(board: dict[str, Any]) -> None:
    blob = text(board)
    assert blob.strip(), "board message is empty"
    assert len(blob) <= 2000, len(blob)
    tiles = _tile_buttons(board)
    assert len(tiles) == 9, [(b.source, b.label) for b in tiles]
    for button in tiles:
        label = button.label or ""
        assert len(label) <= 80, repr(label)
        assert button.custom_id and len(button.custom_id) <= 100
    rows = [
        node
        for node in walk_components(board.get("components") or [])
        if node.get("type") == 1
    ]
    tile_rows = [
        node
        for node in rows
        if any(
            str(child.get("custom_id") or "")
            for child in node.get("components") or []
        )
    ]
    assert tile_rows, "board has no action rows"
    assert all(len(node.get("components") or []) <= 5 for node in rows)
    assert sum(len(node.get("components") or []) for node in tile_rows) >= 9


async def test_opening_board_names_the_creator_and_fits_discord(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    _assert_discord_limits(board)
    blob = text(board)
    assert f"{harness.alice.mention} to act" in blob
    assert f"{harness.bob.mention} to act" not in blob
    assert "x" in blob.lower() or "tictactoe_x" in blob.lower() or "❌" in blob
    assert not private_blob(harness.alice).strip()
    assert not private_blob(harness.bob).strip()
    for tile in _tile_buttons(board):
        assert not tile.disabled
        assert tile.emoji is None


async def test_double_clicks_land_exactly_one_mark(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    same = await asyncio.gather(
        harness.alice.click(board, source="tile_00"),
        harness.alice.click(board, source="tile_00"),
        return_exceptions=True,
    )
    assert any(not isinstance(item, BaseException) for item in same), same
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    tiles = await _tile_moves(harness, int(row["id"]))
    assert [t["source"] for t in tiles] == ["tile_00"], tiles
    assert tiles[0]["actor_seat"] == (await harness.player_seats(int(row["id"])))[
        harness.alice.id
    ]
    await forfeit(harness.alice, thread.id)
    await harness.wait_status(int(row["id"]), "abandoned")
    await _wait_free(harness)

    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    mixed = await asyncio.gather(
        harness.alice.click(board, source="tile_00"),
        harness.alice.click(board, source="tile_11"),
        harness.bob.click(board, source="tile_22"),
        return_exceptions=True,
    )
    assert any(not isinstance(item, BaseException) for item in mixed), mixed
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    tiles = await _tile_moves(harness, int(row["id"]))
    assert len(tiles) == 1, [(t["source"], t["actor_seat"]) for t in tiles]
    assert tiles[0]["actor_seat"] == (await harness.player_seats(int(row["id"])))[
        harness.alice.id
    ]
    assert tiles[0]["source"] in {"tile_00", "tile_11"}


async def test_illegal_clicks_do_not_change_the_log(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    off = await harness.bob.click(board, source="tile_00")
    assert harness.t("common.cannot_act") in off.text()
    board = await click_tile(harness.alice, board, 0, 0)
    again = await harness.alice.click(board, source="tile_11")
    assert harness.t("common.cannot_act") in again.text()
    occupied = tile_button(board, 0, 0)
    assert occupied.disabled
    assert occupied.emoji and "o" not in occupied.emoji.lower().replace("tictactoe_", "")
    denied = await harness.bob.click(board, source="tile_00", allow_disabled=True)
    assert harness.t("errors.invalid_action") in denied.text()
    spectator = await harness.carol.click(board, source="tile_11")
    assert harness.t("errors.not_a_player") in spectator.text()
    forged = harness.signed_custom_id("g_move:", thread.id, "tile_99")
    forged_result = await harness.bob.click_custom_id(board, forged)
    assert harness.t("errors.invalid_action") in forged_result.text()
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    tiles = await _tile_moves(harness, int(row["id"]))
    assert [t["source"] for t in tiles] == ["tile_00"]
    live = harness.discord.get_message(int(board["id"])) or board
    assert tile_button(live, 0, 0).emoji
    assert tile_button(live, 1, 1).emoji is None


async def test_stale_board_after_a_win_rejects_clicks_and_replay_ends(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    moves = ((0, 0), (1, 0), (1, 1), (2, 0), (2, 2))
    board = await _play(harness, thread.id, moves)
    await harness.wait_for(
        lambda: "won" in text(harness.discord.get_message(int(board["id"])) or {}).lower(),
        message="winning board never posted",
    )
    board = harness.discord.get_message(int(board["id"])) or board
    assert all(b.disabled for b in _tile_buttons(board))
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    await harness.wait_status(int(row["id"]), "completed")
    before = len(await harness.moves(int(row["id"])))
    stale = await harness.bob.click(board, source="tile_02", allow_disabled=True)
    assert harness.t("common.game_ended") in stale.text()
    assert len(await harness.moves(int(row["id"]))) == before
    finished = await harness.match_row(match_id=int(row["id"]))
    assert finished is not None and finished["status"] == "completed"
    assert int(finished["total_turns"]) == 5

    last = await _open_replay_last(
        harness.alice, str(finished["code"]), harness.games_channel_id
    )
    blob = text(last)
    assert "won" in blob.lower()
    assert "to act" not in blob.lower()
    assert harness.shows(blob, "replay.action_label_detail", current=1, total=1, label="Final") or (
        "Final" in blob
    )
    success = [b for b in _tile_buttons(last) if b.style == _SUCCESS]
    assert len(success) == 3, [(b.source, b.style) for b in _tile_buttons(last)]


async def test_double_winning_line_highlights_every_cell(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = await _play(harness, thread.id, _DOUBLE_LINE)
    await harness.wait_for(
        lambda: "won" in text(harness.discord.get_message(int(board["id"])) or {}).lower(),
        message="double-line finish never posted a winner",
    )
    board = harness.discord.get_message(int(board["id"])) or board
    styles = {b.source: b.style for b in _tile_buttons(board)}
    expected = {"tile_00", "tile_10", "tile_20", "tile_01", "tile_02"}
    highlighted = {source for source, style in styles.items() if style == _SUCCESS}
    assert highlighted == expected, styles
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    results = await harness.player_results(int(row["id"]))
    assert results[harness.alice.id] == "win"
    assert results[harness.bob.id] == "loss"


async def test_draw_and_second_player_win_update_stats(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = await _play(harness, thread.id, _DRAW)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await harness.wait_status(int(row["id"]), "completed")
    results = await harness.player_results(int(finished["id"]))
    assert results[harness.alice.id] == "draw"
    assert results[harness.bob.id] == "draw"
    blob = text(board).lower()
    assert "draw" in blob
    assert "won" not in blob
    assert int(finished["total_turns"]) == 9
    await _wait_free(harness)

    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    await _play(harness, thread.id, _O_WIN)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await harness.wait_status(int(row["id"]), "completed")
    results = await harness.player_results(int(finished["id"]))
    assert results[harness.bob.id] == "win", results
    assert results[harness.alice.id] == "loss"
    stats = {
        int(item["user_id"]): item
        for item in await harness.db.fetch(
            "SELECT user_id, wins, losses, draws, played FROM user_game_stats "
            "WHERE game_key = 'tictactoe'"
        )
    }
    assert int(stats[harness.alice.id]["draws"]) == 1
    assert int(stats[harness.alice.id]["losses"]) == 1
    assert int(stats[harness.alice.id]["wins"]) == 0
    assert int(stats[harness.alice.id]["played"]) == 2
    assert int(stats[harness.bob.id]["draws"]) == 1
    assert int(stats[harness.bob.id]["wins"]) == 1
    assert int(stats[harness.bob.id]["losses"]) == 0
    assert int(stats[harness.bob.id]["played"]) == 2


async def test_forfeit_ends_for_either_seat_and_replay_opens(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    await forfeit(harness.alice, thread.id)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await harness.wait_status(int(row["id"]), "abandoned")
    results = await harness.player_results(int(finished["id"]))
    assert results[harness.alice.id] == "loss"
    assert results[harness.bob.id] == "win"
    assert await _tile_moves(harness, int(finished["id"])) == []
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    board_text = text(board)
    assert all(b.disabled for b in _tile_buttons(board))
    stale = await harness.bob.click(board, source="tile_00", allow_disabled=True)
    assert harness.t("common.game_ended") in stale.text()

    last = await _open_replay_last(
        harness.bob, str(finished["code"]), harness.games_channel_id
    )
    replay_text = text(last)
    assert "forfeit" in replay_text.lower()
    forfeit_board_text = board_text
    forfeit_replay_text = replay_text

    stats = {
        int(item["user_id"]): item
        for item in await harness.db.fetch(
            "SELECT user_id, wins, losses, played FROM user_game_stats "
            "WHERE game_key = 'tictactoe'"
        )
    }
    assert int(stats[harness.alice.id]["losses"]) == 1
    assert int(stats[harness.bob.id]["wins"]) == 1
    await _wait_free(harness)

    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    await click_tile(
        harness.alice,
        find_board(harness, thread.id, source_prefix="tile_", count=9),
        0,
        0,
    )
    await forfeit(harness.alice, thread.id)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await harness.wait_status(int(row["id"]), "abandoned")
    results = await harness.player_results(int(finished["id"]))
    assert results[harness.alice.id] == "loss"
    assert results[harness.bob.id] == "win"
    tiles = await _tile_moves(harness, int(finished["id"]))
    assert [t["source"] for t in tiles] == ["tile_00"]
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    marks = [b for b in _tile_buttons(board) if b.emoji]
    assert len(marks) == 1
    assert _mark(marks[0].emoji) == "x", marks[0].emoji
    problems = []
    if "forfeit" not in forfeit_board_text.lower():
        problems.append(f"thread board does not say forfeit: {forfeit_board_text!r}")
    if "to act" in forfeit_replay_text.lower():
        problems.append(f"forfeit replay still says to act: {forfeit_replay_text!r}")
    assert not problems, problems


async def test_rematch_double_vote_and_old_board_do_not_leak(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    await _play(harness, thread.id, ((0, 0), (1, 0), (1, 1), (2, 0), (2, 2)))
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    await harness.wait_status(int(row["id"]), "completed")
    old_board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    rematch = find_live_rematch(harness)
    await harness.alice.click(rematch, source="vote")
    await harness.alice.click(rematch, source="vote")
    rematch = harness.discord.get_message(int(rematch["id"])) or rematch
    label = next(b.label or "" for b in buttons(rematch) if b.source == "vote")
    assert harness.shows(label, "match.rematch_progress", count=1, total=2), label
    before = {int(m["id"]) for m in harness.discord.messages_in(harness.games_channel_id)}
    await harness.bob.click(rematch, source="vote")
    await harness.wait_for(
        lambda: any(
            b.source == "ready"
            for m in harness.discord.messages_in(harness.games_channel_id)
            if int(m["id"]) not in before
            for b in buttons(m)
        ),
        message="rematch lobby was not posted",
    )
    lobby = next(
        m
        for m in harness.discord.messages_in(harness.games_channel_id)
        if int(m["id"]) not in before and any(b.source == "ready" for b in buttons(m))
    )
    await harness.alice.click(lobby, source="ready")
    lobby = harness.discord.get_message(int(lobby["id"])) or lobby
    await harness.bob.click(lobby, source="ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None
        and (
            harness.discord.newest_thread(harness.games_channel_id).id != thread.id
        ),
        message="rematch did not open a new thread",
    )
    new_thread = harness.discord.newest_thread(harness.games_channel_id)
    assert new_thread is not None
    stale = await harness.alice.click(old_board, source="tile_02", allow_disabled=True)
    assert harness.t("common.game_ended") in stale.text()
    new_row = await harness.match_row(thread_id=new_thread.id)
    assert new_row is not None and new_row["status"] == "live"
    assert await _tile_moves(harness, int(new_row["id"])) == []
    assert _to_act(harness, new_thread.id, [harness.alice, harness.bob]).id == (
        harness.alice.id
    )
    await click_tile(
        harness.alice,
        find_board(harness, new_thread.id, source_prefix="tile_", count=9),
        2,
        2,
    )
    tiles = await _tile_moves(harness, int(new_row["id"]))
    assert [t["source"] for t in tiles] == ["tile_22"]


async def test_creator_moves_first_after_random_seat_shuffle(
    harness: BotHarness,
) -> None:
    seen: set[int] = set()
    checked_seat_one = False
    for _ in range(8):
        thread = await start_match(
            harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
        )
        row = await harness.match_row(thread_id=thread.id)
        assert row is not None
        seats = await harness.player_seats(int(row["id"]))
        seen.add(seats[harness.alice.id])
        actor = _to_act(harness, thread.id, [harness.alice, harness.bob])
        assert actor.id == harness.alice.id
        if seats[harness.alice.id] == 1:
            checked_seat_one = True
            board = await click_tile(
                harness.alice,
                find_board(harness, thread.id, source_prefix="tile_", count=9),
                1,
                1,
            )
            tiles = await _tile_moves(harness, int(row["id"]))
            assert tiles[0]["actor_seat"] == 1
            assert _mark(tile_button(board, 1, 1).emoji) == "x"
        await forfeit(harness.alice, thread.id)
        await harness.wait_status(int(row["id"]), "abandoned")
        await _wait_free(harness)
    assert seen == {0, 1}, seen
    assert checked_seat_one


async def test_player_count_rejects_one_and_three(harness: BotHarness) -> None:
    lobby = await create_lobby(harness, harness.alice, "tictactoe")
    assert not any(b.source == "ready" for b in buttons(lobby))
    assert harness.shows(text(lobby), "lobby.waiting_for_players", count=1, min=2)
    join = next(b for b in buttons(lobby) if b.source == "join")
    resource_id = int(str(join.custom_id).split(":", 1)[1].split("/", 1)[0])
    forged_ready = harness.signed_custom_id("lobby_ready:", resource_id, "ready")
    denied = await harness.alice.click_custom_id(lobby, forged_ready)
    reason = harness.t("errors.need_players", describe="2")
    assert harness.t("lobby.cannot_start", reason=reason) in denied.text()
    assert harness.discord.newest_thread(harness.games_channel_id) is None

    await harness.bob.click(lobby, source="join")
    lobby = harness.discord.get_message(int(lobby["id"])) or lobby
    assert not any(b.source == "join" for b in buttons(lobby))
    full = await harness.carol.slash(
        "strife",
        subcommand="lobby join",
        creator=str(harness.alice.id),
        channel=harness.games_channel_id,
    )
    assert harness.t("errors.lobby_full") in full.text()
    settings = await open_settings(harness.alice, lobby)
    general = await open_settings_tab(harness.alice, settings, "general")
    assert not any(
        sel.source == "bot_add" and not sel.disabled for sel in selects(general)
    )
    assert harness.discord.newest_thread(harness.games_channel_id) is None


async def test_member_leave_does_not_crash_the_match(harness: BotHarness) -> None:
    """Leaving the guild forfeits the live seat (commit b9fe0c2).

    Same rule as tests/e2e/test_match_lifecycle.py::test_leaving_the_guild_forfeits_the_live_seat.
    The match ends cleanly for the player who stayed, and the old board refuses clicks.
    """
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    harness.discord.member_leave(harness.guild_id, harness.bob.id)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await harness.wait_status(int(row["id"]), "abandoned")
    results = await harness.player_results(int(finished["id"]))
    assert results[harness.bob.id] == "loss", results
    assert results[harness.alice.id] == "win", results
    await _wait_free(harness)
    stale = await harness.alice.click(board, source="tile_00", allow_disabled=True)
    assert harness.t("common.game_ended") in stale.text()
    assert await _tile_moves(harness, int(finished["id"])) == []
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    assert all(b.disabled for b in _tile_buttons(board))
    blob = text(board)
    assert "to act" not in blob
    assert harness.bob.mention in blob or harness.bob.name in blob


async def test_skip_timeout_gives_consecutive_marks_and_stays_live(boot) -> None:
    harness = await boot(
        games={
            "tictactoe": {
                "turn_timeout_consequence": "skip",
                "turn_timeout_seconds": 4,
                "turn_warning_seconds": 1,
                "settings_overrides": {"first_move": "creator"},
            }
        },
        defaults={
            "turn_timeout_seconds": 4,
            "turn_warning_seconds": 1,
            "play_hang_seconds": 90,
            "turn_timeout_consequence": "skip",
        },
    )
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])

    async def _timeouts() -> int:
        return sum(
            1
            for move in await harness.moves(match_id)
            if move["source"] == "timeout"
        )

    async def _at_least(count: int) -> bool:
        return await _timeouts() >= count

    await harness.wait_for(
        lambda: _at_least(1),
        timeout=14,
        message="creator timeout never skipped the turn",
    )
    assert _to_act(harness, thread.id, [harness.alice, harness.bob]).id == harness.bob.id
    await click_tile(
        harness.bob,
        find_board(harness, thread.id, source_prefix="tile_", count=9),
        0,
        0,
    )
    await harness.wait_for(
        lambda: _at_least(2),
        timeout=14,
        message="second skip never returned the turn",
    )
    assert _to_act(harness, thread.id, [harness.alice, harness.bob]).id == harness.bob.id
    board = await click_tile(
        harness.bob,
        find_board(harness, thread.id, source_prefix="tile_", count=9),
        1,
        0,
    )
    tiles = await _tile_moves(harness, match_id)
    seats = await harness.player_seats(match_id)
    assert [t["source"] for t in tiles] == ["tile_00", "tile_10"]
    assert {t["actor_seat"] for t in tiles} == {seats[harness.bob.id]}
    emojis = [b.emoji or "" for b in _tile_buttons(board) if b.emoji]
    assert len(emojis) == 2, [(b.source, b.emoji) for b in _tile_buttons(board)]
    assert [_mark(emoji) for emoji in emojis] == ["o", "o"], emojis
    busy = await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    assert harness.t("errors.already_in_session") in busy.text()
    await harness.wait_for(
        lambda: _at_least(4),
        timeout=24,
        message="skip loop stopped before four timeouts",
    )
    still = await harness.match_row(match_id=match_id)
    assert still is not None and still["status"] == "live"


async def test_strike_timeout_skips_without_placing_a_mark(boot) -> None:
    harness = await boot(
        games={
            "tictactoe": {
                "turn_timeout_consequence": "strike",
                "turn_timeout_seconds": 3,
                "turn_warning_seconds": 1,
                "turn_timeout_max_strikes": 5,
                "settings_overrides": {"first_move": "creator"},
            }
        },
        defaults={
            "turn_timeout_seconds": 3,
            "turn_warning_seconds": 1,
            "play_hang_seconds": 45,
            "turn_timeout_max_strikes": 5,
            "turn_timeout_consequence": "strike",
        },
    )
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    await harness.wait_for(
        lambda: _has_source(harness, match_id, "timeout"),
        timeout=14,
        message="strike did not inject a timeout",
    )
    assert await _tile_moves(harness, match_id) == []
    assert _to_act(harness, thread.id, [harness.alice, harness.bob]).id == harness.bob.id
    board = await click_tile(
        harness.bob,
        find_board(harness, thread.id, source_prefix="tile_", count=9),
        0,
        0,
    )
    tiles = await _tile_moves(harness, match_id)
    assert [t["source"] for t in tiles] == ["tile_00"]
    mark = tile_button(board, 0, 0)
    assert _mark(mark.emoji) == "o", mark.emoji
    still = await harness.match_row(match_id=match_id)
    assert still is not None and still["status"] == "live"


async def _has_source(harness: BotHarness, match_id: int, source: str) -> bool:
    return any(move["source"] == source for move in await harness.moves(match_id))


async def test_takeover_places_one_mark_for_the_afk_player(boot) -> None:
    harness = await boot(
        games={
            "tictactoe": {
                "turn_timeout_seconds": 3,
                "turn_warning_seconds": 1,
                "settings_overrides": {"first_move": "creator"},
            }
        },
        defaults={
            "turn_timeout_seconds": 3,
            "turn_warning_seconds": 1,
            "play_hang_seconds": 40,
        },
    )
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    await harness.wait_for(
        lambda: _tile_count(harness, match_id),
        timeout=15,
        message="AFK takeover never placed a tile",
    )
    tiles = await _tile_moves(harness, match_id)
    assert len(tiles) == 1, [(t["source"], t["actor_seat"]) for t in tiles]
    seats = await harness.player_seats(match_id)
    assert tiles[0]["actor_seat"] == seats[harness.alice.id]
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    marks = [b for b in _tile_buttons(board) if b.emoji]
    assert len(marks) == 1
    assert _mark(marks[0].emoji) == "x", marks[0].emoji
    assert _to_act(harness, thread.id, [harness.alice, harness.bob]).id == harness.bob.id
    # The bot picks among equally good squares at random, so click one that is
    # still free instead of assuming which square it took.
    free = [b.source for b in _tile_buttons(board) if not b.emoji]
    assert len(free) == 8 and tiles[0]["source"] not in free, free
    denied = await harness.alice.click(board, source=free[0])
    assert (
        harness.t("errors.not_a_player") in denied.text()
        or harness.t("common.cannot_act") in denied.text()
    )
    still = await harness.match_row(match_id=match_id)
    assert still is not None and still["status"] == "live"
    assert len(await _tile_moves(harness, match_id)) == 1


async def _tile_count(harness: BotHarness, match_id: int) -> bool:
    return len(await _tile_moves(harness, match_id)) >= 1


async def test_forfeit_during_bot_search_does_not_paint_unlogged_marks(
    harness: BotHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    import strife.games.tictactoe.bot as botmod

    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    calls = {"n": 0}
    original = botmod._minimax

    def slow(game, seat, bot, maximizing):
        calls["n"] += 1
        if calls["n"] == 1:
            loop.call_soon_threadsafe(started.set)
            time.sleep(2.5)
        return original(game, seat, bot, maximizing)

    monkeypatch.setattr(botmod, "_minimax", slow)
    lobby = await create_lobby(harness, harness.alice, "tictactoe")
    settings = await open_settings(harness.alice, lobby)
    general = await open_settings_tab(harness.alice, settings, "general")
    await harness.alice.select(general, ["hard"], source="bot_add")
    lobby = harness.discord.get_message(int(lobby["id"])) or lobby
    await harness.alice.click(lobby, source="ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="hard-bot match did not start",
    )
    thread = harness.discord.newest_thread(harness.games_channel_id)
    assert thread is not None
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    click_task = asyncio.create_task(click_tile(harness.alice, board, 2, 2))
    await asyncio.wait_for(started.wait(), timeout=15)
    session = harness.bot.sessions.get_game(thread.id)
    assert session is not None
    # The search is mid-flight with a trial mark placed. Since commit 7f8d677
    # that mark lives on a private copy, so the live board holds only Alice's
    # logged mark.
    search = getattr(session.game, "_search_board", None)
    assert search is not None and sum(cell is not None for cell in search) >= 2, search
    dirty = list(session.game.board)
    assert sum(cell is not None for cell in dirty) == 1, dirty
    began = time.monotonic()
    await forfeit(harness.alice, thread.id)
    elapsed = time.monotonic() - began
    click_task.cancel()
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    await harness.wait_status(int(row["id"]), "abandoned")
    tiles = [t["source"] for t in await _tile_moves(harness, int(row["id"]))]
    rendered = find_board(harness, thread.id, source_prefix="tile_", count=9)
    painted = sorted(b.source for b in _tile_buttons(rendered) if b.emoji)
    logged = set(tiles)
    unlogged = [source for source in painted if source not in logged]
    assert not unlogged, (
        f"painted={painted} logged={tiles} dirty={dirty} "
        f"forfeit_seconds={elapsed:.2f} minimax_calls={calls['n']}"
    )
