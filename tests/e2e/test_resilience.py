"""Failure and recovery: Discord/DB faults, resume edges, shutdown, router, handlers."""

from __future__ import annotations

import asyncio
import hashlib
import shutil
from pathlib import Path
from typing import Any

import pytest

from strife.routing import prefixes as P
from tests.harness.bot import BotHarness, configure_games
from tests.harness.driver import (
    click_tile,
    is_finished_status,
    live_game,
    occupancy,
    start_match,
    wait_source,
)
from tests.harness.fake_discord import InteractionResult
from tests.harness.render import (
    all_public_text,
    buttons,
    find_board,
    find_live_rematch,
    find_message,
    refresh_message,
    text,
    tile_button,
)
from tests.harness.users import FakeUser

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

_REPO = Path(__file__).resolve().parents[2]
_TEMPLATE = _REPO / "templates" / "game-plugin"
_SIGNING_KEY = hashlib.sha256(b"test-signing-key-not-a-secret").digest()
_WIN = ((0, 0), (1, 0), (1, 1), (2, 0), (2, 2))
_MAC_BYTES = 16


def _install_template(dest: Path) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(_TEMPLATE, dest)


def _visible(user: FakeUser, result: InteractionResult | None = None) -> str:
    payloads: list[dict[str, Any]] = []
    if result is not None:
        payloads.extend(p for p in (result.message, *result.followups) if p)
    payloads.extend(user.ephemerals()[-6:])
    return "\n".join(text(p) for p in payloads if p)


def _mark_deleted_while_down(harness: BotHarness, message_id: int | None) -> None:
    if message_id is None:
        return
    stored = harness.discord.messages.get(int(message_id))
    if stored is not None:
        stored.deleted = True


async def _finish_ttt(harness: BotHarness, thread_id: int) -> Any:
    board = find_board(harness, thread_id, source_prefix="tile_", count=9)
    actors = (harness.alice, harness.bob)
    for i, (col, row) in enumerate(_WIN):
        current = harness.discord.get_message(int(board["id"]))
        if current is None:
            current = find_board(harness, thread_id, source_prefix="tile_", count=9)
        board = await click_tile(actors[i % 2], current, col, row)
    row = await harness.match_row(thread_id=thread_id)
    assert row is not None
    match_id = int(row["id"])

    async def _done() -> bool:
        live = await harness.match_row(match_id=match_id)
        return live is not None and live["status"] != "live"

    await harness.wait_for(_done, timeout=8.0, message="tictactoe never left live")
    return await harness.match_row(match_id=match_id)


async def test_board_edit_404_reposts_board(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    board_id = int(board["id"])
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])

    harness.discord.fail_next(
        "PATCH", "/channels/{channel_id}/messages/{message_id}", status=404
    )
    await click_tile(harness.alice, board, 0, 0)

    async def _reposted() -> bool:
        if not any(m["source"] == "tile_00" for m in await harness.moves(match_id)):
            return False
        try:
            replacement = find_board(harness, thread.id, source_prefix="tile_", count=9)
        except AssertionError:
            return False
        return int(replacement["id"]) != board_id

    await harness.wait_for(
        _reposted,
        timeout=8.0,
        message="replacement board never appeared after edit 404",
    )
    replacement = find_board(harness, thread.id, source_prefix="tile_", count=9)
    assert int(replacement["id"]) != board_id
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    assert tile_button(replacement, 0, 0).disabled


