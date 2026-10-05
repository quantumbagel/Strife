"""End-to-end informational and settings slash commands."""

from __future__ import annotations

import re

import pytest

from strife import __platform_version__, __version__
from strife.engine.platform import PLATFORM_VERSION
from tests.harness.bot import BotHarness
from tests.harness.driver import start_match
from tests.harness.fake_discord import InteractionResult
from tests.harness.render import buttons, find_message, selects, text, walk_components
from tests.harness.users import FakeUser

pytestmark = pytest.mark.e2e

_WIN_ALICE = (
    (0, 0),
    (1, 0),
    (1, 1),
    (2, 0),
    (2, 2),
)
_WIN_BOB = (
    (0, 0),
    (1, 0),
    (0, 1),
    (1, 1),
    (2, 0),
    (1, 2),
)
_TRACE_MARKERS = ("Traceback", 'File "', "Traceback (most recent call last)")
_ENABLED_CATALOG = (
    "Tic-Tac-Toe",
    "Mafia",
    "Connect Four",
    "Liar's Dice",
    "Spyfall",
    "Coup",
    "Chess",
)
_CODE_RE = re.compile(r"#([2-9A-HJ-NP-Z]{6})")


def _shown(user: FakeUser, result: InteractionResult) -> dict:
    """Return the live payload for an interaction's original or followup message."""
    candidates: list[dict] = []
    if result.message is not None:
        candidates.append(result.message)
    candidates.extend(result.followups)
    for payload in reversed(candidates):
        current = user.harness.discord.get_message(int(payload["id"]))
        if current is not None:
            return current
    ephemerals = user.ephemerals()
    if ephemerals:
        return ephemerals[-1]
    raise AssertionError("interaction produced no visible message")


def _blob(user: FakeUser, result: InteractionResult) -> str:
    payloads = [p for p in (result.message, *result.followups) if p]
    if not payloads:
        payloads = user.ephemerals()[-2:]
    return "\n".join(text(p) for p in payloads)


def _assert_no_traceback(*blobs: str) -> None:
    joined = "\n".join(blobs)
    for marker in _TRACE_MARKERS:
        assert marker not in joined, joined


def _button(
    message: dict,
    *,
    source: str | None = None,
    label: str | None = None,
    label_prefix: str | None = None,
):
    for button in buttons(message):
        if source is not None and button.source != source:
            continue
        if label is not None and (button.label or "") != label:
            continue
        if label_prefix is not None and not (button.label or "").startswith(
            label_prefix
        ):
            continue
        return button
    raise AssertionError(
        f"no button source={source!r} label={label!r} prefix={label_prefix!r} "
        f"available={[b.label for b in buttons(message)]}"
    )


def _refresh(harness: BotHarness, message: dict) -> dict:
    current = harness.discord.get_message(int(message["id"]))
    assert current is not None, "message disappeared"
    return current


