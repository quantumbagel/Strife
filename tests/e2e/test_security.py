"""End-to-end interaction security and privacy (signed custom_ids, authz, guild isolation)."""

from __future__ import annotations

from typing import Any

import pytest

from strife.commands.autocomplete import NOTICE_PREFIX
from tests.harness.bot import BotHarness
from tests.harness.driver import start_match
from tests.harness.fake_discord import InteractionResult, StoredChannel
from tests.harness.render import buttons, find_message, text, tile_button
from tests.harness.users import FakeUser

pytestmark = pytest.mark.e2e

_EXPIRED = "This button has expired"
_NOT_A_PLAYER = "You are not a player in this game"
_CREATOR_ONLY = "Only the lobby creator can do that"
_NOT_IN_LOBBY = "You must be in the lobby to do that"
_MATCH_NOT_FOUND = "Match not found"
_GUILD_ONLY = "Strife only works in servers"
_REPLAY_OWNER = "This replay session has expired"
_NO_MATCHES = "No matches found"
_NOTICE_NO_REPLAYS = "You have no completed matches in this server to replay"

_WIN_MOVES = (
    (0, 0),
    (1, 0),
    (1, 1),
    (2, 0),
    (2, 2),
)


def _board_in_thread(harness: BotHarness, thread_id: int) -> dict[str, Any]:
    for message in reversed(harness.discord.messages_in(thread_id)):
        tiles = [b for b in buttons(message) if (b.source or "").startswith("tile_")]
        if len(tiles) == 9:
            return message
    raise AssertionError(f"no 3x3 board in thread {thread_id}")


def _visible(user: FakeUser, result: InteractionResult) -> str:
    payloads = [p for p in (result.message, *result.followups) if p]
    if not payloads:
        payloads = list(user.ephemerals())
    return "\n".join(text(p) for p in payloads)


async def _wait_resumed_board(
    harness: BotHarness, thread_id: int, board_id: int
) -> dict[str, Any]:
    await harness.wait_for(
        lambda: (
            "resumed"
            in "\n".join(text(m) for m in harness.thread_messages(thread_id)).lower()
        ),
        timeout=8.0,
        message="resume notice never posted after signing-key restart",
    )

    async def _ready() -> bool:
        payload = harness.discord.get_message(board_id)
        if payload is None:
            return False
        return any(
            (b.source or "").startswith("tile_") and not b.disabled
            for b in buttons(payload)
        )

    await harness.wait_for(
        _ready, timeout=8.0, message="resumed board never became ready"
    )
    payload = harness.discord.get_message(board_id)
    assert payload is not None
    return payload


def _flip_signature(custom_id: str) -> str:
    last = custom_id[-1]
    alt = "A" if last != "A" else "B"
    return custom_id[:-1] + alt


def _change_resource_id(custom_id: str, new_id: int) -> str:
    prefix, rest = custom_id.split(":", 1)
    _rid, sep, body = rest.partition("/")
    if not sep:
        raise AssertionError(f"malformed custom_id: {custom_id!r}")
    return f"{prefix}:{new_id}/{body}"


def _change_payload_blob(custom_id: str) -> str:
    head, sep, body = custom_id.partition("/")
    if not sep or "." not in body:
        raise AssertionError(f"malformed custom_id: {custom_id!r}")
    blob, dot, sig = body.rpartition(".")
    chars = list(blob)
    for i, ch in enumerate(chars):
        if ch.isalnum():
            chars[i] = "A" if ch != "A" else "B"
            break
    else:
        raise AssertionError(f"no alnum in payload blob: {custom_id!r}")
    return f"{head}/{''.join(chars)}{dot}{sig}"


async def _match_fingerprint(harness: BotHarness, thread_id: int) -> dict[str, Any]:
    row = await harness.match_row(thread_id=thread_id)
    assert row is not None, f"no matches row for thread {thread_id}"
    moves = await harness.moves(row["id"])
    board = _board_in_thread(harness, thread_id)
    return {
        "id": row["id"],
        "status": row["status"],
        "code": row["code"],
        "move_sources": [m["source"] for m in moves],
        "board_id": int(board["id"]),
        "board_text": text(board),
        "tile_ids": {
            b.source: b.custom_id
            for b in buttons(board)
            if (b.source or "").startswith("tile_")
        },
        "tile_disabled": {
            b.source: b.disabled
            for b in buttons(board)
            if (b.source or "").startswith("tile_")
        },
    }