async def test_thread_send_500_and_403_keep_match_live(boot) -> None:
    turn_timeout = 4
    turn_warning = 2
    wait_budget = turn_timeout + 8.0
    harness = await boot(
        defaults={
            "turn_timeout_seconds": turn_timeout,
            "turn_warning_seconds": turn_warning,
        },
        games={"tictactoe": {"turn_timeout_seconds": turn_timeout}},
    )
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])
    harness.discord.fail_next("POST", "/channels/{channel_id}/messages", status=500)
    queued = len(harness.discord._fail_next)

    async def _consumed() -> bool:
        return len(harness.discord._fail_next) < queued

    await harness.wait_for(
        _consumed, timeout=wait_budget, message="500 thread send was never attempted"
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    board = await click_tile(harness.alice, board, 0, 0)
    assert any(m["source"] == "tile_00" for m in await harness.moves(match_id))

    harness.discord.fail_next("POST", "/channels/{channel_id}/messages", status=403)
    queued = len(harness.discord._fail_next)
    await harness.wait_for(
        lambda: len(harness.discord._fail_next) < queued,
        timeout=wait_budget,
        message="403 thread send was never attempted",
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    board = await click_tile(harness.bob, board, 1, 0)
    assert any(m["source"] == "tile_10" for m in await harness.moves(match_id))


async def test_expired_interaction_callback_does_not_apply_move(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    tile = tile_button(board, 0, 0)
    assert tile.custom_id
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])

    harness.discord.fail_next(
        "POST",
        "/interactions/{webhook_id}/{webhook_token}/callback",
        status=404,
        code=10062,
        message="Unknown interaction",
    )
    await harness.alice.dispatch_component(board, tile.custom_id)
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    assert not any(m["source"] == "tile_00" for m in await harness.moves(match_id))
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    await click_tile(harness.alice, board, 0, 0)
    assert any(m["source"] == "tile_00" for m in await harness.moves(match_id))


async def test_db_disconnect_mid_move_retries_or_ends_cleanly(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])
    killed = await harness.terminate_bot_backends()
    assert killed >= 1, "bot pool had no connections to terminate"
    await click_tile(harness.alice, board, 0, 0)

    async def _recovered() -> bool:
        live = await harness.match_row(match_id=match_id)
        if live is None:
            return False
        if live["status"] != "live":
            return True
        return any(m["source"] == "tile_00" for m in await harness.moves(match_id))

    await harness.wait_for(
        _recovered,
        timeout=8.0,
        message="move writer neither persisted tile_00 nor ended the match",
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None
    blob = all_public_text(harness, thread.id)
    stayed_live = live["status"] == "live"
    if stayed_live:
        assert any(m["source"] == "tile_00" for m in await harness.moves(match_id))
        board = find_board(harness, thread.id, source_prefix="tile_", count=9)
        await click_tile(harness.bob, board, 1, 0)
        assert any(m["source"] == "tile_10" for m in await harness.moves(match_id))
    else:
        assert harness.shows(blob, "match.save_failed") or harness.shows(
            blob, "match.interrupted"
        )

        async def _free() -> bool:
            return occupancy(harness, harness.alice.id) is None

        await harness.wait_for(_free, message="alice still occupied after DB fault")
        await harness.alice.slash(
            "play", game="tictactoe", channel=harness.games_channel_id
        )
        find_message(
            harness.discord.messages_in(harness.games_channel_id),
            source="join",
        )

    await asyncio.wait_for(harness.restart(), timeout=20.0)
    if stayed_live:
        await harness.wait_for(
            lambda: harness.shows(
                all_public_text(harness, thread.id), "match.session_resumed"
            ),
            message="match did not resume after DB disconnect restart",
        )
        live = await harness.match_row(match_id=match_id)
        assert live is not None and live["status"] == "live"
        board = find_board(harness, thread.id, source_prefix="tile_", count=9)
        await click_tile(harness.alice, board, 1, 1)
        assert any(m["source"] == "tile_11" for m in await harness.moves(match_id))
    else:

        async def _free_after_restart() -> bool:
            return occupancy(harness, harness.alice.id) is None

        await harness.wait_for(
            _free_after_restart,
            message="alice still occupied after restart from DB fault",
        )


async def test_append_conflict_interrupts_and_releases_players(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    alice_seat = seats[harness.alice.id]
    stored = await harness.moves(match_id)
    next_index = max((int(m["turn_index"]) for m in stored), default=-1) + 1
    await harness.db.execute(
        """
        INSERT INTO moves (match_id, turn_index, actor_seat, source, arguments, kind)
        VALUES ($1, $2, $3, 'conflict', '{}'::jsonb, 'game')
        """,
        match_id,
        next_index,
        alice_seat,
    )
    await click_tile(harness.alice, board, 0, 0)

    async def _interrupted() -> bool:
        return harness.shows(all_public_text(harness, thread.id), "match.interrupted")

    await harness.wait_for(
        _interrupted, timeout=8.0, message="append conflict never posted interrupted"
    )

    async def _free() -> bool:
        return occupancy(harness, harness.alice.id) is None

    await harness.wait_for(_free, message="alice occupancy not released after conflict")
    assert occupancy(harness, harness.bob.id) is None
    assert any(m["source"] == "conflict" for m in await harness.moves(match_id))
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    find_message(
        harness.discord.messages_in(harness.games_channel_id),
        source="join",
    )


async def test_resume_disabled_game_still_playable(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    board = await click_tile(harness.alice, board, 0, 0)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])

    async def _disable(_url, config_dir: Path, _plugins: Path) -> None:
        configure_games(config_dir, games={"tictactoe": {"enabled": False}})

    await harness.restart(before_boot=_disable)
    await harness.wait_for(
        lambda: harness.shows(
            all_public_text(harness, thread.id), "match.session_resumed"
        ),
        message="disabled tictactoe never resumed",
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    await click_tile(harness.bob, board, 1, 0)
    assert any(m["source"] == "tile_10" for m in await harness.moves(match_id))
    refused = await harness.carol.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    assert harness.shows(refused.text(), "errors.game_disabled")


async def test_resume_uninstalled_plugin_abandons(boot) -> None:
    harness = await boot(
        plugins={"my_game": _install_template},
        games={"my_game": {"enabled": True}},
    )
    thread = await start_match(
        harness, "my_game", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])

    async def _uninstall(_url, _config, plugins_dir: Path) -> None:
        dest = plugins_dir / "my_game"
        if dest.exists():
            shutil.rmtree(dest)

    await harness.restart(before_boot=_uninstall)
    await harness.wait_for(
        lambda: harness.shows(all_public_text(harness, thread.id), "match.interrupted"),
        timeout=8.0,
        message="uninstalled plugin match was not interrupted",
    )
    abandoned = await harness.match_row(match_id=match_id)
    assert abandoned is not None and abandoned["status"] == "abandoned"
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    find_message(
        harness.discord.messages_in(harness.games_channel_id),
        source="join",
    )


async def test_resume_missing_messages_archived_thread_and_left_guild(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])
    board_id = int(row["board_message_id"] or board["id"])
    header_id = row["header_message_id"]
    thread_id = thread.id

    async def _while_down(_url, _config, _plugins) -> None:
        _mark_deleted_while_down(harness, board_id)
        _mark_deleted_while_down(harness, header_id)
        stored = harness.discord.channels.get(thread_id)
        if stored is not None:
            stored.archived = True
        harness.discord.member_leave(harness.guild_id, harness.bob.id)

    await harness.restart(before_boot=_while_down)
    await harness.wait_for(
        lambda: harness.shows(
            all_public_text(harness, thread_id), "match.session_resumed"
        ),
        timeout=8.0,
        message="match with missing board/header did not resume",
    )
    channel = harness.discord.channels.get(thread_id)
    assert channel is not None
    assert channel.archived is False
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    seats = await harness.player_seats(match_id)
    assert harness.bob.id in seats
    await harness.wait_for(
        lambda: any(
            (b.source or "").startswith("tile_") and not b.disabled
            for m in harness.thread_messages(thread_id)
            for b in buttons(m)
        ),
        message="board was not recreated after missing messages",
    )
    new_board = find_board(harness, thread_id, source_prefix="tile_", count=9)
    assert int(new_board["id"]) != board_id
    await click_tile(harness.alice, new_board, 0, 0)
    assert any(m["source"] == "tile_00" for m in await harness.moves(match_id))


