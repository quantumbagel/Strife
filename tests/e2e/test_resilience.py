"""Failure and recovery: Discord/DB faults, resume edges, shutdown, router, handlers."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import shutil
from pathlib import Path
from typing import Any

import msgpack
import pytest

from strife.routing import prefixes as P
from tests.harness.bot import BotHarness, configure_games
from tests.harness.driver import is_finished_status, start_match
from tests.harness.fake_discord import InteractionResult, StoredChannel
from tests.harness.render import (
    all_public_text,
    buttons,
    find_message,
    selects,
    text,
    tile_button,
)
from tests.harness.users import FakeUser

pytestmark = pytest.mark.e2e

_REPO = Path(__file__).resolve().parents[2]
_TEMPLATE = _REPO / "templates" / "game-plugin"
_SIGNING_KEY = hashlib.sha256(b"test-signing-key-not-a-secret").digest()
_WIN = ((0, 0), (1, 0), (1, 1), (2, 0), (2, 2))
_MAC_BYTES = 16


def _install_template(dest: Path) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(_TEMPLATE, dest)


def _signed_custom_id(
    prefix: str,
    resource_id: int,
    source: str,
    payload: dict[str, Any] | None = None,
    *,
    signing_key: bytes = _SIGNING_KEY,
) -> str:
    """Discord custom_id with the harness HMAC, so the router will decode it."""
    packed = msgpack.packb({"s": source, "p": payload or {}})
    digest = hmac.new(
        signing_key,
        f"{prefix}{resource_id}".encode() + packed,
        hashlib.sha256,
    ).digest()[:_MAC_BYTES]
    sig = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    blob = base64.urlsafe_b64encode(packed).rstrip(b"=").decode()
    return f"{prefix}{resource_id}/{blob}.{sig}"


def _thread_blob(harness: BotHarness, thread_id: int) -> str:
    return all_public_text(harness, thread_id, include_deleted=True)


def _visible(user: FakeUser, result: InteractionResult | None = None) -> str:
    payloads: list[dict[str, Any]] = []
    if result is not None:
        payloads.extend(p for p in (result.message, *result.followups) if p)
    payloads.extend(user.ephemerals()[-6:])
    return "\n".join(text(p) for p in payloads if p)


def _board_ttt(harness: BotHarness, thread_id: int) -> dict[str, Any]:
    for message in reversed(harness.thread_messages(thread_id)):
        tiles = [b for b in buttons(message) if (b.source or "").startswith("tile_")]
        if len(tiles) == 9:
            return message
    raise AssertionError(f"no tic-tac-toe board in thread {thread_id}")


def _refresh(harness: BotHarness, message: dict[str, Any]) -> dict[str, Any]:
    current = harness.discord.get_message(int(message["id"]))
    assert current is not None, f"message {message.get('id')} disappeared"
    return current


def _ensure_dm_channel(harness: BotHarness, user: FakeUser) -> int:
    fake = harness.discord
    existing = fake.dms.get(user.id)
    if existing is not None:
        return existing
    channel = StoredChannel(
        id=fake.ids.next(),
        guild_id=None,
        name="",
        type=1,
        recipient_id=user.id,
    )
    fake.channels[channel.id] = channel
    fake.dms[user.id] = channel.id
    if fake.bot is not None:
        fake.bot._connection.parse_channel_create(channel.payload(fake))
    return channel.id


def _add_text_channel(harness: BotHarness, name: str) -> StoredChannel:
    channel = harness.discord.add_text_channel(harness.guild_id, name)
    harness.bot._connection.parse_channel_create(channel.payload(harness.discord))
    return channel


def _mark_deleted_while_down(harness: BotHarness, message_id: int | None) -> None:
    if message_id is None:
        return
    stored = harness.discord.messages.get(int(message_id))
    if stored is not None:
        stored.deleted = True


def _remove_guild_member(harness: BotHarness, user_id: int) -> None:
    gid = harness.guild_id
    guild = harness.discord.guilds[gid]
    if user_id in guild.member_ids:
        guild.member_ids.remove(user_id)
    harness.discord.members.pop((gid, user_id), None)


async def _click_tile(
    user: FakeUser, board: dict[str, Any], col: int, row: int
) -> dict[str, Any]:
    tile = tile_button(board, col, row)
    await user.click(board, custom_id=tile.custom_id)
    updated = user.harness.discord.get_message(int(board["id"]))
    if updated is not None:
        return updated
    return _board_ttt(user.harness, int(board["channel_id"]))


async def _terminate_bot_backends(harness: BotHarness) -> int:
    rows = await harness.db.fetch(
        """
        SELECT pg_terminate_backend(pid) AS killed
        FROM pg_stat_activity
        WHERE datname = current_database() AND pid <> pg_backend_pid()
        """
    )
    return sum(1 for row in rows if row["killed"])


async def _occupancy_of(harness: BotHarness, user_id: int) -> Any:
    sessions = getattr(harness.bot, "sessions", None)
    if sessions is None or harness.bot.is_closed():
        return None
    return sessions.location_of(user_id)


async def _finish_ttt(harness: BotHarness, thread_id: int) -> Any:
    board = _board_ttt(harness, thread_id)
    actors = (harness.alice, harness.bob)
    for i, (col, row) in enumerate(_WIN):
        current = harness.discord.get_message(int(board["id"]))
        if current is None:
            current = _board_ttt(harness, thread_id)
        board = await _click_tile(actors[i % 2], current, col, row)
    row = await harness.match_row(thread_id=thread_id)
    assert row is not None
    match_id = int(row["id"])

    async def _done() -> bool:
        live = await harness.match_row(match_id=match_id)
        return live is not None and live["status"] != "live"

    await harness.wait_for(_done, timeout=8.0, message="tictactoe never left live")
    return await harness.match_row(match_id=match_id)


def _rematch_message(harness: BotHarness) -> dict[str, Any]:
    for message in reversed(harness.discord.messages_in(harness.games_channel_id)):
        if any((b.source or "") == "vote" for b in buttons(message)):
            return message
    raise AssertionError("no rematch vote control in the games channel")


async def _dispatch_component(
    user: FakeUser,
    message: dict[str, Any] | int,
    custom_id: str,
    *,
    component_type: int = 2,
    values: list[str] | None = None,
) -> str:
    """Gateway component interaction without requiring a successful callback."""
    payload_msg = user._resolve_message(message)
    data: dict[str, Any] = {
        "custom_id": custom_id,
        "component_type": int(component_type),
    }
    if values is not None:
        data["values"] = list(values)
    payload = user._interaction_payload(
        type=3,
        channel_id=int(payload_msg["channel_id"]),
        data=data,
        message=payload_msg,
    )
    user.harness.bot._connection.parse_interaction_create(payload)
    await user.harness.settle()
    return str(payload["token"])


async def test_board_edit_404_reposts_board(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = _board_ttt(harness, thread.id)
    board_id = int(board["id"])
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])

    harness.discord.fail_next(
        "PATCH", "/channels/{channel_id}/messages/{message_id}", status=404
    )
    await _click_tile(harness.alice, board, 0, 0)

    async def _reposted() -> bool:
        if not any(m["source"] == "tile_00" for m in await harness.moves(match_id)):
            return False
        try:
            replacement = _board_ttt(harness, thread.id)
        except AssertionError:
            return False
        return int(replacement["id"]) != board_id

    await harness.wait_for(
        _reposted,
        timeout=8.0,
        message="replacement board never appeared after edit 404",
    )
    replacement = _board_ttt(harness, thread.id)
    assert int(replacement["id"]) != board_id
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    assert tile_button(replacement, 0, 0).disabled


async def test_thread_send_500_and_403_keep_match_live(harness: BotHarness) -> None:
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
        _consumed, timeout=8.0, message="500 thread send was never attempted"
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    board = _board_ttt(harness, thread.id)
    board = await _click_tile(harness.alice, board, 0, 0)
    assert any(m["source"] == "tile_00" for m in await harness.moves(match_id))

    harness.discord.fail_next("POST", "/channels/{channel_id}/messages", status=403)
    queued = len(harness.discord._fail_next)
    await harness.wait_for(
        lambda: len(harness.discord._fail_next) < queued,
        timeout=8.0,
        message="403 thread send was never attempted",
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    board = _board_ttt(harness, thread.id)
    board = await _click_tile(harness.bob, board, 1, 0)
    assert any(m["source"] == "tile_10" for m in await harness.moves(match_id))


async def test_dm_failure_posts_notice_and_match_stays_playable(
    harness: BotHarness,
) -> None:
    harness.discord.close_dms(harness.alice.id)
    thread = await start_match(
        harness, "spyfall", creator=harness.alice, joiners=[harness.bob], bots=1
    )
    blob = _thread_blob(harness, thread.id)
    peek = any(
        (b.source or "") == "peek"
        for m in harness.thread_messages(thread.id)
        for b in buttons(m)
    )
    assert harness.shows(blob, "match.dm_failed", player=harness.alice.name) or peek, (
        blob
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    board = find_message(harness.thread_messages(thread.id), button_label="Pass")
    if any((b.source or "") == "peek" and not b.disabled for b in buttons(board)):
        await harness.alice.click(board, source="peek")
        assert any(text(m).strip() for m in harness.alice.ephemerals()[-3:])
    live = await harness.match_row(thread_id=thread.id)
    assert live is not None and live["status"] == "live"


async def test_expired_interaction_callback_does_not_apply_move(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = _board_ttt(harness, thread.id)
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
    await _dispatch_component(harness.alice, board, tile.custom_id)
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    assert not any(m["source"] == "tile_00" for m in await harness.moves(match_id))
    board = _board_ttt(harness, thread.id)
    await _click_tile(harness.alice, board, 0, 0)
    assert any(m["source"] == "tile_00" for m in await harness.moves(match_id))


async def test_db_disconnect_mid_move_retries_or_ends_cleanly(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = _board_ttt(harness, thread.id)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])
    killed = await _terminate_bot_backends(harness)
    assert killed >= 1, "bot pool had no connections to terminate"
    await _click_tile(harness.alice, board, 0, 0)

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
    blob = _thread_blob(harness, thread.id)
    stayed_live = live["status"] == "live"
    if stayed_live:
        assert any(m["source"] == "tile_00" for m in await harness.moves(match_id))
        board = _board_ttt(harness, thread.id)
        await _click_tile(harness.bob, board, 1, 0)
        assert any(m["source"] == "tile_10" for m in await harness.moves(match_id))
    else:
        assert harness.shows(blob, "match.save_failed") or harness.shows(
            blob, "match.interrupted"
        )

        async def _free() -> bool:
            return await _occupancy_of(harness, harness.alice.id) is None

        await harness.wait_for(_free, message="alice still occupied after DB fault")
        await harness.alice.slash(
            "play", game="tictactoe", channel=harness.games_channel_id
        )
        find_message(
            harness.discord.messages_in(harness.games_channel_id),
            button_label="Join",
        )

    await asyncio.wait_for(harness.restart(), timeout=20.0)
    if stayed_live:
        await harness.wait_for(
            lambda: harness.shows(
                _thread_blob(harness, thread.id), "match.session_resumed"
            ),
            message="match did not resume after DB disconnect restart",
        )
        live = await harness.match_row(match_id=match_id)
        assert live is not None and live["status"] == "live"
        board = _board_ttt(harness, thread.id)
        await _click_tile(harness.alice, board, 1, 1)
        assert any(m["source"] == "tile_11" for m in await harness.moves(match_id))
    else:

        async def _free_after_restart() -> bool:
            return await _occupancy_of(harness, harness.alice.id) is None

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
    board = _board_ttt(harness, thread.id)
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
    await _click_tile(harness.alice, board, 0, 0)

    async def _interrupted() -> bool:
        return harness.shows(_thread_blob(harness, thread.id), "match.interrupted")

    await harness.wait_for(
        _interrupted, timeout=8.0, message="append conflict never posted interrupted"
    )

    async def _free() -> bool:
        return await _occupancy_of(harness, harness.alice.id) is None

    await harness.wait_for(_free, message="alice occupancy not released after conflict")
    assert await _occupancy_of(harness, harness.bob.id) is None
    assert any(m["source"] == "conflict" for m in await harness.moves(match_id))
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    find_message(
        harness.discord.messages_in(harness.games_channel_id),
        button_label="Join",
    )


async def test_resume_disabled_game_still_playable(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = _board_ttt(harness, thread.id)
    board = await _click_tile(harness.alice, board, 0, 0)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])

    async def _disable(_url, config_dir: Path, _plugins: Path) -> None:
        configure_games(config_dir, games={"tictactoe": {"enabled": False}})

    await harness.restart(before_boot=_disable)
    await harness.wait_for(
        lambda: harness.shows(
            _thread_blob(harness, thread.id), "match.session_resumed"
        ),
        message="disabled tictactoe never resumed",
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    board = _board_ttt(harness, thread.id)
    await _click_tile(harness.bob, board, 1, 0)
    assert any(m["source"] == "tile_10" for m in await harness.moves(match_id))
    refused = await harness.carol.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    assert harness.shows(_visible(harness.carol, refused), "errors.game_disabled")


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
        lambda: harness.shows(_thread_blob(harness, thread.id), "match.interrupted"),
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
        button_label="Join",
    )


async def test_resume_missing_messages_archived_thread_and_left_guild(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = _board_ttt(harness, thread.id)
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
        _remove_guild_member(harness, harness.bob.id)

    await harness.restart(before_boot=_while_down)
    await harness.wait_for(
        lambda: harness.shows(
            _thread_blob(harness, thread_id), "match.session_resumed"
        ),
        timeout=8.0,
        message="match with missing board/header did not resume",
    )
    channel = harness.discord.channels.get(thread_id)
    assert channel is not None
    assert channel.archived is False
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    await harness.wait_for(
        lambda: any(
            (b.source or "").startswith("tile_") and not b.disabled
            for m in harness.thread_messages(thread_id)
            for b in buttons(m)
        ),
        message="board was not recreated after missing messages",
    )
    new_board = _board_ttt(harness, thread_id)
    assert int(new_board["id"]) != board_id
    await _click_tile(harness.alice, new_board, 0, 0)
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
            _thread_blob(harness, thread.id), "match.session_resumed"
        ),
        message="empty-log match never resumed",
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    board = _board_ttt(harness, thread.id)
    await _click_tile(harness.alice, board, 0, 0)
    assert any(m["source"] == "tile_00" for m in await harness.moves(match_id))


async def test_resume_until_any_with_timeout_in_log(harness: BotHarness) -> None:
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
        _timed_out, timeout=10.0, message="until=any timeout never logged"
    )
    await harness.restart()
    await harness.wait_for(
        lambda: harness.shows(
            _thread_blob(harness, thread.id), "match.session_resumed"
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
    board = find_message(harness.thread_messages(thread.id), button_label="Pass")
    await harness.alice.click(board, source="pass")
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    assert any(m["source"] == "pass" for m in await harness.moves(match_id))


async def test_click_during_resume_waits_or_retries(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = _board_ttt(harness, thread.id)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    tile = tile_button(board, 0, 0)
    old_bot = harness.bot
    outcome: list[Any] = []

    async def _click_on_new_bot() -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 20.0
        while loop.time() < deadline:
            if harness.bot is not old_bot and not harness.bot.is_closed():
                try:
                    outcome.append(
                        await harness.alice.click(board, custom_id=tile.custom_id)
                    )
                except AssertionError as exc:
                    outcome.append(exc)
                return
            await asyncio.sleep(0.01)
        outcome.append(AssertionError("new bot never appeared"))

    task = asyncio.create_task(_click_on_new_bot())
    await harness.restart()
    await asyncio.wait_for(task, timeout=8.0)
    live = await harness.match_row(match_id=match_id)
    assert live is not None
    assert live["status"] == "live" or is_finished_status(live["status"])
    tiles = [
        m["source"]
        for m in await harness.moves(match_id)
        if str(m["source"]).startswith("tile_")
    ]
    assert tiles.count("tile_00") <= 1, tiles
    retry_blob = ""
    if outcome and not isinstance(outcome[0], Exception):
        retry_blob = _visible(harness.alice, outcome[0])
    elif outcome and isinstance(outcome[0], Exception):
        retry_blob = str(outcome[0])
    applied = "tile_00" in tiles
    rejected = bool(retry_blob) and harness.shows(retry_blob, "errors.match_resuming")
    assert applied or rejected or live["status"] == "live", (
        f"in-flight resume click neither applied nor rejected; tiles={tiles} blob={retry_blob!r}"
    )
    if not applied and live["status"] == "live":
        board = _board_ttt(harness, thread.id)
        await _click_tile(harness.alice, board, 0, 0)
        assert any(m["source"] == "tile_00" for m in await harness.moves(match_id))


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
    blob = _thread_blob(harness, thread.id)
    assert harness.shows(blob, "match.session_paused"), blob
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"


async def test_shutdown_during_lobby_launch(harness: BotHarness) -> None:
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    lobby = find_message(
        harness.discord.messages_in(harness.games_channel_id),
        button_label="Join",
    )
    await harness.bob.click(lobby, source="join")
    lobby = _refresh(harness, lobby)
    await harness.alice.click(lobby, source="ready")
    lobby = _refresh(harness, lobby)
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
    thread_blob = _thread_blob(harness, thread.id) if thread is not None else ""
    if not rows:
        assert harness.shows(public, "lobby.closed_restart") or not any(
            (b.source or "") == "ready" and not b.disabled
            for m in harness.discord.messages_in(harness.games_channel_id)
            for b in buttons(m)
        )
        return
    statuses = {r["status"] for r in rows}
    if "live" in statuses:
        assert thread is not None
        assert (
            harness.shows(thread_blob, "match.session_paused")
            or harness.shows(thread_blob, "match.save_failed")
            or harness.shows(public, "lobby.closed_restart")
        ), thread_blob
    else:
        assert statuses <= {"abandoned", "cancelled", "errored", "completed"}


async def test_shutdown_disables_open_rematch_offers(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    finished = await _finish_ttt(harness, thread.id)
    assert finished is not None and finished["status"] == "completed"
    rematch = _rematch_message(harness)
    vote = next(b for b in buttons(rematch) if b.source == "vote")
    assert not vote.disabled
    await harness.bot.close()
    rematch = harness.discord.get_message(int(rematch["id"]))
    assert rematch is not None
    blob = text(rematch)
    assert harness.shows(blob, "match.rematch_restarting") or all(
        b.disabled for b in buttons(rematch) if b.source == "vote"
    ), blob


async def test_router_unknown_expired_and_info_prefixes(harness: BotHarness) -> None:
    catalog = await harness.alice.slash("strife", subcommand="catalog")
    cat_view = catalog.message or harness.alice.ephemerals()[-1]
    cat_view = harness.discord.get_message(int(cat_view["id"])) or cat_view
    await harness.alice.click(cat_view, source="next")
    cat_view = _refresh(harness, cat_view)
    forged_cat = _signed_custom_id(P.CAT_NAV, harness.alice.id, "next", {"page": 99})
    bad_cat = await harness.alice.click_custom_id(cat_view, forged_cat)
    assert "Traceback" not in _visible(harness.alice, bad_cat)

    about = await harness.alice.slash("strife", subcommand="about")
    about_view = about.message or harness.alice.ephemerals()[-1]
    about_view = harness.discord.get_message(int(about_view["id"])) or about_view
    await harness.alice.click(about_view, source="changes")
    about_view = _refresh(harness, about_view)
    forged_about = _signed_custom_id(
        P.ABOUT_NAV, harness.alice.id, "nope", {"tab": "missing"}
    )
    bad_about = await harness.alice.click_custom_id(about_view, forged_about)
    assert "Traceback" not in _visible(harness.alice, bad_about)

    profile = await harness.alice.slash("strife", subcommand="profile")
    prof_view = profile.message or harness.alice.ephemerals()[-1]
    prof_view = harness.discord.get_message(int(prof_view["id"])) or prof_view
    assert harness.shows(text(prof_view), "profile.no_matches") or (
        harness.alice.name in text(prof_view)
    )
    forged_prof = _signed_custom_id(P.PROF_NAV, 1, "profile", {"page": 0, "user": 1})
    bad_prof = await harness.alice.click_custom_id(prof_view, forged_prof)
    assert "Traceback" not in _visible(harness.alice, bad_prof)

    refused = await harness.alice.slash("strife", subcommand="server")
    assert harness.shows(_visible(harness.alice, refused), "errors.admin_required")
    opened = await harness.owner.slash("strife", subcommand="server")
    settings_view = opened.message or harness.owner.ephemerals()[-1]
    settings_view = (
        harness.discord.get_message(int(settings_view["id"])) or settings_view
    )
    channel_select = next(
        s for s in selects(settings_view) if s.source == "channel" and s.custom_id
    )
    extra = _add_text_channel(harness, "tables")
    await harness.owner.select(
        settings_view, [str(extra.id)], custom_id=channel_select.custom_id
    )
    stored = await harness.db.fetchval(
        "SELECT default_channel_id FROM guilds WHERE guild_id = $1",
        harness.guild_id,
    )
    assert stored == extra.id
    settings_view = _refresh(harness, settings_view)
    forged_server = _signed_custom_id(P.SERVER_NAV, harness.guild_id, "open", {})
    alice_server = await harness.alice.click_custom_id(settings_view, forged_server)
    assert harness.shows(_visible(harness.alice, alice_server), "errors.admin_required")
    owner_server = await harness.owner.click_custom_id(settings_view, forged_server)
    stored = await harness.db.fetchval(
        "SELECT default_channel_id FROM guilds WHERE guild_id = $1",
        harness.guild_id,
    )
    assert stored == extra.id
    assert not harness.shows(
        _visible(harness.owner, owner_server), "errors.admin_required"
    )
    opened = await harness.owner.slash("strife", subcommand="server")
    settings_view = opened.message or harness.owner.ephemerals()[-1]
    settings_view = (
        harness.discord.get_message(int(settings_view["id"])) or settings_view
    )
    assert any(b.source == "clear" and not b.disabled for b in buttons(settings_view))
    await harness.owner.click(settings_view, source="clear")
    stored = await harness.db.fetchval(
        "SELECT default_channel_id FROM guilds WHERE guild_id = $1",
        harness.guild_id,
    )
    assert stored is None

    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    lobby = find_message(
        harness.discord.messages_in(harness.games_channel_id),
        button_label="Join",
    )
    garbage = await harness.alice.click_custom_id(lobby, "not-a-custom-id")
    assert harness.shows(
        _visible(harness.alice, garbage), "common.button_expired"
    ) or harness.shows(_visible(harness.alice, garbage), "common.error")
    expired = await harness.alice.click_custom_id(lobby, "g_move:1/~expiredtoken.sig")
    assert harness.shows(_visible(harness.alice, expired), "common.button_expired")
    unknown = _signed_custom_id("zzz:", 1, "nope", {})
    unknown_res = await harness.alice.click_custom_id(lobby, unknown)
    assert harness.shows(_visible(harness.alice, unknown_res), "common.error")


async def test_router_match_prefixes_valid_and_invalid(harness: BotHarness) -> None:
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    lobby = find_message(
        harness.discord.messages_in(harness.games_channel_id),
        button_label="Join",
    )
    await harness.bob.click(lobby, source="join")
    lobby = _refresh(harness, lobby)
    await harness.alice.click(lobby, source="ready")
    lobby = _refresh(harness, lobby)
    await harness.bob.click(lobby, source="ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="game thread missing",
    )
    thread = harness.thread_for(harness.games_channel_id, name_contains="Tic-Tac-Toe")
    catalog = await harness.carol.slash("strife", subcommand="catalog")
    scratch = catalog.message or harness.carol.ephemerals()[-1]
    scratch = harness.discord.get_message(int(scratch["id"])) or scratch
    forged_lobby = _signed_custom_id(P.LOBBY_JOIN, 999_999_999, "join", {})
    dead_lobby = await harness.carol.click_custom_id(scratch, forged_lobby)
    dead_blob = _visible(harness.carol, dead_lobby)
    assert (
        harness.shows(dead_blob, "lobby.already_dead")
        or harness.shows(dead_blob, "common.error")
        or harness.shows(dead_blob, "common.button_expired")
        or harness.shows(dead_blob, "common.game_ended")
    )
    board = _board_ttt(harness, thread.id)
    await _click_tile(harness.alice, board, 0, 0)
    noop = _signed_custom_id(P.REPLAY_NOOP, thread.id, "noop", {})
    board = _board_ttt(harness, thread.id)
    noop_res = await harness.alice.click_custom_id(board, noop)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    assert any(m["source"] == "tile_00" for m in await harness.moves(int(row["id"])))
    assert not harness.shows(_visible(harness.alice, noop_res), "common.game_ended")

    already = await harness.alice.slash(
        "play", game="connect_four", channel=harness.games_channel_id
    )
    assert harness.shows(_visible(harness.alice, already), "errors.already_in_session")
    forged_forfeit = _signed_custom_id(P.FORFEIT, 999_999_999, "forfeit", {})
    bad_forfeit = await harness.alice.click_custom_id(scratch, forged_forfeit)
    assert harness.shows(
        _visible(harness.alice, bad_forfeit), "errors.no_session"
    ) or harness.shows(_visible(harness.alice, bad_forfeit), "common.error")

    dice = await start_match(
        harness, "liars_dice", creator=harness.carol, joiners=[harness.dave]
    )
    dice_board = next(
        (
            m
            for m in reversed(harness.thread_messages(dice.id))
            if any(s.source == "quantity" and not s.disabled for s in selects(m))
        ),
        None,
    )
    assert dice_board is not None, "liars dice has no enabled quantity select"
    qty = next(
        s for s in selects(dice_board) if s.source == "quantity" and not s.disabled
    )
    blob = text(dice_board)
    actor = harness.carol
    if (
        harness.dave.mention in blob
        and harness.carol.mention not in blob.split(harness.dave.mention)[0]
    ):
        actor = harness.dave
    selected = False
    for candidate in (actor, harness.carol, harness.dave):
        try:
            await candidate.select(dice_board, [qty.options[0][1]], source="quantity")
            selected = True
            actor = candidate
            break
        except AssertionError:
            continue
    assert selected, "neither seated human could pick quantity"
    forged_select = _signed_custom_id(P.G_SELECT, dice.id, "missing", {})
    bad_sel = await actor.click_custom_id(
        dice_board, forged_select, component_type=3, values=["x"]
    )
    sel_blob = _visible(actor, bad_sel)
    assert (
        harness.shows(sel_blob, "errors.invalid_action")
        or harness.shows(sel_blob, "common.cannot_act")
        or harness.shows(sel_blob, "common.error")
    )

    board = _board_ttt(harness, thread.id)
    actors = (harness.alice, harness.bob)
    for i, (col, row_i) in enumerate(_WIN[1:]):
        current = harness.discord.get_message(int(board["id"]))
        if current is None:
            current = _board_ttt(harness, thread.id)
        board = await _click_tile(actors[(i + 1) % 2], current, col, row_i)
    finished = await harness.match_row(thread_id=thread.id)
    assert finished is not None

    async def _done() -> bool:
        live = await harness.match_row(match_id=int(finished["id"]))
        return live is not None and live["status"] != "live"

    await harness.wait_for(_done, message="tictactoe never finished for router rematch")
    stale_board = _board_ttt(harness, thread.id)
    stale_tile = next(
        b
        for b in buttons(stale_board)
        if (b.source or "").startswith("tile_") and b.custom_id
    )
    ended = await harness.eve.click(
        stale_board, custom_id=stale_tile.custom_id, allow_disabled=True
    )
    ended_blob = _visible(harness.eve, ended)
    assert harness.shows(ended_blob, "common.game_ended") or harness.shows(
        ended_blob, "errors.not_a_player"
    )
    rematch = _rematch_message(harness)
    await harness.alice.click(rematch, source="vote")
    rematch = _refresh(harness, rematch)
    forged_rematch = _signed_custom_id(P.REMATCH, 1, "vote", {})
    bad_rematch = await harness.bob.click_custom_id(rematch, forged_rematch)
    rematch_blob = _visible(harness.bob, bad_rematch)
    assert (
        harness.shows(rematch_blob, "errors.rematch_expired")
        or harness.shows(rematch_blob, "errors.rematch_unavailable")
        or harness.shows(rematch_blob, "common.error")
    )
    replay_btn = next(b for b in buttons(rematch) if b.source == "open" and b.custom_id)
    await harness.alice.click(rematch, custom_id=replay_btn.custom_id)
    forged_replay = _signed_custom_id(P.R_NAV, 999_999_999, "open", {"fresh": True})
    bad_replay = await harness.alice.click_custom_id(rematch, forged_replay)
    replay_blob = _visible(harness.alice, bad_replay)
    assert (
        harness.shows(replay_blob, "common.match_not_found")
        or harness.shows(replay_blob, "common.error")
        or harness.shows(replay_blob, "common.replay_unavailable")
    )


async def test_bulk_delete_closes_lobby(harness: BotHarness) -> None:
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    lobby = find_message(
        harness.discord.messages_in(harness.games_channel_id),
        button_label="Join",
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
        button_label="Join",
    )


async def test_channel_delete_lobby_game_and_unrelated(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])

    unrelated = _add_text_channel(harness, "noise")
    harness.discord.user_delete_channel(unrelated.id)
    await harness.settle()
    still = await harness.match_row(match_id=match_id)
    assert still is not None and still["status"] == "live"

    other = _add_text_channel(harness, "other-games")
    await harness.carol.slash("play", game="connect_four", channel=other.id)
    other_lobby = find_message(
        harness.discord.messages_in(other.id), button_label="Join"
    )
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
        button_label="Join",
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
        button_label="Join",
    )


async def test_app_command_error_guild_only_and_unexpected(harness: BotHarness) -> None:
    dm_id = _ensure_dm_channel(harness, harness.alice)
    result = await harness.alice.slash("play", game="tictactoe", channel=dm_id)
    blob = _visible(harness.alice, result)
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


async def test_resume_deleted_thread_abandons(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])
    thread_id = thread.id

    async def _delete(_url, _config, _plugins) -> None:
        harness.discord.delete_channel_silently(thread_id)

    await harness.restart(before_boot=_delete)

    async def _abandoned() -> bool:
        live = await harness.match_row(match_id=match_id)
        return live is not None and live["status"] == "abandoned"

    await harness.wait_for(
        _abandoned, timeout=8.0, message="deleted-thread match was not abandoned"
    )
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    find_message(
        harness.discord.messages_in(harness.games_channel_id),
        button_label="Join",
    )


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
    blob = _visible(harness.alice, peeked)
    assert blob.strip(), blob
    assert not any(m["source"] == "peek" for m in await harness.moves(match_id))
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    forged_query = _signed_custom_id(P.G_MOVE, thread.id, "missing_query", {"q": 1})
    bad_query = await harness.bob.click_custom_id(board, forged_query)
    assert harness.shows(
        _visible(harness.bob, bad_query), "errors.invalid_action"
    ) or harness.shows(_visible(harness.bob, bad_query), "common.error")


async def test_archived_thread_unarchives_on_board_repost(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = _board_ttt(harness, thread.id)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])
    stored = harness.discord.channels.get(thread.id)
    assert stored is not None
    stored.archived = True
    harness.discord.fail_next(
        "PATCH", "/channels/{channel_id}/messages/{message_id}", status=404
    )
    await _click_tile(harness.alice, board, 0, 0)
    stored = harness.discord.channels.get(thread.id)
    assert stored is not None and stored.archived is False
    assert any(m["source"] == "tile_00" for m in await harness.moves(match_id))
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"

    async def _tile_taken() -> bool:
        try:
            current = _board_ttt(harness, thread.id)
        except AssertionError:
            return False
        return tile_button(current, 0, 0).disabled

    await harness.wait_for(
        _tile_taken, message="board never showed tile_00 after unarchive"
    )
