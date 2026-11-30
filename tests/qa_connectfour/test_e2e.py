"""Connect Four through the fake Discord harness."""

from __future__ import annotations

import asyncio

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import assert_released, forfeit, start_match, wait_source
from tests.harness.render import (
    all_public_text,
    buttons,
    find_board,
    find_live_rematch,
    find_lobby,
    text,
)
from tests.harness.users import FakeUser
from tests.qa_connectfour.test_rules import EMPTY, RED, YELLOW

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(120)]

_DRAW = (
    5, 4, 5, 0, 6, 2, 4, 5, 5, 0, 4, 1, 1, 0, 4, 5, 6, 5, 3, 1, 1, 2, 2, 6,
    2, 6, 6, 3, 6, 2, 0, 3, 0, 3, 3, 4, 3, 1, 4, 2, 1, 0,
)
_MARKS = {RED, YELLOW, EMPTY}


def _actor(harness: BotHarness, thread_id: int, humans: list[FakeUser]) -> FakeUser:
    for message in reversed(harness.thread_messages(thread_id)):
        blob = text(message)
        for human in humans:
            if f"{human.mention} to act" in blob:
                return human
    raise AssertionError(all_public_text(harness, thread_id)[-1500:])


def _other(humans: list[FakeUser], actor: FakeUser) -> FakeUser:
    return next(human for human in humans if human.id != actor.id)


def _board(harness: BotHarness, thread_id: int) -> dict:
    return find_board(harness, thread_id, source_prefix="col_", count=7)


def _rows(blob: str) -> list[list[str]]:
    found: list[list[str]] = []
    for line in blob.splitlines():
        parts = line.split()
        if len(parts) == 7 and all(part in _MARKS for part in parts):
            found.append(parts)
    return found


def _session(harness: BotHarness, thread_id: int):
    sessions = harness.bot.sessions
    return sessions.get_game(int(thread_id))


def _live_board(harness: BotHarness, thread_id: int) -> list:
    session = _session(harness, thread_id)
    assert session is not None
    return list(session.game.board)


def _gravity(board: list) -> bool:
    for col in range(7):
        seen_empty = False
        for row in range(5, -1, -1):
            if board[row * 7 + col] is None:
                seen_empty = True
            elif seen_empty:
                return False
    return True


async def _drop(harness: BotHarness, user: FakeUser, thread_id: int, col: int) -> None:
    board = _board(harness, thread_id)
    await user.click(board, source=f"col_{col}")


async def _play(
    harness: BotHarness, thread_id: int, columns: tuple[int, ...] | list[int]
) -> FakeUser:
    humans = [harness.alice, harness.bob]
    first = _actor(harness, thread_id, humans)
    second = _other(humans, first)
    for index, col in enumerate(columns):
        await _drop(harness, first if index % 2 == 0 else second, thread_id, col)
    return first


async def test_render_gravity_colors_and_discord_limits(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "connect_four", creator=harness.alice, joiners=[harness.bob]
    )
    humans = [harness.alice, harness.bob]
    board = _board(harness, thread.id)
    blob = text(board)
    assert blob.strip()
    assert "❓" not in blob
    assert len(blob) < 2000
    rows = _rows(blob)
    assert len(rows) == 6, blob
    assert all(cell == EMPTY for cell in rows[0])
    assert all(cell == EMPTY for cell in rows[5])
    labels = [button.label for button in buttons(board)]
    assert labels == ["1", "2", "3", "4", "5", "6", "7"]
    assert all(button.custom_id and len(button.custom_id) <= 100 for button in buttons(board))
    assert all(label and len(label) <= 80 for label in labels)
    action_rows = []
    for component in board.get("components") or []:
        _collect_button_rows(component, action_rows)
    assert action_rows == [4, 3], action_rows
    assert sum(action_rows) <= 5 or max(action_rows) <= 5

    actor = _actor(harness, thread.id, humans)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    seats = await harness.player_seats(int(row["id"]))
    await _drop(harness, actor, thread.id, 0)
    updated = text(_board(harness, thread.id))
    played = _rows(updated)
    assert played[0] == [EMPTY] * 7
    color = RED if seats[actor.id] == 0 else YELLOW
    assert played[5][0] == color, played
    assert played[5][1:] == [EMPTY] * 6
    await _drop(harness, _other(humans, actor), thread.id, 6)
    played = _rows(text(_board(harness, thread.id)))
    other_color = YELLOW if color == RED else RED
    assert played[5][6] == other_color
    assert _gravity(_live_board(harness, thread.id))
    assert harness.alice.dms() == []
    assert harness.bob.dms() == []