async def test_resume_match_with_no_moves(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])
    assert not [
        m["source"]
        for m in await harness.moves(match_id)
        if str(m["source"]).startswith("tile_")
    ]
    await harness.restart()
    await harness.wait_for(
        lambda: harness.shows(
            all_public_text(harness, thread.id), "match.session_resumed"
        ),
        message="empty-log match never resumed",
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    await click_tile(harness.alice, board, 0, 0)
    assert any(m["source"] == "tile_00" for m in await harness.moves(match_id))


async def test_resume_until_any_with_timeout_in_log(boot) -> None:
    turn_timeout = 3
    harness = await boot(
        defaults={
            "turn_timeout_seconds": turn_timeout,
            "turn_warning_seconds": 1,
        },
        games={"spyfall": {"turn_timeout_seconds": turn_timeout}},
    )
    thread = await start_match(
        harness,
        "spyfall",
        creator=harness.alice,
        joiners=[harness.bob, harness.carol],
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])

    async def _timed_out() -> bool:
        return any(
            m["source"] == "timeout" and (m["arguments"] or {}).get("until") == "any"
            for m in await harness.moves(match_id)
        )

    await harness.wait_for(
        _timed_out,
        timeout=turn_timeout + 8.0,
        message="until=any timeout never logged",
    )
    await harness.restart()
    await harness.wait_for(
        lambda: harness.shows(
            all_public_text(harness, thread.id), "match.session_resumed"
        ),
        message="spyfall with timeout-in-log never resumed",
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    assert any(
        m["source"] == "timeout" and (m["arguments"] or {}).get("until") == "any"
        for m in await harness.moves(match_id)
    )
    await harness.wait_for(
        lambda: any(
            (b.source or "") == "pass" and not b.disabled
            for m in harness.thread_messages(thread.id)
            for b in buttons(m)
        ),
        message="spyfall Pass never returned after timeout catch-up",
    )
    board = find_message(harness.thread_messages(thread.id), source="pass")
    await harness.alice.click(board, source="pass")
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    assert any(m["source"] == "pass" for m in await harness.moves(match_id))


async def test_shutdown_pauses_live_match_and_second_close_is_idempotent(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])
    await harness.bot.close()
    await harness.bot.close()
    blob = all_public_text(harness, thread.id)
    assert harness.shows(blob, "match.session_paused"), blob
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"


