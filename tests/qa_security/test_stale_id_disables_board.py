"""A custom_id for a dead resource must not disable some other live message."""

from __future__ import annotations

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import create_lobby, open_settings, start_match
from tests.harness.render import buttons, text
from tests.harness.users import FakeUser
from tests.qa_security.helpers import (
    board_with_tiles,
    button_by_source,
    enabled_sources,
    message_with_source,
)

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(180)]

_WIN = ((0, 0), (1, 0), (1, 1), (2, 0), (2, 2))


async def _play_win(harness: BotHarness, thread_id: int, players: tuple[FakeUser, FakeUser]):
    board = board_with_tiles(harness, thread_id)
    for i, (col, row) in enumerate(_WIN):
        source = f"tile_{col}{row}"
        tile = button_by_source(board, source)
        await players[i % 2].click(board, custom_id=tile.custom_id)
        updated = harness.discord.get_message(int(board["id"]))
        assert updated is not None
        board = updated
    row = await harness.match_row(thread_id=thread_id)
    assert row is not None

    async def _done() -> bool:
        current = await harness.match_row(match_id=int(row["id"]))
        return current is not None and current["status"] == "completed"

    await harness.wait_for(_done, timeout=15.0, message="tic-tac-toe did not complete")
    await harness.wait_for(
        lambda: harness.bot.sessions.get_game(thread_id) is None,
        timeout=10.0,
        message="finished session was not unregistered",
    )
    return board


async def test_dead_game_custom_id_does_not_disable_a_live_board(
    harness: BotHarness,
) -> None:
    old = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    opening = board_with_tiles(harness, old.id)
    dead_id = button_by_source(opening, "tile_22").custom_id
    assert dead_id
    await _play_win(harness, old.id, (harness.alice, harness.bob))
    assert harness.bot.sessions.get_game(old.id) is None

    # Clicking the dead id on its own message reports the game ended.
    own = await harness.alice.click_custom_id(opening, dead_id)
    assert harness.shows(own.text(), "common.game_ended"), own.text()

    live = await start_match(
        harness, "tictactoe", creator=harness.carol, joiners=[harness.dave]
    )
    board = board_with_tiles(harness, live.id)
    before = enabled_sources(board, "tile_")
    assert before, text(board)
    row = await harness.match_row(thread_id=live.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])
    moves_before = len(await harness.moves(match_id))

    # Spectator attaches a finished match's signed id to the live board.
    forged = await harness.eve.click_custom_id(board, dead_id)
    assert harness.shows(forged.text(), "common.game_ended"), forged.text()
    still = await harness.match_row(match_id=match_id)
    updated = harness.discord.get_message(int(board["id"]))
    assert updated is not None
    after = enabled_sources(updated, "tile_")
    assert still is not None and still["status"] == "live" and after, (
        f"status={None if still is None else still['status']} enabled={after} "
        f"buttons={[(b.source, b.disabled) for b in buttons(updated)]}"
    )
    assert len(await harness.moves(match_id)) == moves_before

    # The current player can still move with the live button.
    nxt = button_by_source(updated, before[0])
    await harness.carol.click(updated, custom_id=nxt.custom_id)
    assert len(await harness.moves(match_id)) == moves_before + 1


async def test_forfeit_custom_id_does_not_disable_another_match(
    harness: BotHarness,
) -> None:
    alice_game = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    victim = await start_match(
        harness, "tictactoe", creator=harness.carol, joiners=[harness.dave]
    )
    victim_board = board_with_tiles(harness, victim.id)
    before = enabled_sources(victim_board, "tile_")
    assert before
    victim_row = await harness.match_row(thread_id=victim.id)
    assert victim_row is not None
    victim_id = int(victim_row["id"])

    blocked = await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    feedback = blocked.view()
    forfeit = button_by_source(feedback, "forfeit")
    assert forfeit.custom_id

    # Alice's forfeit id, attached to Carol's live board.
    await harness.alice.click_custom_id(victim_board, forfeit.custom_id)
    updated = harness.discord.get_message(int(victim_board["id"]))
    assert updated is not None
    after = enabled_sources(updated, "tile_")
    assert after, (
        "forfeit custom_id disabled another match's board: "
        f"{[(b.source, b.disabled) for b in buttons(updated)]}"
    )
    still = await harness.match_row(match_id=victim_id)
    assert still is not None and still["status"] == "live"
    # The signed forfeit may end Alice's own match. It must not end Carol's.
    alice_row = await harness.match_row(thread_id=alice_game.id)
    assert alice_row is not None
    assert victim_id != int(alice_row["id"])


async def test_dead_lobby_custom_id_does_not_disable_a_live_board(
    harness: BotHarness,
) -> None:
    lobby = await create_lobby(harness, harness.alice, "tictactoe")
    join = button_by_source(lobby, "join")
    assert join.custom_id
    settings = await open_settings(harness.alice, lobby)
    end = button_by_source(settings, "end")
    prompt = await harness.alice.click(settings, custom_id=end.custom_id)
    assert harness.shows(prompt.text(), "lobby.confirm_end_title")
    assert harness.bot.sessions.location_of(harness.alice.id) is not None
    confirm = button_by_source(prompt.view(), "confirm_end")
    await harness.alice.click(prompt.view(), custom_id=confirm.custom_id)
    await harness.wait_for(
        lambda: harness.bot.sessions.location_of(harness.alice.id) is None,
        timeout=10.0,
        message="lobby did not close",
    )

    live = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = board_with_tiles(harness, live.id)
    before = enabled_sources(board, "tile_")
    assert before
    forged = await harness.carol.click_custom_id(board, join.custom_id)
    updated = harness.discord.get_message(int(board["id"]))
    assert updated is not None
    after = enabled_sources(updated, "tile_")
    assert after, (
        "dead lobby custom_id disabled the live board: "
        f"reply={forged.text()!r} "
        f"buttons={[(b.source, b.disabled) for b in buttons(updated)]}"
    )
    row = await harness.match_row(thread_id=live.id)
    assert row is not None and row["status"] == "live"
    # The closed lobby message is a different message; this only records that
    # we targeted the live board. message_with_source keeps the helper used.
    assert message_with_source(harness.discord.messages_in(live.id), "tile_00")