def _collect_button_rows(component: dict, found: list[int]) -> None:
    children = component.get("components") or []
    if component.get("type") == 1 and children and all(
        child.get("type") == 2 for child in children
    ):
        found.append(len(children))
    for child in children:
        if isinstance(child, dict):
            _collect_button_rows(child, found)


async def test_double_click_out_of_turn_forged_and_stale(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "connect_four", creator=harness.alice, joiners=[harness.bob]
    )
    humans = [harness.alice, harness.bob]
    actor = _actor(harness, thread.id, humans)
    other = _other(humans, actor)
    board = _board(harness, thread.id)
    column = next(button for button in buttons(board) if button.source == "col_0")
    assert column.custom_id
    denied = await other.click(board, source="col_0")
    assert harness.shows(denied.text(), "common.cannot_act"), denied.text()
    spectator = await harness.carol.click(board, source="col_1")
    assert harness.shows(spectator.text(), "errors.not_a_player") or harness.shows(
        spectator.text(), "common.cannot_act"
    ), spectator.text()
    first, second = await asyncio.gather(
        actor.click_custom_id(board, column.custom_id),
        actor.click_custom_id(board, column.custom_id),
    )
    combined = first.text() + "\n" + second.text()
    assert harness.shows(combined, "common.cannot_act"), combined
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    drops = [
        move
        for move in await harness.moves(int(row["id"]))
        if move["source"] == "col_0"
    ]
    assert len(drops) == 1
    assert sum(value is not None for value in _live_board(harness, thread.id)) == 1

    forged = harness.signed_custom_id("g_move:", thread.id, "col_7")
    negative = harness.signed_custom_id("g_move:", thread.id, "col_-1")
    blank = harness.signed_custom_id("g_move:", thread.id, "col_")
    current = _actor(harness, thread.id, humans)
    board = _board(harness, thread.id)
    for custom_id in (forged, negative, blank):
        rejected = await current.click_custom_id(board, custom_id)
        assert harness.shows(rejected.text(), "errors.invalid_action"), rejected.text()
    signed = harness.signed_custom_id("g_move:", thread.id, "col_2")
    flipped = signed[:-1] + ("A" if not signed.endswith("A") else "B")
    expired = await current.click_custom_id(board, flipped)
    assert harness.shows(expired.text(), "common.button_expired"), expired.text()
    fresh = await harness.match_row(thread_id=thread.id)
    assert fresh is not None and fresh["status"] == "live"
    assert sum(value is not None for value in _live_board(harness, thread.id)) == 1

    stale = next(
        button.custom_id
        for button in buttons(_board(harness, thread.id))
        if button.source == "col_3" and button.custom_id
    )
    await _drop(harness, current, thread.id, 1)
    waited = _actor(harness, thread.id, humans)
    assert waited.id != current.id
    late = await current.click_custom_id(_board(harness, thread.id), stale)
    assert harness.shows(late.text(), "common.cannot_act"), late.text()
    assert sum(value == 0 or value == 1 for value in _live_board(harness, thread.id)) == 2