def _modal_value(modal: dict, value: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for item in walk_components(modal.get("components") or []):
        if int(item.get("type") or 0) == 4 and item.get("custom_id"):
            fields[str(item["custom_id"])] = value
    if not fields:
        raise AssertionError(f"modal has no text inputs: {modal}")
    return fields


def _match_codes(blob: str) -> list[str]:
    return _CODE_RE.findall(blob)


def _board_in_thread(harness: BotHarness, thread_id: int) -> dict:
    for message in reversed(harness.discord.messages_in(thread_id)):
        tiles = [b for b in buttons(message) if (b.source or "").startswith("tile_")]
        if len(tiles) == 9:
            return message
    raise AssertionError(f"no 3x3 board in thread {thread_id}")


async def _click_tile(
    harness: BotHarness, user: FakeUser, board: dict, col: int, row: int
) -> dict:
    tile = next(
        b for b in buttons(board) if b.source == f"tile_{col}{row}" and b.custom_id
    )
    await user.click(board, custom_id=tile.custom_id)
    updated = harness.discord.get_message(int(board["id"]))
    assert updated is not None
    return updated


async def _play_tictactoe(
    harness: BotHarness,
    moves: tuple[tuple[int, int], ...],
    *,
    creator: FakeUser | None = None,
    joiner: FakeUser | None = None,
) -> dict:
    creator = creator or harness.alice
    joiner = joiner or harness.bob
    thread = await start_match(harness, "tictactoe", creator=creator, joiners=[joiner])
    board = _board_in_thread(harness, thread.id)
    actors = (creator, joiner)
    for i, (col, row) in enumerate(moves):
        board = await _click_tile(harness, actors[i % 2], board, col, row)
    await harness.wait_for(
        lambda: (
            "won" in text(harness.discord.get_message(int(board["id"])) or {}).lower()
        ),
        message="tictactoe never showed a winner",
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    assert row["status"] == "completed"
    return row


async def _forfeit_tictactoe(harness: BotHarness) -> dict:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )

    async def _live() -> bool:
        row = await harness.match_row(thread_id=thread.id)
        return row is not None and row["status"] == "live"

    await harness.wait_for(_live, message="forfeit target never went live")
    await harness.alice.slash("strife", subcommand="forfeit", channel=thread.id)

    async def _done() -> bool:
        row = await harness.match_row(thread_id=thread.id)
        return row is not None and row["status"] != "live"

    await harness.wait_for(_done, message="forfeit did not end the match")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    return row


async def _start_chess_alice_white(harness: BotHarness):
    await harness.alice.slash("play", game="chess", channel=harness.games_channel_id)
    lobby = find_message(
        harness.discord.messages_in(harness.games_channel_id),
        button_label="Join",
    )
    await harness.alice.slash(
        "strife",
        subcommand="lobby option",
        key="color",
        value="white",
        channel=harness.games_channel_id,
    )
    lobby = harness.discord.get_message(int(lobby["id"]))
    assert lobby is not None
    await harness.bob.click(lobby, label="Join")
    lobby = harness.discord.get_message(int(lobby["id"]))
    assert lobby is not None
    await harness.alice.click(lobby, label="Ready")
    lobby = harness.discord.get_message(int(lobby["id"]))
    assert lobby is not None
    await harness.bob.click(lobby, label="Ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="chess thread was not created",
    )
    return harness.thread_for(harness.games_channel_id, name_contains="Chess")


def _add_text_channel(harness: BotHarness, name: str):
    channel = harness.discord.add_text_channel(harness.guild_id, name)
    harness.bot._connection.parse_channel_create(channel.payload(harness.discord))
    return channel


async def test_profile_self_and_other_records_paging_and_jump(
    harness: BotHarness,
) -> None:
    alice_win = await _play_tictactoe(harness, _WIN_ALICE)
    bob_win = await _play_tictactoe(harness, _WIN_BOB)
    extra = [await _forfeit_tictactoe(harness) for _ in range(5)]

    tallies: dict[int, dict[str, int]] = {}
    for row in await harness.db.fetch(
        """
        SELECT mp.user_id, mp.result, count(*)::int AS n
        FROM match_players mp
        JOIN matches m ON m.id = mp.match_id
        WHERE m.game_key = 'tictactoe' AND NOT mp.is_bot
        GROUP BY mp.user_id, mp.result
        """
    ):
        tallies.setdefault(row["user_id"], {})[row["result"]] = row["n"]
    # Alice won one, lost one played-out game, then forfeited five (bob wins those).
    assert tallies[harness.alice.id].get("win") == 1
    assert tallies[harness.alice.id].get("loss") == 6
    assert tallies[harness.bob.id].get("win") == 6
    assert tallies[harness.bob.id].get("loss") == 1

    self_view = await harness.alice.slash("strife", subcommand="profile")
    shown = _shown(harness.alice, self_view)
    blob = text(shown)
    assert harness.alice.name in blob
    assert "**1** Wins" in blob
    assert "**6** Losses" in blob
    assert "7 played" in blob
    assert "page 1/2" in blob
    assert alice_win["code"] in blob or bob_win["code"] in blob
    page1_codes = set(_match_codes(blob))
    assert page1_codes
    next_btn = _button(shown, label="Next")
    assert not next_btn.disabled
    assert _button(shown, label="Prev").disabled

    await harness.alice.click(shown, custom_id=next_btn.custom_id)
    shown = _refresh(harness, shown)
    page2 = text(shown)
    assert "page 2/2" in page2
    page2_codes = set(_match_codes(page2))
    assert page2_codes
    assert page2_codes != page1_codes
    assert _button(shown, label="Next").disabled
    assert not _button(shown, label="Prev").disabled

    await harness.alice.click(shown, label="Prev")
    shown = _refresh(harness, shown)
    assert "page 1/2" in text(shown)
    assert set(_match_codes(text(shown))) == page1_codes

    jump = await harness.alice.click(
        shown, custom_id=_button(shown, label_prefix="Page ").custom_id
    )
    assert jump.modal, "profile page jump did not open a modal"
    await harness.alice.submit_modal(jump, **_modal_value(jump.modal, "2"))
    shown = _refresh(harness, shown)
    jumped = text(shown)
    assert "page 2/2" in jumped
    assert set(_match_codes(jumped)) == page2_codes

    other = await harness.alice.slash("strife", subcommand="profile", user=harness.bob)
    other_blob = text(_shown(harness.alice, other))
    assert harness.bob.name in other_blob
    assert "**6** Wins" in other_blob
    assert "**1** Losses" in other_blob
    assert extra[-1]["code"] in other_blob or extra[0]["code"] in other_blob
    filtered = await harness.alice.slash(
        "strife", subcommand="profile", game="tictactoe"
    )
    assert "Tic-Tac-Toe" in text(_shown(harness.alice, filtered))


async def test_replay_list_open_step_bounds_and_jump(harness: BotHarness) -> None:
    match = await _play_tictactoe(harness, _WIN_ALICE)
    code = match["code"]

    choices = await harness.alice.autocomplete(
        "strife", focused="match", subcommand="replay"
    )
    values = {str(c.get("value") or "") for c in choices}
    names = " ".join(str(c.get("name") or "") for c in choices)
    assert code in values or code in names, choices

    result = await harness.alice.slash("strife", subcommand="replay", match=code)
    view = _shown(harness.alice, result)
    blob = text(view)
    assert code in blob
    assert "Tic-Tac-Toe" in blob
    assert "Action 1/" in blob
    first = _button(view, label="First")
    prev = _button(view, label="Prev")
    nxt = _button(view, label="Next")
    last = _button(view, label="Last")
    assert first.disabled
    assert prev.disabled
    assert not nxt.disabled
    assert not last.disabled

    await harness.alice.click(view, custom_id=nxt.custom_id)
    view = _refresh(harness, view)
    assert "Action 2/" in text(view)
    assert not _button(view, label="First").disabled
    assert not _button(view, label="Prev").disabled

    await harness.alice.click(view, label="Last")
    view = _refresh(harness, view)
    last_blob = text(view)
    total = re.search(r"Action (\d+)/(\d+)", last_blob)
    assert total is not None, last_blob
    assert total.group(1) == total.group(2)
    assert _button(view, label="Next").disabled
    assert _button(view, label="Last").disabled
    assert not _button(view, label="First").disabled

    await harness.alice.click(view, label="First")
    view = _refresh(harness, view)
    assert "Action 1/" in text(view)
    assert _button(view, label="First").disabled
    assert _button(view, label="Prev").disabled

    jump = await harness.alice.click(
        view, custom_id=_button(view, label_prefix="Action ").custom_id
    )
    assert jump.modal, "replay jump did not open a modal"
    await harness.alice.submit_modal(jump, **_modal_value(jump.modal, total.group(2)))
    view = _refresh(harness, view)
    jumped = text(view)
    again = re.search(r"Action (\d+)/(\d+)", jumped)
    assert again is not None, jumped
    assert again.group(1) == again.group(2)

    missing = await harness.alice.slash("strife", subcommand="replay", match="NOPE12")
    missing_blob = _blob(harness.alice, missing)
    assert "Match not found" in missing_blob
    _assert_no_traceback(missing_blob, jumped, blob)


async def test_replay_chess_board_image_does_not_crash(harness: BotHarness) -> None:
    thread = await _start_chess_alice_white(harness)

    async def _live() -> bool:
        row = await harness.match_row(thread_id=thread.id)
        return (
            row is not None
            and row["status"] == "live"
            and bool(harness.thread_messages(thread.id))
        )

    await harness.wait_for(_live, timeout=12.0, message="chess match did not go live")
    await harness.alice.slash("chess", subcommand="move", move="e4", channel=thread.id)
    await harness.alice.slash("strife", subcommand="forfeit", channel=thread.id)

    async def _ended() -> bool:
        row = await harness.match_row(thread_id=thread.id)
        return row is not None and row["status"] != "live"

    await harness.wait_for(_ended, message="chess forfeit did not end the match")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    result = await harness.alice.slash("strife", subcommand="replay", match=row["code"])
    view = _shown(harness.alice, result)
    blob = text(view)
    _assert_no_traceback(blob)
    assert row["code"] in blob
    assert "Chess" in blob
    assert "Action " in blob
    stored = harness.discord.messages[int(view["id"])]
    if stored.attachment_filenames:
        assert any(
            name.lower().endswith(".png") for name in stored.attachment_filenames
        ), stored.attachment_filenames


async def test_catalog_lists_games_details_play_now_and_paging(
    harness: BotHarness,
) -> None:
    result = await harness.alice.slash("strife", subcommand="catalog")
    view = _shown(harness.alice, result)
    blob = text(view)
    assert "Game Catalog" in blob or "game(s) available" in blob
    assert "7 game(s) available" in blob
    assert "API Test" not in blob
    assert "Play Now" in " ".join(b.label or "" for b in buttons(view))
    first_page_names = [name for name in _ENABLED_CATALOG if name in blob]
    assert first_page_names, blob
    assert any(token in blob for token in ("2", "4-12", "2-6", "3-8")), blob

    next_btn = _button(view, label="Next")
    assert not next_btn.disabled
    await harness.alice.click(view, custom_id=next_btn.custom_id)
    view = _refresh(harness, view)
    page2 = text(view)
    assert page2 != blob
    assert any((b.label or "").startswith("Page 2/") for b in buttons(view)), [
        b.label for b in buttons(view)
    ]
    second_names = [name for name in _ENABLED_CATALOG if name in page2]
    assert second_names
    assert set(second_names) != set(first_page_names)

    await harness.alice.click(view, label="Prev")
    view = _refresh(harness, view)
    assert first_page_names[0] in text(view)

    jump = await harness.alice.click(
        view, custom_id=_button(view, label_prefix="Page ").custom_id
    )
    assert jump.modal
    await harness.alice.submit_modal(jump, **_modal_value(jump.modal, "3"))
    view = _refresh(harness, view)
    page3 = text(view)
    last_names = [name for name in _ENABLED_CATALOG if name in page3]
    assert last_names, page3
    assert set(last_names) != set(first_page_names)

    catalog = await harness.alice.slash("strife", subcommand="catalog")
    view = _shown(harness.alice, catalog)
    play = next(
        b for b in buttons(view) if (b.label or "") == "Play Now" and b.custom_id
    )
    await harness.alice.click(view, custom_id=play.custom_id)
    lobby = find_message(
        harness.discord.messages_in(harness.games_channel_id),
        button_label="Join",
    )
    lobby_blob = text(lobby)
    assert any(name in lobby_blob for name in _ENABLED_CATALOG)
    how_to = [b for b in buttons(lobby) if (b.label or "") == "How to Play"]
    assert how_to, "lobby from catalog Play Now should offer How to Play"
    assert how_to[0].url


async def test_about_versions_and_changelog_paging(harness: BotHarness) -> None:
    result = await harness.alice.slash("strife", subcommand="about")
    view = _shown(harness.alice, result)
    blob = text(view)
    assert f"Platform {__platform_version__}" in blob
    assert f"Bot {__version__}" in blob
    assert "Strife" in blob

    await harness.alice.click(view, label="Changes")
    view = _refresh(harness, view)
    changes = text(view)
    assert "Changes" in changes
    assert "Bot" in changes
    assert "Platform" in changes

    await harness.alice.click(view, label="Bot")
    view = _refresh(harness, view)
    bot_page = text(view)
    nxt = _button(view, label="Next")
    assert not nxt.disabled, "bot changelog should span more than one page"
    await harness.alice.click(view, custom_id=nxt.custom_id)
    view = _refresh(harness, view)
    bot_page2 = text(view)
    assert bot_page2 != bot_page
    assert not _button(view, label="Prev").disabled
    assert __version__ in f"{bot_page}\n{bot_page2}"

    await harness.alice.click(view, label="Prev")
    view = _refresh(harness, view)
    assert __version__ in f"{text(view)}\n{bot_page2}"

    await harness.alice.click(view, label="Platform")
    view = _refresh(harness, view)
    platform_blob = text(view)
    assert PLATFORM_VERSION in platform_blob or __platform_version__ in platform_blob


async def test_server_settings_admin_sets_channel_member_refused(
    harness: BotHarness,
) -> None:
    refused = await harness.alice.slash("strife", subcommand="server")
    refused_blob = _blob(harness.alice, refused)
    assert "Administrator" in refused_blob
    _assert_no_traceback(refused_blob)

    tables = _add_text_channel(harness, "tables")
    opened = await harness.owner.slash("strife", subcommand="server")
    view = _shown(harness.owner, opened)
    assert (
        "Server Settings" in text(view) or "default lobby channel" in text(view).lower()
    )
    assert "No default lobby channel is set." in text(
        view
    ) or "Default lobby channel" in text(view)
    channel_select = next(
        s
        for s in selects(view)
        if s.source == "channel"
        or (s.placeholder or "").startswith("Select default lobby channel")
    )
    picked = await harness.owner.select(
        view, [str(tables.id)], custom_id=channel_select.custom_id
    )
    updated = _shown(harness.owner, picked)
    success = "\n".join(
        (
            text(updated),
            _blob(harness.owner, picked),
            "\n".join(text(m) for m in harness.owner.ephemerals()[-4:]),
        )
    )
    assert f"<#{tables.id}>" in success
    assert "Default channel set" in success or "default to posting" in success.lower()
    stored = await harness.db.fetchval(
        "SELECT default_channel_id FROM guilds WHERE guild_id = $1",
        harness.guild_id,
    )
    assert stored == tables.id

    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    await harness.wait_for(
        lambda: any(
            (b.label or "") == "Join"
            for m in harness.discord.messages_in(tables.id)
            for b in buttons(m)
        ),
        message="lobby was not posted in the configured default channel",
    )
    assert not any(
        (b.label or "") == "Join"
        for m in harness.discord.messages_in(harness.games_channel_id)
        for b in buttons(m)
    )
    posted = find_message(harness.discord.messages_in(tables.id), button_label="Join")
    assert "Tic-Tac-Toe" in text(posted)


async def test_chess_slash_command_in_match_and_refusals(harness: BotHarness) -> None:
    outside = await harness.alice.slash(
        "chess", subcommand="move", move="e4", channel=harness.games_channel_id
    )
    outside_blob = _blob(harness.alice, outside)
    assert "No active game in this channel" in outside_blob
    _assert_no_traceback(outside_blob)

    ttt = await start_match(
        harness, "tictactoe", creator=harness.carol, joiners=[harness.dave]
    )
    wrong = await harness.alice.slash(
        "chess", subcommand="move", move="e4", channel=ttt.id
    )
    wrong_blob = _blob(harness.alice, wrong)
    assert "That command is for a different game" in wrong_blob
    _assert_no_traceback(wrong_blob)

    thread = await _start_chess_alice_white(harness)

    async def _live() -> bool:
        row = await harness.match_row(thread_id=thread.id)
        return (
            row is not None
            and row["status"] == "live"
            and bool(harness.thread_messages(thread.id))
        )

    await harness.wait_for(_live, timeout=12.0, message="chess match did not go live")

    spectator = await harness.carol.slash(
        "chess", subcommand="move", move="e4", channel=thread.id
    )
    spec_blob = _blob(harness.carol, spectator)
    assert "You are not a player in this game" in spec_blob
    _assert_no_traceback(spec_blob)

    waiting = await harness.bob.slash(
        "chess", subcommand="move", move="e5", channel=thread.id
    )
    waiting_blob = _blob(harness.bob, waiting)
    assert "You cannot act right now" in waiting_blob
    _assert_no_traceback(waiting_blob)

    played = await harness.alice.slash(
        "chess", subcommand="move", move="e4", channel=thread.id
    )
    played_blob = _blob(harness.alice, played)
    assert "Move submitted" in played_blob
    _assert_no_traceback(played_blob)

    async def _moved() -> bool:
        moves = await harness.moves(
            (await harness.match_row(thread_id=thread.id))["id"]
        )
        return any(
            row["source"] == "move"
            or "e4" in str(row["source"])
            or "e2e4" in str(row["source"])
            for row in moves
        )

    await harness.wait_for(
        _moved, timeout=8.0, message="chess slash move was not stored"
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    assert row["status"] == "live"
    assert row["game_key"] == "chess"


async def test_error_presentation_is_friendly_ephemeral(harness: BotHarness) -> None:
    unknown = await harness.alice.slash("play", game="not-a-game")
    unknown_blob = _blob(harness.alice, unknown)
    assert unknown.ephemeral
    assert "That game is not recognized" in unknown_blob
    assert "Traceback" not in unknown_blob
    replay = await harness.alice.slash("strife", subcommand="replay", match="!!!!!!")
    replay_blob = _blob(harness.alice, replay)
    assert "Match not found" in replay_blob
    _assert_no_traceback(unknown_blob, replay_blob)
    profile_game = await harness.alice.slash(
        "strife", subcommand="profile", game="nope"
    )
    profile_blob = _blob(harness.alice, profile_game)
    assert "That game is not recognized" in profile_blob
    _assert_no_traceback(profile_blob)
