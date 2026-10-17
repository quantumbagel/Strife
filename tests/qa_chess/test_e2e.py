"""Chess bugs exercised through the fake Discord harness."""

from __future__ import annotations

import asyncpg
import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import open_settings, open_settings_tab, start_match
from tests.harness.render import (
    all_public_text,
    buttons,
    describe,
    find_message,
    refresh_message,
    selects,
    text,
    walk_components,
)
from tests.harness.users import FakeUser

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(120)]

_ITALIAN = ("e4", "e5", "Nf3", "Nc6", "Bc4", "Bc5")
_KNIGHT_DANCE_BEFORE_REPEAT = ("Nf3", "Nf6", "Ng1", "Ng8", "Nf3", "Nf6", "Ng1")
_FOOLS = ("f3", "e5", "g4", "Qh4")


async def _chess_move(user: FakeUser, thread_id: int, notation: str):
    return await user.slash("chess", "move", channel=thread_id, move=notation)


async def _play(
    harness: BotHarness,
    thread_id: int,
    sans: tuple[str, ...],
    *,
    white: FakeUser,
    black: FakeUser,
) -> None:
    actors = (white, black)
    for i, san in enumerate(sans):
        await _chess_move(actors[i % 2], thread_id, san)


def _board_names(message: dict) -> list[str]:
    return [str(att.get("filename") or "") for att in (message.get("attachments") or [])]


async def _rewind_live_clocks(db_url: str, _config_dir, _plugins_dir) -> None:
    conn = await asyncpg.connect(db_url)
    try:
        await conn.execute(
            """
            UPDATE matches
            SET started_at = started_at - interval '2 hours'
            WHERE status = 'live'
            """
        )
        await conn.execute(
            """
            UPDATE moves
            SET created_at = created_at - interval '2 hours'
            WHERE match_id IN (SELECT id FROM matches WHERE status = 'live')
            """
        )
    finally:
        await conn.close()


async def test_lowercase_bishop_slash_does_not_push_the_b_pawn(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"color": "white"},
    )
    await _play(harness, thread.id, _ITALIAN, white=harness.alice, black=harness.bob)
    await _chess_move(harness.alice, thread.id, "bb3")
    await harness.settle()
    # Bb5 is still legal from c4 if the pawn moved, and illegal once the bishop left c4.
    off_turn = await _chess_move(harness.bob, thread.id, "a6")
    assert harness.t("common.cannot_act") not in off_turn.text(), off_turn.text()
    await _chess_move(harness.alice, thread.id, "Bb5")
    await harness.wait_for(
        lambda: "illegal" in all_public_text(harness, thread.id).lower(),
        timeout=8.0,
        message="Bb5 was legal, so bb3 pushed the b-pawn and left the bishop on c4",
    )


async def test_threefold_waits_for_the_repeating_move(harness: BotHarness) -> None:
    thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"color": "white"},
    )
    await _play(
        harness,
        thread.id,
        _KNIGHT_DANCE_BEFORE_REPEAT,
        white=harness.alice,
        black=harness.bob,
    )

    async def _settled() -> bool:
        row = await harness.match_row(thread_id=thread.id)
        if row is not None and row["status"] != "live":
            return True
        blob = all_public_text(harness, thread.id)
        return f"({harness.bob.mention}) to act" in blob

    await harness.wait_for(_settled, timeout=10.0, message="threefold position never settled")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live", row["outcome"] if row else None
    await _chess_move(harness.bob, thread.id, "Nc6")
    await harness.settle()
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live", row["outcome"] if row else None


async def test_checkmate_board_and_replay_show_the_final_position(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"color": "white"},
    )
    await _play(harness, thread.id, _FOOLS, white=harness.alice, black=harness.bob)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await harness.wait_status(int(row["id"]), "completed")
    board = harness.discord.get_message(int(finished["board_message_id"]))
    assert board is not None
    names = _board_names(board)
    assert "board_4.png" in names, (names, text(board)[:500])
    assert "to act" not in text(board).lower(), text(board)[:500]

    replay = await harness.alice.slash(
        "strife", subcommand="replay", match=finished["code"]
    )
    view = replay.view()
    await harness.alice.click(view, source="last")
    view = refresh_message(harness, view)
    stored = harness.discord.messages[int(view["id"])]
    assert "board_4.png" in stored.attachment_filenames, stored.attachment_filenames