async def test_full_column_directions_draw_and_stats(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "connect_four", creator=harness.alice, joiners=[harness.bob]
    )
    humans = [harness.alice, harness.bob]
    for _ in range(6):
        await _drop(harness, _actor(harness, thread.id, humans), thread.id, 0)
    board = _board(harness, thread.id)
    blocked = next(button for button in buttons(board) if button.source == "col_0")
    assert blocked.disabled
    actor = _actor(harness, thread.id, humans)
    rejected = await actor.click(board, source="col_0", allow_disabled=True)
    assert harness.shows(rejected.text(), "errors.invalid_action"), rejected.text()
    heights = [0] * 7
    board_state = _live_board(harness, thread.id)
    for index, value in enumerate(board_state):
        if value is not None:
            heights[index % 7] += 1
    assert heights[0] == 6
    assert _gravity(board_state)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    await forfeit(actor, thread.id)
    await harness.wait_status(int(row["id"]), "abandoned")

    cases = (
        ("vertical", (0, 1, 0, 1, 0, 1, 0), True),
        ("horizontal", (6, 0, 6, 1, 6, 2, 5, 3), False),
        ("diag_up", (0, 1, 1, 2, 6, 2, 2, 3, 6, 3, 6, 3, 3), True),
        ("diag_down", (3, 2, 2, 1, 6, 1, 1, 0, 6, 0, 6, 0, 0), True),
        ("corner", (6, 5, 5, 4, 0, 4, 4, 3, 0, 3, 0, 3, 3), True),
    )
    for name, columns, first_wins in cases:
        match = await start_match(
            harness, "connect_four", creator=harness.alice, joiners=[harness.bob]
        )
        first = await _play(harness, match.id, columns)
        stored = await harness.match_row(thread_id=match.id)
        assert stored is not None
        finished = await harness.wait_status(int(stored["id"]), "completed")
        results = await harness.player_results(int(finished["id"]))
        winner = first if first_wins else _other(humans, first)
        loser = _other(humans, winner)
        assert results[winner.id] == "win", (name, results)
        assert results[loser.id] == "loss", (name, results)
        assert "won" in all_public_text(harness, match.id).lower()
        assert harness.alice.dms() == []
        assert harness.bob.dms() == []

    match = await start_match(
        harness, "connect_four", creator=harness.alice, joiners=[harness.bob]
    )
    await _play(harness, match.id, _DRAW)
    stored = await harness.match_row(thread_id=match.id)
    assert stored is not None
    finished = await harness.wait_status(int(stored["id"]), "completed")
    results = await harness.player_results(int(finished["id"]))
    assert results[harness.alice.id] == "draw"
    assert results[harness.bob.id] == "draw"
    assert "draw" in all_public_text(harness, match.id).lower()
    stats = await harness.db.fetch(
        "SELECT user_id, wins, losses, draws, played FROM user_game_stats "
        "WHERE game_key = 'connect_four'"
    )
    by_user = {int(item["user_id"]): item for item in stats}
    for human in humans:
        # Full-column forfeit, five connects, and the draw.
        assert int(by_user[human.id]["played"]) == 7
        assert int(by_user[human.id]["draws"]) == 1
    assert int(by_user[harness.alice.id]["wins"]) + int(
        by_user[harness.bob.id]["wins"]
    ) == 6