async def test_shutdown_during_lobby_launch(harness: BotHarness) -> None:
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    lobby = find_message(
        harness.discord.messages_in(harness.games_channel_id),
        source="join",
    )
    await harness.bob.click(lobby, source="join")
    lobby = refresh_message(harness, lobby)
    await harness.alice.click(lobby, source="ready")
    lobby = refresh_message(harness, lobby)
    rest_before = harness.discord.rest_call_count

    async def _close_after_launch_rest() -> None:
        await harness.wait_for(
            lambda: (
                harness.discord.rest_call_count > rest_before
                or harness.discord.newest_thread(harness.games_channel_id) is not None
            ),
            message="lobby start never touched REST",
        )
        if not harness.bot.is_closed():
            await harness.bot.close()

    await asyncio.gather(
        harness.bob.click(lobby, source="ready"),
        _close_after_launch_rest(),
        return_exceptions=True,
    )
    if not harness.bot.is_closed():
        await harness.bot.close()
    assert harness.bot.is_closed()
    rows = await harness.db.fetch("SELECT status, thread_id FROM matches")
    public = all_public_text(harness, harness.games_channel_id)
    thread = harness.discord.newest_thread(harness.games_channel_id)
    live_rows = [r for r in rows if r["status"] == "live"]
    if not rows:
        assert harness.shows(public, "lobby.closed_restart"), public
        assert not any(
            (b.source or "") == "ready" and not b.disabled
            for m in harness.discord.messages_in(harness.games_channel_id)
            for b in buttons(m)
        )
        return
    assert len(live_rows) <= 1
    if live_rows:
        # The launch may not have reached a session to pause; the live row must
        # still resume to a playable board after restart.
        assert thread is not None
        await harness.restart()
        await wait_source(harness, thread.id, "tile_00")
        row = await harness.match_row(thread_id=thread.id)
        assert row is not None and row["status"] == "live"
    else:
        assert harness.shows(public, "lobby.closed_restart"), public