async def test_huge_illegal_move_does_not_abandon_the_match(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"color": "white"},
    )
    await _chess_move(harness.alice, thread.id, "A" * 4500)

    async def _settled() -> bool:
        row = await harness.match_row(thread_id=thread.id)
        if row is not None and row["status"] != "live":
            return True
        return "illegal" in all_public_text(harness, thread.id).lower()

    await harness.wait_for(
        _settled, timeout=10.0, message="long illegal move never resolved"
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live", (
        row["status"] if row else None,
        all_public_text(harness, thread.id)[-1500:],
    )
    await _chess_move(harness.alice, thread.id, "e4")
    await harness.settle()
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live", row["outcome"] if row else None


async def _set_clock_minutes(creator: FakeUser, lobby: dict, minutes: int) -> None:
    view = await open_settings(creator, lobby)
    view = await open_settings_tab(creator, view, "rules")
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


async def _start_clocked(harness: BotHarness):
    await harness.alice.slash("play", game="chess", channel=harness.games_channel_id)
    lobby = find_message(
        harness.discord.messages_in(harness.games_channel_id), source="join"
    )
    await harness.bob.click(lobby, source="join")
    lobby = harness.discord.get_message(int(lobby["id"]))
    assert lobby is not None
    await _set_clock_minutes(harness.alice, lobby, 1)
    view = await open_settings(harness.alice, lobby)
    view = await open_settings_tab(harness.alice, view, "rules")
    for sel in selects(view):
        if sel.disabled or not sel.options:
            continue
        for _label, value in sel.options:
            if value == "white":
                await harness.alice.select(view, [value], custom_id=sel.custom_id)
                break
    lobby = harness.discord.get_message(int(lobby["id"])) or lobby
    await harness.alice.click(lobby, source="ready")
    lobby = harness.discord.get_message(int(lobby["id"])) or lobby
    await harness.bob.click(lobby, source="ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="clocked chess thread missing",
    )
    thread = harness.discord.newest_thread(harness.games_channel_id)
    assert thread is not None
    return thread


async def test_clock_resume_does_not_charge_downtime(harness: BotHarness) -> None:
    thread = await _start_clocked(harness)
    await _chess_move(harness.alice, thread.id, "e4")
    await harness.settle()
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    assert int(row["settings"]["clock_minutes"]) == 1, row["settings"]

    await harness.restart(before_boot=_rewind_live_clocks)
    await harness.wait_for(
        lambda: harness.shows(
            all_public_text(harness, thread.id), "match.session_resumed"
        ),
        timeout=10.0,
        message="clocked chess never resumed",
    )
    resumed = await harness.match_row(thread_id=thread.id)
    assert resumed is not None and resumed["status"] == "live", resumed["outcome"]

    await _chess_move(harness.bob, thread.id, "e5")
    await _chess_move(harness.alice, thread.id, "Nf3")

    async def _ended() -> bool:
        current = await harness.match_row(thread_id=thread.id)
        return current is not None and current["status"] != "live"

    try:
        await harness.wait_for(_ended, timeout=5.0, message="still live")
    except AssertionError:
        pass
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    session = harness.bot.sessions.get_game(thread.id)
    game = getattr(session, "game", None)
    black_clock = None
    if game is not None and game.time_control_active:
        black_clock = game.clocks[1 - game.white_seat]
    assert row["status"] == "live" and black_clock is not None and black_clock > 30, (
        row["status"],
        None if row["outcome"] is None else row["outcome"],
        None if game is None else [round(c, 1) for c in game.clocks],
        None if game is None else game.white_seat,
    )


async def test_lowercase_castling_slash_is_accepted(harness: BotHarness) -> None:
    thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"color": "white"},
    )
    await _play(harness, thread.id, _ITALIAN, white=harness.alice, black=harness.bob)
    await _chess_move(harness.alice, thread.id, "o-o")
    await harness.settle()
    blob = all_public_text(harness, thread.id)
    assert "illegal" not in blob.lower(), blob[-800:]
    assert f"({harness.bob.mention}) to act" in blob, blob[-800:]


async def test_spectator_and_double_submit_are_rejected(harness: BotHarness) -> None:
    thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"color": "white"},
    )
    spectator = await _chess_move(harness.carol, thread.id, "e4")
    assert harness.t("errors.not_a_player") in spectator.text()
    await _chess_move(harness.alice, thread.id, "e4")
    await harness.settle()
    again = await _chess_move(harness.alice, thread.id, "e4")
    assert harness.t("common.cannot_act") in again.text()
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