async def test_forfeit_either_seat_rematch_and_replay(harness: BotHarness) -> None:
    humans = [harness.alice, harness.bob]
    for _ in range(2):
        thread = await start_match(
            harness, "connect_four", creator=harness.alice, joiners=[harness.bob]
        )
        actor = _actor(harness, thread.id, humans)
        other = _other(humans, actor)
        # First match: the seat to move forfeits. Second: the seat waiting forfeits.
        forfeiter = actor if _ == 0 else other
        winner = _other(humans, forfeiter)
        blob = await forfeit(forfeiter, thread.id)
        assert harness.shows(blob, "match.forfeited"), blob
        row = await harness.match_row(thread_id=thread.id)
        assert row is not None
        finished = await harness.wait_status(int(row["id"]), "abandoned")
        results = await harness.player_results(int(finished["id"]))
        assert results[forfeiter.id] == "loss"
        assert results[winner.id] == "win"
        public = all_public_text(harness, thread.id)
        won_lines = [line for line in public.splitlines() if "won" in line.lower()]
        assert won_lines, public
        assert any(winner.mention in line for line in won_lines), public

    thread = await start_match(
        harness, "connect_four", creator=harness.alice, joiners=[harness.bob]
    )
    both = await asyncio.gather(
        forfeit(harness.alice, thread.id),
        forfeit(harness.bob, thread.id),
        return_exceptions=True,
    )
    assert any(not isinstance(item, Exception) for item in both)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await harness.wait_status(int(row["id"]), "abandoned", timeout=10)
    results = await harness.player_results(int(finished["id"]))
    assert sorted(results.values()) == ["loss", "win"], results

    thread = await start_match(
        harness, "connect_four", creator=harness.alice, joiners=[harness.bob]
    )
    await _play(harness, thread.id, (0, 1, 0, 1, 0, 1, 0))
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await harness.wait_status(int(row["id"]), "completed")
    rematch = find_live_rematch(harness)
    await harness.alice.click(rematch, source="vote")
    rematch = harness.discord.get_message(int(rematch["id"])) or rematch
    await harness.bob.click(rematch, source="vote")
    await harness.wait_for(
        lambda: any(
            button.source == "ready"
            for message in harness.discord.messages_in(harness.games_channel_id)
            for button in buttons(message)
            if not button.disabled
        ),
        timeout=8,
        message="rematch lobby was not posted",
    )
    lobby = find_lobby(harness, source="ready")
    before = {
        channel.id
        for channel in harness.discord.channels.values()
        if channel.parent_id == harness.games_channel_id
    }
    await harness.alice.click(lobby, source="ready")
    lobby = harness.discord.get_message(int(lobby["id"])) or lobby
    await harness.bob.click(lobby, source="ready")
    await harness.wait_for(
        lambda: any(
            channel.id not in before and channel.parent_id == harness.games_channel_id
            for channel in harness.discord.channels.values()
        ),
        timeout=15,
        message="rematch thread was not created",
    )
    nxt = harness.discord.newest_thread(harness.games_channel_id)
    assert nxt is not None and nxt.id not in before
    rows = _rows(text(_board(harness, nxt.id)))
    assert len(rows) == 6
    assert all(cell == EMPTY for row_cells in rows for cell in row_cells)
    await _drop(harness, _actor(harness, nxt.id, humans), nxt.id, 3)
    assert sum(value is not None for value in _live_board(harness, nxt.id)) == 1

    opened = await harness.alice.slash(
        "strife",
        subcommand="replay",
        match=finished["code"],
        channel=harness.games_channel_id,
    )
    payloads = [
        item
        for item in (opened.message, *opened.followups, *harness.alice.ephemerals())
        if item
    ]
    view = payloads[-1]
    seen: list[str] = []
    for _ in range(10):
        current = harness.discord.get_message(int(view["id"])) or view
        blob = text(current)
        seen.append(blob)
        enabled = [
            button
            for button in buttons(current)
            if (button.source or "").startswith("col_") and not button.disabled
        ]
        assert enabled == []
        nxt_button = next(
            (
                button
                for button in buttons(current)
                if button.source == "next" and not button.disabled
            ),
            None,
        )
        if nxt_button is None:
            break
        await harness.alice.click(current, source="next")
        view = current
    joined = "\n".join(seen).lower()
    assert "won" in joined
    assert "move" in joined or "final" in joined
    assert harness.alice.dms() == []