async def _play_tictactoe_win(harness: BotHarness, thread_id: int) -> dict[str, Any]:
    board = _board_in_thread(harness, thread_id)
    actors = (harness.alice, harness.bob)
    for i, (col, row) in enumerate(_WIN_MOVES):
        tile = tile_button(board, col, row)
        await actors[i % 2].click(board, custom_id=tile.custom_id)
        updated = harness.discord.get_message(int(board["id"]))
        assert updated is not None
        board = updated
    await harness.wait_for(
        lambda: (
            "won" in text(harness.discord.get_message(int(board["id"])) or {}).lower()
        ),
        message="final board never showed a winner",
    )
    row = await harness.match_row(thread_id=thread_id)
    assert row is not None
    assert row["status"] == "completed"
    return row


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


async def test_tampered_and_wrong_key_custom_ids_rejected(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    before = await _match_fingerprint(harness, thread.id)
    board = harness.discord.get_message(before["board_id"])
    assert board is not None
    real = tile_button(board, 0, 0)
    assert real.custom_id

    tampers = {
        "flipped signature": _flip_signature(real.custom_id),
        "changed resource id": _change_resource_id(real.custom_id, 999_999_999),
        "changed payload": _change_payload_blob(real.custom_id),
    }
    for label, forged in tampers.items():
        assert forged != real.custom_id, label
        result = await harness.alice.click_custom_id(board, forged)
        blob = _visible(harness.alice, result)
        assert _EXPIRED in blob, f"{label}: expected expired notice, got:\n{blob}"
        after = await _match_fingerprint(harness, thread.id)
        assert after == before, f"{label} changed match/board state"

    old_id = real.custom_id
    await harness.restart(signing_key="old-deploy-signing-key")
    board = await _wait_resumed_board(harness, thread.id, before["board_id"])
    result = await harness.alice.click_custom_id(board, old_id)
    blob = _visible(harness.alice, result)
    assert _EXPIRED in blob, (
        f"old deploy signing key: expected expired notice, got:\n{blob}"
    )
    after = await _match_fingerprint(harness, thread.id)
    assert after["status"] == "live"
    assert after["move_sources"] == before["move_sources"]

    tile = tile_button(board, 0, 0)
    await harness.alice.click(board, custom_id=tile.custom_id)
    moved = await _match_fingerprint(harness, thread.id)
    assert moved["status"] == "live"
    assert "tile_00" in moved["move_sources"]
    assert moved["tile_disabled"]["tile_00"] is True


async def test_custom_id_copied_onto_other_match_is_rejected(
    harness: BotHarness,
) -> None:
    thread_a = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    thread_b = await start_match(
        harness, "tictactoe", creator=harness.carol, joiners=[harness.dave]
    )
    before_a = await _match_fingerprint(harness, thread_a.id)
    before_b = await _match_fingerprint(harness, thread_b.id)
    board_a = harness.discord.get_message(before_a["board_id"])
    board_b = harness.discord.get_message(before_b["board_id"])
    assert board_a is not None and board_b is not None
    stolen = tile_button(board_a, 0, 0)
    assert stolen.custom_id

    result = await harness.carol.click_custom_id(
        board_b, stolen.custom_id, channel_id=thread_b.id
    )
    blob = _visible(harness.carol, result)
    assert _NOT_A_PLAYER in blob or _EXPIRED in blob, blob
    assert await _match_fingerprint(harness, thread_a.id) == before_a
    assert await _match_fingerprint(harness, thread_b.id) == before_b


async def test_signed_custom_id_only_acts_on_its_own_match(
    harness: BotHarness,
) -> None:
    thread_a = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    thread_b = await start_match(
        harness, "tictactoe", creator=harness.carol, joiners=[harness.dave]
    )
    before_a = await _match_fingerprint(harness, thread_a.id)
    before_b = await _match_fingerprint(harness, thread_b.id)
    board_a = harness.discord.get_message(before_a["board_id"])
    board_b = harness.discord.get_message(before_b["board_id"])
    assert board_a is not None and board_b is not None
    stolen = tile_button(board_a, 0, 0)
    assert stolen.custom_id

    result = await harness.alice.click_custom_id(
        board_b, stolen.custom_id, channel_id=thread_b.id
    )
    blob = _visible(harness.alice, result)
    after_a = await _match_fingerprint(harness, thread_a.id)
    after_b = await _match_fingerprint(harness, thread_b.id)
    assert after_b["status"] == before_b["status"]
    assert after_b["move_sources"] == before_b["move_sources"]
    assert after_b["tile_disabled"] == before_b["tile_disabled"]
    a_applied = after_a["move_sources"] != before_a["move_sources"]
    if a_applied:
        seats = await harness.player_seats(before_a["id"])
        alice_seat = seats[harness.alice.id]
        moves = await harness.moves(before_a["id"])
        tile_moves = [m for m in moves if str(m["source"]).startswith("tile_")]
        assert [m["source"] for m in tile_moves] == ["tile_00"]
        assert int(tile_moves[0]["actor_seat"]) == alice_seat
        assert after_a["status"] == "live"
    else:
        assert (
            _NOT_A_PLAYER in blob
            or _EXPIRED in blob
            or "not allowed" in blob.lower()
            or "cannot act" in blob.lower()
        ), blob
        assert after_a["move_sources"] == before_a["move_sources"]
        assert after_a["tile_disabled"] == before_a["tile_disabled"]

    outsider = await harness.carol.click_custom_id(
        board_a, stolen.custom_id, channel_id=thread_a.id
    )
    outsider_blob = _visible(harness.carol, outsider)
    assert _NOT_A_PLAYER in outsider_blob or _EXPIRED in outsider_blob, outsider_blob
    still_b = await _match_fingerprint(harness, thread_b.id)
    assert still_b["move_sources"] == after_b["move_sources"]
    assert still_b["tile_disabled"] == after_b["tile_disabled"]
    still_a = await _match_fingerprint(harness, thread_a.id)
    assert still_a["move_sources"] == after_a["move_sources"]
    assert still_a["tile_disabled"] == after_a["tile_disabled"]


async def test_non_player_and_non_creator_actions_rejected(
    harness: BotHarness,
) -> None:
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    lobby = find_message(
        harness.discord.messages_in(harness.games_channel_id),
        button_label="Join",
    )
    await harness.bob.click(lobby, label="Join")
    lobby = harness.discord.get_message(int(lobby["id"]))
    assert lobby is not None
    lobby_id = int(lobby["id"])

    result = await harness.carol.click(lobby, label="Settings")
    blob = _visible(harness.carol, result)
    assert _NOT_IN_LOBBY in blob, blob
    lobby = harness.discord.get_message(lobby_id)
    assert lobby is not None
    assert any((b.label or "") == "Ready" for b in buttons(lobby))
    assert "Lobby has been closed" not in text(lobby)

    settings = await harness.alice.click(lobby, label="Settings")
    settings_view = settings.message
    assert settings_view is not None
    settings_view = (
        harness.discord.get_message(int(settings_view["id"])) or settings_view
    )
    end_btn = next(
        (b for b in buttons(settings_view) if (b.label or "") == "End Lobby"),
        None,
    )
    assert end_btn is not None and end_btn.custom_id, text(settings_view)
    result = await harness.bob.click_custom_id(settings_view, end_btn.custom_id)
    blob = _visible(harness.bob, result)
    assert _CREATOR_ONLY in blob, blob
    lobby = harness.discord.get_message(lobby_id)
    assert lobby is not None
    assert any((b.label or "") == "Ready" for b in buttons(lobby))
    assert "Lobby has been closed" not in text(lobby)

    kick = await harness.bob.slash(
        "strife", subcommand="lobby kick", user=str(harness.alice.id)
    )
    blob = _visible(harness.bob, kick)
    assert _CREATOR_ONLY in blob, blob
    lobby = harness.discord.get_message(lobby_id)
    assert lobby is not None
    roster = text(lobby)
    assert harness.alice.mention in roster or harness.alice.name in roster
    assert harness.bob.mention in roster or harness.bob.name in roster

    await harness.alice.click(lobby, label="Ready")
    lobby = harness.discord.get_message(lobby_id)
    assert lobby is not None
    await harness.bob.click(lobby, label="Ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="game thread was not created after both players readied",
    )
    thread = harness.thread_for(harness.games_channel_id, name_contains="Tic-Tac-Toe")
    before = await _match_fingerprint(harness, thread.id)
    board = harness.discord.get_message(before["board_id"])
    assert board is not None
    tile = tile_button(board, 0, 0)
    result = await harness.carol.click(board, custom_id=tile.custom_id)
    blob = _visible(harness.carol, result)
    assert _NOT_A_PLAYER in blob, blob
    after = await _match_fingerprint(harness, thread.id)
    assert after == before
    assert after["status"] == "live"
    assert after["move_sources"] == []


async def test_cross_guild_replay_profile_and_replay_owner_binding(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    match = await _play_tictactoe_win(harness, thread.id)
    code = match["code"]

    opened = await harness.alice.slash(
        "strife", subcommand="replay", match=code, channel=harness.games_channel_id
    )
    replay_payloads = [
        p for p in (opened.message, *opened.followups, *harness.alice.ephemerals()) if p
    ]
    replay_msg = next(
        (p for p in reversed(replay_payloads) if any(buttons(p))),
        None,
    )
    assert replay_msg is not None, "alice's replay had no controls"
    next_btn = next(
        (
            b
            for b in buttons(replay_msg)
            if not b.disabled
            and b.custom_id
            and ((b.source or "") == "next" or (b.label or "") == "Next")
        ),
        None,
    )
    assert next_btn is not None, "\n".join(text(p) for p in replay_payloads)
    hijack = await harness.bob.click_custom_id(replay_msg, next_btn.custom_id)
    blob = _visible(harness.bob, hijack)
    assert _REPLAY_OWNER in blob, blob
    alice_replay = harness.discord.get_message(int(replay_msg["id"]))
    assert alice_replay is not None
    assert "Action " in text(alice_replay)
    assert any(
        (b.source or "") == "next" and not b.disabled for b in buttons(alice_replay)
    )

    home_profile = await harness.alice.slash(
        "strife", subcommand="profile", channel=harness.games_channel_id
    )
    home_blob = _visible(harness.alice, home_profile)
    assert code in home_blob or "Wins" in home_blob, home_blob
    assert "1" in home_blob

    other = await harness.add_guild("Other Server", users=[harness.alice, harness.bob])
    away_replay = await harness.alice.slash(
        "strife",
        subcommand="replay",
        match=code,
        channel=other.games_channel_id,
    )
    away_blob = _visible(harness.alice, away_replay)
    assert _MATCH_NOT_FOUND in away_blob, away_blob
    assert code not in away_blob

    choices = await harness.alice.autocomplete(
        "strife",
        focused="match",
        subcommand="replay",
        channel=other.games_channel_id,
    )
    values = {str(c.get("value") or "") for c in choices}
    assert code not in values

    away_profile = await harness.alice.slash(
        "strife", subcommand="profile", channel=other.games_channel_id
    )
    profile_blob = _visible(harness.alice, away_profile)
    assert code not in profile_blob, profile_blob
    assert _NO_MATCHES in profile_blob or "0" in profile_blob, profile_blob

    still = await harness.db.fetchrow(
        "SELECT status, guild_id FROM matches WHERE code = $1", code
    )
    assert still is not None
    assert still["status"] == "completed"
    assert still["guild_id"] == harness.guild_id


async def test_owner_only_admin_text_commands_refused_for_non_owners(
    harness: BotHarness,
) -> None:
    channel = harness.games_channel_id
    before_ids = {int(m["id"]) for m in harness.discord.messages_in(channel)}
    ttt_before = harness.bot.game_registry.contains("tictactoe")
    match_count = await harness.db.fetchval("SELECT count(*) FROM matches")

    await harness.alice.say(channel, "strife/sync")
    await harness.alice.say(channel, "strife/uninstall tictactoe confirm")
    await harness.alice.say(channel, "strife/dbreset confirm")

    after = harness.discord.messages_in(channel)
    new_bot = [m for m in after if int(m["id"]) not in before_ids]
    joined = "\n".join(text(m) for m in new_bot)
    assert "Globally synced" not in joined
    assert "Uninstalled" not in joined
    assert "Database reset" not in joined
    assert harness.bot.game_registry.contains("tictactoe") is ttt_before
    assert await harness.db.fetchval("SELECT count(*) FROM matches") == match_count

    await harness.owner.say(channel, "strife/plugins")
    replies = [
        m
        for m in harness.discord.messages_in(channel)
        if int(m["id"]) not in before_ids
    ]
    owner_blob = "\n".join(text(m) for m in replies)
    assert "Plugins:" in owner_blob, owner_blob


async def test_guild_only_slash_in_dm_is_rejected(harness: BotHarness) -> None:
    try:
        dm_id = _ensure_dm_channel(harness, harness.alice)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"HARNESS: cannot create a DM channel ({exc})")
    try:
        result = await harness.alice.slash("play", game="tictactoe", channel=dm_id)
    except AssertionError as exc:
        pytest.skip(f"HARNESS: DM slash interactions are not dispatchable ({exc})")
    blob = _visible(harness.alice, result)
    assert _GUILD_ONLY in blob, blob
    assert await harness.db.fetchval("SELECT count(*) FROM matches") == 0
    assert harness.discord.newest_thread(harness.games_channel_id) is None
    public = harness.discord.messages_in(harness.games_channel_id)
    assert not any((b.label or "") == "Join" for m in public for b in buttons(m)), (
        "a guild lobby was created from a DM /play"
    )


async def test_autocomplete_notice_submitted_as_value_does_not_run_command(
    harness: BotHarness,
) -> None:
    choices = await harness.alice.autocomplete(
        "strife", focused="match", subcommand="replay"
    )
    notice = next(
        (c for c in choices if str(c.get("value") or "").startswith(NOTICE_PREFIX)),
        None,
    )
    assert notice is not None, f"expected a notice choice, got {choices!r}"
    value = str(notice["value"])
    result = await harness.alice.slash(
        "strife", subcommand="replay", match=value, channel=harness.games_channel_id
    )
    blob = _visible(harness.alice, result)
    assert _NOTICE_NO_REPLAYS in blob, blob
    assert _MATCH_NOT_FOUND not in blob
    assert "Action " not in blob
    assert await harness.db.fetchval("SELECT count(*) FROM matches") == 0