async def test_shutdown_disables_open_rematch_offers(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    finished = await _finish_ttt(harness, thread.id)
    assert finished is not None and finished["status"] == "completed"
    rematch = find_live_rematch(harness)
    vote = next(b for b in buttons(rematch) if b.source == "vote")
    assert not vote.disabled
    await harness.bot.close()
    rematch = harness.discord.get_message(int(rematch["id"]))
    assert rematch is not None
    blob = text(rematch)
    assert harness.shows(blob, "match.rematch_restarting") or all(
        b.disabled for b in buttons(rematch) if b.source == "vote"
    ), blob


async def _scratch_view(user: FakeUser) -> dict[str, Any]:
    """Any ephemeral message to hang forged component clicks on."""
    opened = await user.slash("strife", subcommand="catalog")
    view = opened.message or user.ephemerals()[-1]
    return user.harness.discord.get_message(int(view["id"])) or view


async def test_forged_info_navigation_stays_on_its_view(harness: BotHarness) -> None:
    catalog = await _scratch_view(harness.alice)
    forged_cat = harness.signed_custom_id(
        P.CAT_NAV, harness.alice.id, "next", {"page": 99}
    )
    bad_cat = await harness.alice.click_custom_id(catalog, forged_cat)
    assert harness.shows(text(bad_cat.view()), "catalog.header")

    about = await harness.alice.slash("strife", subcommand="about")
    about_view = about.message or harness.alice.ephemerals()[-1]
    forged_about = harness.signed_custom_id(
        P.ABOUT_NAV, harness.alice.id, "nope", {"tab": "main"}
    )
    bad_about = await harness.alice.click_custom_id(about_view, forged_about)
    assert harness.shows(text(bad_about.view()), "about.title")

    profile = await harness.alice.slash("strife", subcommand="profile")
    prof_view = profile.message or harness.alice.ephemerals()[-1]
    forged_prof = harness.signed_custom_id(
        P.PROF_NAV, 1, "profile", {"page": 0, "user": 1}
    )
    bad_prof = await harness.alice.click_custom_id(prof_view, forged_prof)
    assert harness.shows(bad_prof.text(), "profile.no_matches")


async def test_forged_server_settings_click_needs_admin(harness: BotHarness) -> None:
    opened = await harness.owner.slash("strife", subcommand="server")
    settings_view = opened.message or harness.owner.ephemerals()[-1]
    forged = harness.signed_custom_id(P.SERVER_NAV, harness.guild_id, "open", {})
    refused = await harness.alice.click_custom_id(settings_view, forged)
    assert harness.shows(refused.text(), "errors.admin_required")
    allowed = await harness.owner.click_custom_id(settings_view, forged)
    assert not harness.shows(allowed.text(), "errors.admin_required")


async def test_unreadable_and_unknown_custom_ids(harness: BotHarness) -> None:
    lobby_view = await _scratch_view(harness.alice)
    garbage = await harness.alice.click_custom_id(lobby_view, "not-a-custom-id")
    assert harness.shows(garbage.text(), "common.button_expired")
    expired = await harness.alice.click_custom_id(
        lobby_view, "g_move:1/~expiredtoken.sig"
    )
    assert harness.shows(expired.text(), "common.button_expired")
    unknown = harness.signed_custom_id("zzz:", 1, "nope", {})
    unknown_res = await harness.alice.click_custom_id(lobby_view, unknown)
    assert harness.shows(unknown_res.text(), "common.error")


@pytest.mark.parametrize(
    ("prefix", "source", "payload", "key"),
    [
        (P.LOBBY_JOIN, "join", {}, "lobby.already_dead"),
        (P.FORFEIT, "forfeit", {}, "errors.no_session"),
        (P.REMATCH, "vote", {}, "errors.rematch_unavailable"),
        (P.R_NAV, "open", {"fresh": True}, "common.match_not_found"),
    ],
    ids=["lobby-join", "forfeit", "rematch", "replay"],
)
async def test_signed_id_for_a_missing_resource(
    harness: BotHarness, prefix: str, source: str, payload: dict, key: str
) -> None:
    scratch = await _scratch_view(harness.carol)
    forged = harness.signed_custom_id(prefix, 999_999_999, source, payload)
    result = await harness.carol.click_custom_id(scratch, forged)
    assert harness.shows(result.text(), key), result.text()


async def test_replay_noop_click_on_a_live_board_changes_nothing(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    await click_tile(harness.alice, board, 0, 0)
    moves_before = await harness.moves(int(row["id"]))
    noop = harness.signed_custom_id(P.REPLAY_NOOP, thread.id, "noop", {})
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    await harness.alice.click_custom_id(board, noop)
    await harness.settle()
    assert await harness.moves(int(row["id"])) == moves_before
    live = await harness.match_row(match_id=int(row["id"]))
    assert live is not None and live["status"] == "live"


async def test_forged_game_select_with_unknown_source_is_invalid(
    harness: BotHarness,
) -> None:
    dice = await start_match(
        harness, "liars_dice", creator=harness.carol, joiners=[harness.dave]
    )
    board = await wait_source(harness, dice.id, "bid")
    row = await harness.match_row(thread_id=dice.id)
    assert row is not None
    seats = await harness.player_seats(int(row["id"]))
    current = live_game(harness, dice.id).current
    actor = next(u for u in (harness.carol, harness.dave) if seats[u.id] == current)
    forged = harness.signed_custom_id(P.G_SELECT, dice.id, "missing", {})
    result = await actor.click_custom_id(board, forged, component_type=3, values=["x"])
    assert harness.shows(result.text(), "errors.invalid_action"), result.text()


async def test_bulk_delete_closes_lobby(harness: BotHarness) -> None:
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    lobby = find_message(
        harness.discord.messages_in(harness.games_channel_id),
        source="join",
    )
    lobby_id = int(lobby["id"])
    harness.discord.user_bulk_delete(harness.games_channel_id, [lobby_id])
    await harness.settle()
    assert harness.discord.get_message(lobby_id) is None
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    find_message(
        harness.discord.messages_in(harness.games_channel_id),
        source="join",
    )


async def test_channel_delete_lobby_game_and_unrelated(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])

    unrelated = harness.add_text_channel("noise")
    harness.discord.user_delete_channel(unrelated.id)
    await harness.settle()
    still = await harness.match_row(match_id=match_id)
    assert still is not None and still["status"] == "live"

    other = harness.add_text_channel("other-games")
    await harness.carol.slash("play", game="connect_four", channel=other.id)
    other_lobby = find_message(harness.discord.messages_in(other.id), source="join")
    other_id = int(other_lobby["id"])
    harness.discord.user_delete_channel(other.id)
    await harness.settle()
    assert harness.discord.get_message(other_id) is None
    still = await harness.match_row(match_id=match_id)
    assert still is not None and still["status"] == "live"
    await harness.carol.slash(
        "play", game="connect_four", channel=harness.games_channel_id
    )
    find_message(
        harness.discord.messages_in(harness.games_channel_id),
        source="join",
    )

    harness.discord.user_delete_channel(thread.id)
    await harness.settle()

    async def _ended() -> bool:
        live = await harness.match_row(match_id=match_id)
        return live is not None and live["status"] != "live"

    await harness.wait_for(
        _ended, message="deleting the game thread left the match live"
    )
    finished = await harness.match_row(match_id=match_id)
    assert finished is not None and is_finished_status(finished["status"])
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    find_message(
        harness.discord.messages_in(harness.games_channel_id),
        source="join",
    )


async def test_app_command_error_guild_only_and_unexpected(harness: BotHarness) -> None:
    dm_id = harness.ensure_dm_channel(harness.alice)
    result = await harness.alice.slash("play", game="tictactoe", channel=dm_id)
    blob = result.text()
    assert harness.shows(blob, "errors.guild_only"), blob
    assert await harness.db.fetchval("SELECT count(*) FROM matches") == 0

    harness.discord.fail_next(
        "POST",
        "/interactions/{webhook_id}/{webhook_token}/callback",
        status=500,
    )
    crashed = await harness.alice.slash("strife", subcommand="catalog")
    crash_parts = [p for p in (crashed.message, *crashed.followups) if p]
    crash_blob = "\n".join(text(p) for p in crash_parts)
    if not crash_blob.strip() and harness.alice.ephemerals():
        crash_blob = text(harness.alice.ephemerals()[-1])
    assert harness.shows(crash_blob, "common.error"), crash_blob


async def test_query_peek_does_not_record_a_move(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "spyfall", creator=harness.alice, joiners=[harness.bob], bots=1
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])

    async def _peek_ready() -> bool:
        return any(
            (b.source or "") == "peek" and not b.disabled
            for m in harness.thread_messages(thread.id)
            for b in buttons(m)
        )

    await harness.wait_for(_peek_ready, message="spyfall Peek never appeared")
    board = next(
        m
        for m in reversed(harness.thread_messages(thread.id))
        if any((b.source or "") == "peek" and not b.disabled for b in buttons(m))
    )
    peeked = await harness.alice.click(board, source="peek")
    blob = peeked.text()
    assert blob.strip(), blob
    assert not any(m["source"] == "peek" for m in await harness.moves(match_id))
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    forged_query = harness.signed_custom_id(
        P.G_MOVE, thread.id, "missing_query", {"q": 1}
    )
    bad_query = await harness.bob.click_custom_id(board, forged_query)
    assert harness.shows(bad_query.text(), "errors.invalid_action"), bad_query.text()


async def test_archived_thread_unarchives_on_board_repost(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])
    stored = harness.discord.channels.get(thread.id)
    assert stored is not None
    stored.archived = True
    harness.discord.fail_next(
        "PATCH", "/channels/{channel_id}/messages/{message_id}", status=404
    )
    await click_tile(harness.alice, board, 0, 0)
    stored = harness.discord.channels.get(thread.id)
    assert stored is not None and stored.archived is False
    assert any(m["source"] == "tile_00" for m in await harness.moves(match_id))
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"

    async def _tile_taken() -> bool:
        try:
            current = find_board(harness, thread.id, source_prefix="tile_", count=9)
        except AssertionError:
            return False
        return tile_button(current, 0, 0).disabled

    await harness.wait_for(
        _tile_taken, message="board never showed tile_00 after unarchive"
    )