async def test_lobby_counts_and_a_leave_does_not_crash(harness: BotHarness) -> None:
    await harness.alice.slash(
        "play", game="connect_four", channel=harness.games_channel_id
    )
    lobby = find_lobby(harness, source="join")
    assert "ready" not in {button.source for button in buttons(lobby)}
    alone = await harness.alice.slash(
        "strife", subcommand="lobby ready", channel=harness.games_channel_id
    )
    assert harness.shows(alone.text(), "errors.need_players"), alone.text()
    assert harness.discord.newest_thread(harness.games_channel_id) is None
    await harness.bob.click(lobby, source="join")
    lobby = harness.discord.get_message(int(lobby["id"])) or lobby
    assert "join" not in {button.source for button in buttons(lobby)}
    full = await harness.carol.slash(
        "strife",
        subcommand="lobby join",
        creator=str(harness.alice.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(full.text(), "errors.lobby_full"), full.text()

    await harness.alice.click(lobby, source="ready")
    lobby = harness.discord.get_message(int(lobby["id"])) or lobby
    await harness.bob.click(lobby, source="ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        timeout=15,
        message="full lobby did not start",
    )
    thread = harness.discord.newest_thread(harness.games_channel_id)
    assert thread is not None
    actor = _actor(harness, thread.id, [harness.alice, harness.bob])
    leaver = _other([harness.alice, harness.bob], actor)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    await _drop(harness, actor, thread.id, 2)
    assert sum(value is not None for value in _live_board(harness, thread.id)) == 1
    assert _gravity(_live_board(harness, thread.id))
    # Leaving the server forfeits the seat; with two players that ends the match.
    harness.discord.member_leave(harness.guild_id, leaver.id)
    finished = await harness.wait_status(row, "abandoned")
    results = await harness.player_results(int(finished["id"]))
    assert results == {leaver.id: "loss", actor.id: "win"}, results
    await assert_released(harness, harness.alice, harness.bob)
    assert _session(harness, thread.id) is None


async def test_medium_bot_blocks_a_vertical_threat(harness: BotHarness) -> None:
    await harness.alice.slash(
        "play", game="connect_four", channel=harness.games_channel_id
    )
    lobby = find_lobby(harness, source="join")
    added = await harness.alice.slash(
        "strife", "bot add", difficulty="medium", number=1
    )
    assert harness.shows(added.text(), "lobby.bot_added"), added.text()
    lobby = harness.discord.get_message(int(lobby["id"])) or lobby
    await harness.alice.click(lobby, source="ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        timeout=15,
        message="medium bot match did not start",
    )
    thread = harness.discord.newest_thread(harness.games_channel_id)
    assert thread is not None
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    alice_seat = (await harness.player_seats(match_id))[harness.alice.id]

    async def _alice_to_move() -> bool:
        return f"{harness.alice.mention} to act" in all_public_text(harness, thread.id)

    async def _move_count() -> int:
        return sum(
            1
            for move in await harness.moves(match_id)
            if str(move["source"]).startswith("col_")
        )

    opening = [
        move
        for move in await harness.moves(match_id)
        if str(move["source"]).startswith("col_")
    ]
    if opening:
        human_opened = int(opening[0]["actor_seat"]) == alice_seat
    else:
        human_opened = f"{harness.alice.mention} to act" in text(
            _board(harness, thread.id)
        )
    if not human_opened:
        await harness.wait_for(
            _alice_to_move, timeout=10, message="bot did not open"
        )
    # Human stacks column 0. If she moved first, the bot has no win of its
    # own when the third disc lands and must block. If the bot opened in the
    # center, that stack is a win on the same turn and must be taken.
    for _ in range(3):
        before = await _move_count()
        await _drop(harness, harness.alice, thread.id, 0)
        await harness.wait_for(
            lambda before=before: _moves_at_least(harness, match_id, before + 2),
            timeout=10,
            message="medium bot did not answer",
        )
    finished = await harness.match_row(match_id=match_id)
    assert finished is not None
    if human_opened:
        assert finished["status"] == "live", all_public_text(harness, thread.id)[-800:]
        state = _live_board(harness, thread.id)
        stack = [
            state[row * 7]
            for row in range(5, -1, -1)
            if state[row * 7] is not None
        ]
        assert stack[:3] == [alice_seat, alice_seat, alice_seat], stack
        assert len(stack) == 4 and stack[3] != alice_seat
        assert _gravity(state)
    else:
        done = await harness.wait_status(match_id, "completed", timeout=5)
        results = await harness.player_results(int(done["id"]))
        assert results[harness.alice.id] == "loss"
        public = all_public_text(harness, thread.id)
        assert "won" in public.lower()


async def _moves_at_least(harness: BotHarness, match_id: int, count: int) -> bool:
    moves = await harness.moves(match_id)
    return (
        sum(1 for move in moves if str(move["source"]).startswith("col_")) >= count
    )


async def test_timeout_skip_does_not_hand_out_the_win(boot) -> None:
    harness = await boot(
        defaults={
            "turn_timeout_seconds": 3,
            "turn_warning_seconds": 1,
            "play_hang_seconds": 20,
            "turn_timeout_consequence": "skip",
        },
        games={
            "connect_four": {
                "turn_timeout_seconds": 3,
                "turn_timeout_consequence": "skip",
            }
        },
    )
    thread = await start_match(
        harness, "connect_four", creator=harness.alice, joiners=[harness.bob]
    )
    humans = [harness.alice, harness.bob]
    first = _actor(harness, thread.id, humans)
    second = _other(humans, first)
    for index, col in enumerate((0, 6, 1, 6, 2)):
        await _drop(harness, first if index % 2 == 0 else second, thread.id, col)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    before = [
        move
        for move in await harness.moves(match_id)
        if str(move["source"]).startswith("col_")
    ]
    assert len(before) == 5

    async def _skipped() -> bool:
        return any(move["source"] == "timeout" for move in await harness.moves(match_id))

    await harness.wait_for(_skipped, timeout=12, message="skip timeout never logged")
    await harness.wait_for(
        lambda: _actor(harness, thread.id, humans).id == second.id,
        timeout=5,
        message="skip did not give the turn to the opponent",
    )
    after = [
        move
        for move in await harness.moves(match_id)
        if str(move["source"]).startswith("col_")
    ]
    assert len(after) == 5
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    assert not _four(_live_board(harness, thread.id), 0)
    assert not _four(_live_board(harness, thread.id), 1)
    board = await wait_source(harness, thread.id, "col_3")
    actor = _actor(harness, thread.id, humans)
    assert actor.id == second.id
    await actor.click(board, source="col_4")
    assert any(
        move["source"] == "col_4" for move in await harness.moves(match_id)
    )


def _four(board: list, seat: int) -> bool:
    cells = {(index // 7, index % 7) for index, value in enumerate(board) if value == seat}
    for row, col in cells:
        for d_row, d_col in ((0, 1), (1, 0), (1, 1), (1, -1)):
            if all(
                (row + d_row * step, col + d_col * step) in cells for step in range(4)
            ):
                return True
    return False


async def test_default_timeout_takeover_keeps_a_legal_board(boot) -> None:
    harness = await boot(
        defaults={
            "turn_timeout_seconds": 2,
            "turn_warning_seconds": 1,
            "play_hang_seconds": 25,
        },
        games={"connect_four": {"turn_timeout_seconds": 2}},
    )
    thread = await start_match(
        harness, "connect_four", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])

    async def _took_over() -> bool:
        return any(
            move["source"] == "bot_takeover" for move in await harness.moves(match_id)
        )

    await harness.wait_for(_took_over, timeout=12, message="bot takeover never logged")
    await harness.wait_for(
        lambda: _pending_disc(harness, match_id),
        timeout=10,
        message="takeover bot never dropped a disc",
    )
    board = _live_board(harness, thread.id)
    assert _gravity(board)
    assert sum(value is not None for value in board) >= 1
    assert not (_four(board, 0) and _four(board, 1))
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"


async def _pending_disc(harness: BotHarness, match_id: int) -> bool:
    return any(
        str(move["source"]).startswith("col_") for move in await harness.moves(match_id)
    )
