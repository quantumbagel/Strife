"""Session edge paths: resume faults, I/O failures, stale clicks, finalize, writer, pool."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from pathlib import Path
from typing import Any

import asyncpg
import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import (
    assert_released,
    click_tile,
    forfeit,
    occupancy,
    start_match,
    wait_resumed,
    wait_source,
)
from tests.harness.planting import insert_move
from tests.harness.render import (
    all_public_text,
    buttons,
    find_lobby,
    find_message,
    selects,
    text,
    tictactoe_board,
    tile_button,
)

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

_WIN = ((0, 0), (1, 0), (1, 1), (2, 0), (2, 2))

_EDGES_TOML = """\
key = "edges"
version = "1.0.0"
platform_version = "3.2.0"
dependencies = []
"""

_EDGES_INIT = "from .game import Edges\nGAME = Edges\n"

# Tiny game used to reach query-files, form fields, until=all conceal+bots,
# until=any bot-only windows, and a handle_query exception.
_EDGES_GAME = r"""
from strife.engine import (
    BotRequest,
    BotSpec,
    GameContext,
    GameOutcome,
    Move,
    OptionType,
    PlayerCount,
    PlayerOrder,
    Result,
    SettingOption,
    TurnBasedGame,
    game_metadata_from,
)
from strife.presentation.components import (
    ActionRow,
    Button,
    ButtonStyle,
    LayoutView,
    Select,
    SelectChoice,
    ViewFile,
)
from strife.presentation.game_ui import add_controls, game_container, query_panel


@game_metadata_from(
    key="edges",
    name="Edges",
    summary="Harness game for session edge coverage.",
    description="Form, query-file, conceal-all, and bot-only until=any phases.",
    player_count=PlayerCount(minimum=2, maximum=3),
    player_order=PlayerOrder.CREATOR_FIRST,
    bots=(BotSpec("easy", "Picks the first legal source"),),
    settings=(
        SettingOption(
            key="mode",
            title="Mode",
            description="Which session path this match exercises.",
            type=OptionType.CHOICE,
            default="pass",
            choices=("pass", "form", "query", "conceal", "bots_any"),
        ),
    ),
)
class Edges(TurnBasedGame):
    def __init__(self, players, settings, rng):
        super().__init__(players, settings, rng)
        self.current = 0

    def apply_move(self, move: Move) -> None:
        return

    def _outcome(self) -> GameOutcome:
        winner = 0
        results = {
            p.seat: (Result.WIN if p.seat == winner else Result.LOSS)
            for p in self.players
        }
        return GameOutcome(
            results=results,
            summary={"winner": winner},
            description=f"{self.players[winner].mention} won",
            player_descriptions={
                p.seat: ("Won" if p.seat == winner else "Lost") for p in self.players
            },
        )

    def render(self, ctx, *, lead=None, prefix_emoji=None) -> LayoutView:
        view = LayoutView()
        container = game_container(ctx, lead=lead, prefix_emoji=prefix_emoji)
        row = ActionRow()
        mode = str(self.settings.get("mode") or "pass")
        if mode == "form":
            row.add_select(
                Select(
                    source="color",
                    form=True,
                    placeholder="Color",
                    choices=[
                        SelectChoice(label="Red", value="red"),
                        SelectChoice(label="Blue", value="blue"),
                    ],
                )
            )
            add_controls(container, ctx, row)
            row = ActionRow()
            row.add_button(Button(source="go", label="Go", style=ButtonStyle.PRIMARY))
        elif mode == "query":
            row.add_button(Button(source="peek", label="Peek", query=True))
            row.add_button(Button(source="boom", label="Boom", query=True))
            row.add_button(Button(source="pass", label="Pass", style=ButtonStyle.PRIMARY))
        elif mode == "conceal":
            row.add_button(Button(source="vote", label="Vote", style=ButtonStyle.PRIMARY))
        else:
            row.add_button(Button(source="pass", label="Pass", style=ButtonStyle.PRIMARY))
        add_controls(container, ctx, row)
        view.add_container(container)
        return view

    async def handle_query(self, seat, source, ctx) -> bool:
        if source == "boom":
            raise RuntimeError("query exploded")
        if source != "peek":
            return False
        view = query_panel(ctx, title="Peek", body="secret-file")
        view.files = [
            ViewFile(data=b"edge-secret", filename="edge.txt", description="secret")
        ]
        await ctx.respond_query(view)
        return True

    async def bot_move(self, request: BotRequest) -> Move:
        if str(self.settings.get("mode") or "") == "bots_any":
            raise RuntimeError("bot refused")
        source = "vote" if "vote" in request.sources else "pass"
        if "go" in request.sources:
            source = "go"
        return Move(actor_seat=request.seat, source=source, args={})

    async def play(self, ctx: GameContext) -> GameOutcome:
        mode = str(self.settings.get("mode") or "pass")
        seats = {p.seat for p in self.players}
        if mode == "conceal":
            await ctx.request_inputs(
                self.render(ctx, lead="Night"),
                actors=seats,
                sources={"vote"},
                until="all",
                conceal_actors=True,
            )
            return self._outcome()
        if mode == "bots_any":
            bots = {p.seat for p in self.players if p.is_bot}
            await ctx.request_inputs(
                self.render(ctx, lead="Bots"),
                actors=bots or seats,
                sources={"pass"},
                until="any",
            )
            return self._outcome()
        sources = {"go"} if mode == "form" else {"pass"}
        await self.take_turn(ctx, sources)
        return self._outcome()
"""


def _write_edges(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "plugin.toml").write_text(_EDGES_TOML, encoding="utf-8")
    (dest / "__init__.py").write_text(_EDGES_INIT, encoding="utf-8")
    (dest / "game.py").write_text(_EDGES_GAME, encoding="utf-8")


async def _boot_edges(boot, **kwargs) -> BotHarness:
    games = dict(kwargs.pop("games", {}) or {})
    games.setdefault("edges", {"enabled": True, "turn_timeout_seconds": 8})
    return await boot(plugins={"edges": _write_edges}, games=games, **kwargs)


async def _wait_abandoned(harness: BotHarness, match_id: int) -> Any:
    async def _done() -> bool:
        row = await harness.match_row(match_id=match_id)
        return row is not None and row["status"] != "live"

    await harness.wait_for(_done, timeout=15.0, message=f"match {match_id} stayed live")
    return await harness.match_row(match_id=match_id)


async def _bot_waiting_on_lock(harness: BotHarness) -> bool:
    rows = await harness.db.fetch(
        """
        SELECT 1 FROM pg_stat_activity
        WHERE datname = current_database()
          AND pid <> pg_backend_pid()
          AND wait_event_type = 'Lock'
        """
    )
    return bool(rows)


def _revision_custom_id(harness: BotHarness, message_id: int, source: str) -> str:
    stored = harness.discord.messages.get(int(message_id))
    if stored is None:
        raise AssertionError(f"message {message_id} missing")
    for revision in stored.revisions:
        for button in buttons(revision):
            if button.source == source and button.custom_id:
                return button.custom_id
    raise AssertionError(f"no older revision with source={source!r}")


# --- resume failures ----------------------------------------------------------


async def test_resume_thread_fetch_403_and_500_abandon(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    first_id = int(row["id"])
    first_thread = thread.id

    async def _hide_403(_url, _config, _plugins) -> None:
        harness.discord.delete_channel_silently(first_thread)
        harness.discord.fail_next("GET", "/channels/{channel_id}", status=403)

    await harness.restart(before_boot=_hide_403)
    abandoned = await _wait_abandoned(harness, first_id)
    assert abandoned["status"] == "abandoned"
    await assert_released(harness, harness.alice, harness.bob)

    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    second_id = int(row["id"])
    second_thread = thread.id

    async def _hide_500(_url, _config, _plugins) -> None:
        harness.discord.delete_channel_silently(second_thread)
        harness.discord.fail_next("GET", "/channels/{channel_id}", status=500)

    await harness.restart(before_boot=_hide_500)
    abandoned = await _wait_abandoned(harness, second_id)
    assert abandoned["status"] == "abandoned"
    await assert_released(harness, harness.alice, harness.bob)
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    find_message(harness.discord.messages_in(harness.games_channel_id), source="join")


async def test_resume_archived_unarchive_forbidden_then_recovers(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = tictactoe_board(harness, thread.id)
    board = await click_tile(harness.alice, board, 0, 0)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])
    thread_id = thread.id

    async def _archive_and_forbid(_url, _config, _plugins) -> None:
        stored = harness.discord.channels.get(thread_id)
        assert stored is not None
        stored.archived = True
        harness.discord.fail_next("PATCH", "/channels/{channel_id}", status=403)

    await harness.restart(before_boot=_archive_and_forbid)
    await harness.wait_for(
        lambda: any(
            (b.source or "").startswith("tile_") and not b.disabled
            for m in harness.thread_messages(thread_id)
            for b in buttons(m)
        ),
        timeout=8.0,
        message="board never became clickable after forbidden unarchive",
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    board = tictactoe_board(harness, thread_id)
    await click_tile(harness.bob, board, 1, 0)
    assert any(m["source"] == "tile_10" for m in await harness.moves(match_id))


async def test_resume_missing_messages_header_send_500_still_plays(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    board_id = int(row["board_message_id"] or 0)
    header_id = row["header_message_id"]

    async def _drop_and_fail_header(_url, _config, _plugins) -> None:
        for mid in (board_id, header_id):
            if not mid:
                continue
            stored = harness.discord.messages.get(int(mid))
            if stored is not None:
                stored.deleted = True
        harness.discord.fail_next("POST", "/channels/{channel_id}/messages", status=500)

    await harness.restart(before_boot=_drop_and_fail_header)
    await harness.wait_for(
        lambda: any(
            (b.source or "").startswith("tile_") and not b.disabled
            for m in harness.thread_messages(thread.id)
            for b in buttons(m)
        ),
        timeout=8.0,
        message="board was not recreated after missing messages + header 500",
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    board = tictactoe_board(harness, thread.id)
    await click_tile(harness.alice, board, 0, 0)
    assert any(m["source"] == "tile_00" for m in await harness.moves(match_id))


def _boards_in(harness: BotHarness, thread_id: int) -> list[int]:
    return [
        int(m["id"])
        for m in harness.thread_messages(thread_id)
        if any((b.source or "").startswith("tile_") for b in buttons(m))
    ]


async def _wait_board_clickable(harness: BotHarness, thread_id: int) -> None:
    await harness.wait_for(
        lambda: any(
            (b.source or "").startswith("tile_") and not b.disabled
            for m in harness.thread_messages(thread_id)
            for b in buttons(m)
        ),
        message="board never became clickable after resume",
    )


async def test_resume_message_fetch_500_keeps_board_403_recreates(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    old_board = int(row["board_message_id"] or 0)

    async def _fail_fetch_500(_url, _config, _plugins) -> None:
        harness.discord.fail_next(
            "GET", "/channels/{channel_id}/messages/{message_id}", status=500
        )

    # A 5xx says nothing about the board: retry and keep it, don't post another.
    await harness.restart(before_boot=_fail_fetch_500)
    await wait_resumed(harness, thread.id)
    await _wait_board_clickable(harness, thread.id)
    assert _boards_in(harness, thread.id) == [old_board]
    board = tictactoe_board(harness, thread.id)
    assert int(board["id"]) == old_board
    await click_tile(harness.alice, board, 0, 0)
    assert any(m["source"] == "tile_00" for m in await harness.moves(match_id))

    async def _fail_fetch_403(_url, _config, _plugins) -> None:
        harness.discord.fail_next(
            "GET", "/channels/{channel_id}/messages/{message_id}", status=403
        )

    # A 403 is definite: the board can't be read, so a fresh one is posted.
    await harness.restart(before_boot=_fail_fetch_403)
    await harness.wait_for(
        lambda: len(_boards_in(harness, thread.id)) == 2,
        message="board was not recreated after a 403 fetch",
    )
    await _wait_board_clickable(harness, thread.id)
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    board = tictactoe_board(harness, thread.id)
    assert int(board["id"]) != old_board
    await click_tile(harness.bob, board, 1, 0)
    assert any(m["source"] == "tile_10" for m in await harness.moves(match_id))


_THREAD_FETCH = ("GET", "/channels/{channel_id}")


async def _start_ttt_with_a_move(harness: BotHarness) -> tuple[Any, int, int]:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = tictactoe_board(harness, thread.id)
    await click_tile(harness.alice, board, 0, 0)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    return thread, int(row["id"]), int(row["board_message_id"] or 0)


async def _assert_still_live(
    harness: BotHarness, match_id: int, thread_id: int
) -> None:
    row = await harness.match_row(match_id=match_id)
    assert row is not None and row["status"] == "live", row and row["status"]
    blob = all_public_text(harness, thread_id)
    assert not harness.shows(blob, "match.interrupted"), blob


async def _click_shows(user, board: dict[str, Any], source: str, key: str) -> bool:
    result = await user.click(board, source=source)
    blob = "\n".join([result.text(), *(text(p) for p in user.ephemerals() if p)])
    return user.harness.shows(blob, key)


async def test_resume_transient_thread_fetch_is_retried(harness: BotHarness) -> None:
    thread, match_id, board_id = await _start_ttt_with_a_move(harness)

    async def _flaky(_url, _config, _plugins) -> None:
        harness.discord.auto_archive_thread(thread.id)
        harness.discord.fail_next(*_THREAD_FETCH, status=503)
        harness.discord.fail_next(*_THREAD_FETCH, status=429)

    await harness.restart(before_boot=_flaky)
    await wait_resumed(harness, thread.id)
    await _assert_still_live(harness, match_id, thread.id)
    board = harness.discord.get_message(board_id)
    assert board is not None
    await click_tile(harness.bob, board, 1, 0)
    assert any(m["source"] == "tile_10" for m in await harness.moves(match_id))


async def test_resume_outage_past_boot_defers_then_resumes(
    harness: BotHarness,
) -> None:
    thread, match_id, board_id = await _start_ttt_with_a_move(harness)

    async def _down(_url, _config, _plugins) -> None:
        harness.discord.auto_archive_thread(thread.id)
        harness.discord.fail_until_cleared(
            *_THREAD_FETCH, status=502, channel_id=thread.id
        )

    # restart() waits for lobbies to open, so returning at all means the
    # stuck match did not hold them closed.
    await harness.restart(before_boot=_down)
    assert harness.discord.sticky_fault_hits[_THREAD_FETCH] >= 3
    await _assert_still_live(harness, match_id, thread.id)

    await harness.carol.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    find_lobby(harness, source="join")

    board = harness.discord.get_message(board_id)
    assert board is not None
    assert await _click_shows(harness.bob, board, "tile_10", "errors.match_resuming")
    board = harness.discord.get_message(board_id)
    assert board is not None
    assert not tile_button(board, 1, 0).disabled, "waiting board was disabled"

    hits = harness.discord.sticky_fault_hits[_THREAD_FETCH]
    await harness.wait_for(
        lambda: harness.discord.sticky_fault_hits[_THREAD_FETCH] > hits,
        message="deferred match was not retried in the background",
    )
    await _assert_still_live(harness, match_id, thread.id)

    harness.discord.clear_fault(*_THREAD_FETCH)
    await wait_resumed(harness, thread.id)
    await _assert_still_live(harness, match_id, thread.id)
    board = harness.discord.get_message(board_id)
    assert board is not None
    await click_tile(harness.bob, board, 1, 0)
    assert any(m["source"] == "tile_10" for m in await harness.moves(match_id))


async def test_resume_late_with_player_in_another_lobby(harness: BotHarness) -> None:
    thread, match_id, board_id = await _start_ttt_with_a_move(harness)

    async def _down(_url, _config, _plugins) -> None:
        harness.discord.auto_archive_thread(thread.id)
        harness.discord.fail_until_cleared(
            *_THREAD_FETCH, status=500, channel_id=thread.id
        )

    await harness.restart(before_boot=_down)
    await _assert_still_live(harness, match_id, thread.id)
    # Bob isn't held by the waiting match, so he can queue elsewhere.
    await harness.bob.slash("play", game="tictactoe", channel=harness.games_channel_id)
    lobby = find_lobby(harness, source="join")
    lobby_loc = occupancy(harness, harness.bob.id)
    assert lobby_loc is not None and lobby_loc.kind == "lobby"
    # His waiting match is what /strife forfeit is about, not the lobby.
    waiting = await forfeit(harness.bob, harness.games_channel_id)
    assert harness.shows(waiting, "errors.match_resuming"), waiting

    harness.discord.clear_fault(*_THREAD_FETCH)
    await wait_resumed(harness, thread.id)
    await _assert_still_live(harness, match_id, thread.id)
    # The late resume holds Alice but doesn't pull Bob out of his lobby.
    alice_loc = occupancy(harness, harness.alice.id)
    assert alice_loc is not None and alice_loc.thread_id == thread.id
    bob_loc = occupancy(harness, harness.bob.id)
    assert bob_loc is not None and bob_loc.kind == "lobby", bob_loc
    assert bob_loc.thread_id == lobby_loc.thread_id
    assert find_lobby(harness, source="join")["id"] == lobby["id"]
    board = harness.discord.get_message(board_id)
    assert board is not None
    await click_tile(harness.bob, board, 1, 0)
    assert any(m["source"] == "tile_10" for m in await harness.moves(match_id))


async def test_resume_deferred_forfeit_says_resuming_until_resumed(
    harness: BotHarness,
) -> None:
    thread, match_id, _board_id = await _start_ttt_with_a_move(harness)
    busy = await harness.alice.slash(
        "play", game="connect_four", channel=harness.games_channel_id
    )
    assert harness.shows(busy.text(), "errors.already_in_session")
    assert any(b.source == "forfeit" and not b.disabled for b in buttons(busy.view()))
    prompt = await harness.alice.slash("strife", subcommand="forfeit")
    assert harness.shows(prompt.text(), "forfeit.title")

    async def _down(_url, _config, _plugins) -> None:
        harness.discord.auto_archive_thread(thread.id)
        harness.discord.fail_until_cleared(
            *_THREAD_FETCH, status=502, channel_id=thread.id
        )

    await harness.restart(before_boot=_down)
    await _assert_still_live(harness, match_id, thread.id)

    clicked = await harness.alice.click(busy.view(), source="forfeit")
    assert harness.shows(clicked.text(), "errors.match_resuming"), clicked.text()
    assert any(b.source == "forfeit" and not b.disabled for b in buttons(busy.view()))
    retry = await harness.alice.click(prompt.view(), source="confirm")
    assert harness.shows(retry.text(), "errors.match_resuming"), retry.text()
    assert any(b.source == "confirm" and not b.disabled for b in buttons(prompt.view()))
    for user, channel in (
        (harness.alice, thread.id),
        (harness.bob, harness.games_channel_id),
    ):
        reply = await forfeit(user, channel)
        assert harness.shows(reply, "errors.match_resuming"), reply
    # Someone with no match still hears they aren't in one.
    reply = await forfeit(harness.carol, harness.games_channel_id)
    assert harness.shows(reply, "errors.not_in_game"), reply
    await _assert_still_live(harness, match_id, thread.id)

    harness.discord.clear_fault(*_THREAD_FETCH)
    await wait_resumed(harness, thread.id)
    clicked = await harness.alice.click(busy.view(), source="forfeit")
    assert harness.shows(clicked.text(), "forfeit.title"), clicked.text()
    confirmed = await harness.alice.click(prompt.view(), source="confirm")
    assert harness.shows(confirmed.text(), "match.forfeited"), confirmed.text()
    await harness.wait_status(match_id, "abandoned", "completed")
    results = await harness.player_results(match_id)
    assert results[harness.alice.id] == "loss"
    assert results[harness.bob.id] == "win"
    await assert_released(harness, harness.alice, harness.bob)
    reply = await forfeit(harness.bob, harness.games_channel_id)
    assert harness.shows(reply, "errors.not_in_game"), reply


async def test_resume_deferred_slash_move_says_resuming(harness: BotHarness) -> None:
    thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"color": "white"},
    )
    await harness.alice.slash("chess", "move", channel=thread.id, move="e2e4")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])

    async def _played() -> list[str]:
        return [
            m["arguments"].get("move")
            for m in await harness.moves(match_id)
            if m["kind"] == "game" and m["actor_seat"] is not None
        ]

    assert await _played() == ["e2e4"]

    async def _down(_url, _config, _plugins) -> None:
        harness.discord.auto_archive_thread(thread.id)
        harness.discord.fail_until_cleared(
            *_THREAD_FETCH, status=502, channel_id=thread.id
        )

    await harness.restart(before_boot=_down)
    await _assert_still_live(harness, match_id, thread.id)

    waiting = await harness.bob.slash("chess", "move", channel=thread.id, move="e7e5")
    assert harness.shows(waiting.text(), "errors.match_resuming"), waiting.text()
    elsewhere = await harness.bob.slash(
        "chess", "move", channel=harness.games_channel_id, move="e7e5"
    )
    assert harness.shows(elsewhere.text(), "errors.no_game_in_channel")
    assert await _played() == ["e2e4"]

    harness.discord.clear_fault(*_THREAD_FETCH)
    await wait_resumed(harness, thread.id)
    await _assert_still_live(harness, match_id, thread.id)

    async def _bob_moves() -> bool:
        # The resume notice can land just before the turn reopens.
        reply = await harness.bob.slash("chess", "move", channel=thread.id, move="e7e5")
        if harness.shows(reply.text(), "common.cannot_act"):
            return False
        assert harness.shows(reply.text(), "game.move_submitted"), reply.text()
        return True

    await harness.wait_for(_bob_moves, message="resumed match never took the move")
    assert await _played() == ["e2e4", "e7e5"]


async def test_resume_thread_deleted_while_deferred_abandons(
    harness: BotHarness,
) -> None:
    thread, match_id, _board_id = await _start_ttt_with_a_move(harness)

    async def _down(_url, _config, _plugins) -> None:
        harness.discord.auto_archive_thread(thread.id)
        harness.discord.fail_until_cleared(
            *_THREAD_FETCH, status=500, channel_id=thread.id
        )

    await harness.restart(before_boot=_down)
    await _assert_still_live(harness, match_id, thread.id)
    waiting = await forfeit(harness.alice, harness.games_channel_id)
    assert harness.shows(waiting, "errors.match_resuming"), waiting
    harness.discord.user_delete_channel(thread.id)
    harness.discord.clear_fault(*_THREAD_FETCH)
    abandoned = await _wait_abandoned(harness, match_id)
    assert abandoned["status"] == "abandoned"
    await assert_released(harness, harness.alice, harness.bob)
    gone = await forfeit(harness.alice, harness.games_channel_id)
    assert harness.shows(gone, "errors.not_in_game"), gone
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    find_lobby(harness, source="join")


async def test_resume_db_failure_loading_moves_does_not_abandon(
    harness: BotHarness,
) -> None:
    thread, match_id, board_id = await _start_ttt_with_a_move(harness)
    lock = harness.db.transaction()

    async def _lock_moves(_url, _config, _plugins) -> None:
        # Resume-after-crash fixture: hold the moves table so the bot's
        # resume query blocks until the test kills its connection.
        await lock.start()
        await harness.db.execute("LOCK TABLE moves IN ACCESS EXCLUSIVE MODE")

    async def _waiting() -> bool:
        # pg_stat_activity is a per-transaction snapshot; the lock holds one open.
        await harness.db.execute("SELECT pg_stat_clear_snapshot()")
        return await _bot_waiting_on_lock(harness)

    try:
        # Returns once the boot-pass budget runs out: a stuck match must not
        # keep lobbies closed.
        await harness.restart(before_boot=_lock_moves)
        await harness.wait_for(
            _waiting,
            message="bot never queried moves for resume",
        )
        await _assert_still_live(harness, match_id, thread.id)
        board = harness.discord.get_message(board_id)
        assert board is not None
        assert await _click_shows(
            harness.bob, board, "tile_10", "errors.match_resuming"
        )

        killed = await harness.terminate_bot_backends()
        assert killed >= 1
        await harness.wait_for(
            _waiting,
            message="bot did not retry loading moves after the connection drop",
        )
        await _assert_still_live(harness, match_id, thread.id)
    finally:
        with suppress(Exception):
            await lock.rollback()

    await wait_resumed(harness, thread.id)
    await _assert_still_live(harness, match_id, thread.id)
    board = harness.discord.get_message(board_id)
    assert board is not None
    await click_tile(harness.bob, board, 1, 0)
    assert any(m["source"] == "tile_10" for m in await harness.moves(match_id))


async def test_resume_version_mismatch_abandons(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])

    async def _stale_version(_url, _config, _plugins) -> None:
        # Resume-after-crash fixture: stored version no longer matches the registry.
        await harness.db.execute(
            """
            UPDATE matches
            SET game_build = NULL, game_version = '0.0.0'
            WHERE id = $1
            """,
            match_id,
        )

    await harness.restart(before_boot=_stale_version)
    await harness.wait_for(
        lambda: harness.shows(all_public_text(harness, thread.id), "match.interrupted"),
        timeout=8.0,
        message="version-mismatch match was not interrupted",
    )
    abandoned = await harness.match_row(match_id=match_id)
    assert abandoned is not None and abandoned["status"] == "abandoned"
    await assert_released(harness, harness.alice, harness.bob)


async def test_resume_malformed_rows_bookkeeping_and_divergence(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = tictactoe_board(harness, thread.id)
    await click_tile(harness.alice, board, 0, 0)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    alice_seat = seats[harness.alice.id]

    # Resume-after-crash fixture: stored bookkeeping + a row that cannot replay.
    await harness.db.execute(
        "UPDATE matches SET started_at = NULL, turn_timeout_consequence = $2 WHERE id = $1",
        match_id,
        "not-a-consequence",
    )
    await insert_move(
        harness,
        match_id,
        source="bot_takeover",
        kind="system",
        actor_seat=None,
        arguments={},
    )
    await insert_move(
        harness,
        match_id,
        source="timeout_strike",
        kind="system",
        actor_seat=None,
        arguments={"seat": alice_seat, "count": 1},
    )
    await insert_move(
        harness,
        match_id,
        source="tile_11",
        kind="game",
        actor_seat=alice_seat,
    )

    await harness.restart()
    await harness.wait_for(
        lambda: harness.shows(all_public_text(harness, thread.id), "match.interrupted"),
        timeout=8.0,
        message="divergent stored log was not interrupted",
    )
    abandoned = await harness.match_row(match_id=match_id)
    assert abandoned is not None and abandoned["status"] == "abandoned"
    await assert_released(harness, harness.alice, harness.bob)


async def test_resume_log_already_ended_abandons(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    await insert_move(
        harness,
        match_id,
        source="game_end",
        kind="system",
        actor_seat=None,
        arguments={"reason": "interrupted", "cancelled": True},
    )
    await harness.restart()
    await harness.wait_for(
        lambda: harness.shows(all_public_text(harness, thread.id), "match.interrupted"),
        timeout=8.0,
        message="ended-log match was not abandoned on resume",
    )
    abandoned = await harness.match_row(match_id=match_id)
    assert abandoned is not None and abandoned["status"] == "abandoned"
    await assert_released(harness, harness.alice, harness.bob)


async def test_resume_empty_players_cannot_reconstruct(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])

    async def _wipe_players(_url, _config, _plugins) -> None:
        await harness.db.execute(
            "DELETE FROM match_players WHERE match_id = $1", match_id
        )

    await harness.restart(before_boot=_wipe_players)
    abandoned = await _wait_abandoned(harness, match_id)
    assert abandoned["status"] == "abandoned"
    await assert_released(harness, harness.alice, harness.bob)


async def test_resume_bot_takeover_and_strike_in_log(boot) -> None:
    harness = await boot(
        defaults={
            "turn_timeout_seconds": 3,
            "turn_warning_seconds": 1,
            "turn_timeout_max_strikes": 2,
            "turn_timeout_consequence": "strike",
        },
        games={
            "tictactoe": {
                "turn_timeout_seconds": 3,
                "turn_timeout_max_strikes": 2,
                "turn_timeout_consequence": "strike",
                "settings_overrides": {"first_move": "creator"},
            }
        },
    )
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])

    async def _struck() -> bool:
        return any(
            m["source"] == "timeout_strike" for m in await harness.moves(match_id)
        )

    await harness.wait_for(_struck, timeout=15.0, message="strike never logged")
    board = tictactoe_board(harness, thread.id)
    await click_tile(harness.bob, board, 1, 0)

    async def _taken() -> bool:
        return any(m["source"] == "bot_takeover" for m in await harness.moves(match_id))

    await harness.wait_for(_taken, timeout=15.0, message="takeover never logged")
    await harness.restart()
    await wait_resumed(harness, thread.id)
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    sources = {m["source"] for m in await harness.moves(match_id)}
    assert "timeout_strike" in sources
    assert "bot_takeover" in sources
    board = tictactoe_board(harness, thread.id)
    enabled = [
        b.source
        for b in buttons(board)
        if (b.source or "").startswith("tile_") and not b.disabled
    ]
    assert enabled, text(board)
    chosen = enabled[0]
    await harness.bob.click(board, source=chosen)
    assert any(
        m["source"] == chosen and m["kind"] == "game"
        for m in await harness.moves(match_id)
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"


async def test_resume_forfeit_removed_in_log(harness: BotHarness) -> None:
    thread = await start_match(
        harness,
        "liars_dice",
        creator=harness.alice,
        joiners=[harness.bob, harness.carol],
        settings={"dice_count": 2},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    result = await harness.carol.slash_and_confirm_forfeit(channel=thread.id)
    assert harness.shows(result.text(), "match.forfeited")

    async def _removed() -> bool:
        return any(
            m["source"] == "forfeit" and (m["arguments"] or {}).get("removed")
            for m in await harness.moves(match_id)
        )

    await harness.wait_for(
        _removed, timeout=8.0, message="removed forfeit never logged"
    )
    await harness.restart()
    await wait_resumed(harness, thread.id)
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    assert any(
        m["source"] == "forfeit" and (m["arguments"] or {}).get("removed")
        for m in await harness.moves(match_id)
    )
    await harness.carol.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    find_message(harness.discord.messages_in(harness.games_channel_id), source="join")


async def test_resume_header_persist_failure_still_plays(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    header_id = row["header_message_id"]

    async def _deny_header(_url, _config, _plugins) -> None:
        if header_id:
            stored = harness.discord.messages.get(int(header_id))
            if stored is not None:
                stored.deleted = True
        # Resume-after-crash fixture: persist of the recreated header id fails.
        await harness.db.execute(
            """
            CREATE OR REPLACE FUNCTION strife_deny_header() RETURNS trigger AS $$
            BEGIN
              IF NEW.header_message_id IS DISTINCT FROM OLD.header_message_id THEN
                RAISE EXCEPTION 'header persist denied';
              END IF;
              RETURN NEW;
            END;
            $$ LANGUAGE plpgsql;
            DROP TRIGGER IF EXISTS strife_deny_header ON matches;
            CREATE TRIGGER strife_deny_header
            BEFORE UPDATE ON matches
            FOR EACH ROW EXECUTE FUNCTION strife_deny_header();
            """
        )

    await harness.restart(before_boot=_deny_header)
    await harness.wait_for(
        lambda: any(
            (b.source or "").startswith("tile_") and not b.disabled
            for m in harness.thread_messages(thread.id)
            for b in buttons(m)
        ),
        timeout=8.0,
        message="match did not come back after header persist failure",
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    board = tictactoe_board(harness, thread.id)
    await click_tile(harness.alice, board, 0, 0)
    assert any(m["source"] == "tile_00" for m in await harness.moves(match_id))


async def test_resume_player_left_guild_match_stays_playable(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = tictactoe_board(harness, thread.id)
    await click_tile(harness.alice, board, 0, 0)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])

    async def _bob_left(_url, _config, _plugins) -> None:
        harness.discord.member_leave(harness.guild_id, harness.bob.id)

    await harness.restart(before_boot=_bob_left)
    await wait_resumed(harness, thread.id)
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    seats = await harness.player_seats(match_id)
    assert harness.bob.id in seats
    board = tictactoe_board(harness, thread.id)
    # Bob left the guild store; alice can still take her next turn after bob is skipped
    # or the boarded seat remains clickable for whoever is pending.
    enabled = [
        b.source
        for b in buttons(board)
        if (b.source or "").startswith("tile_") and not b.disabled
    ]
    assert enabled, text(board)

    async def _another_tile() -> bool:
        moves = await harness.moves(match_id)
        return any(
            str(m["source"]).startswith("tile_") and m["source"] != "tile_00"
            for m in moves
        )

    await harness.wait_for(
        _another_tile, timeout=30.0, message="no tile move after bob left guild"
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"


# --- header / board update failures ------------------------------------------


async def test_board_update_403_and_500_keep_match_live(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = tictactoe_board(harness, thread.id)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])

    harness.discord.fail_next(
        "PATCH", "/channels/{channel_id}/messages/{message_id}", status=403
    )
    await click_tile(harness.alice, board, 0, 0)
    assert any(m["source"] == "tile_00" for m in await harness.moves(match_id))
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"

    board = tictactoe_board(harness, thread.id)
    harness.discord.fail_next(
        "PATCH", "/channels/{channel_id}/messages/{message_id}", status=500
    )
    await click_tile(harness.bob, board, 1, 0)
    assert any(m["source"] == "tile_10" for m in await harness.moves(match_id))
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"


async def test_header_update_403_keeps_match_live(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["header_message_id"]
    match_id = int(row["id"])
    header_id = int(row["header_message_id"])
    board = tictactoe_board(harness, thread.id)
    harness.discord.fail_next(
        "PATCH", "/channels/{channel_id}/messages/{message_id}", status=403
    )
    await click_tile(harness.alice, board, 0, 0)
    assert any(m["source"] == "tile_00" for m in await harness.moves(match_id))
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    assert int(live["header_message_id"] or 0) == header_id
    board = tictactoe_board(harness, thread.id)
    await click_tile(harness.bob, board, 1, 0)
    assert any(m["source"] == "tile_10" for m in await harness.moves(match_id))


# --- query / forms / conceal / stale clicks -----------------------------------


async def test_query_ephemeral_file_and_query_failure(boot) -> None:
    harness = await _boot_edges(boot)
    thread = await start_match(
        harness,
        "edges",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"mode": "query"},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    board = await wait_source(harness, thread.id, "peek")
    peeked = await harness.alice.click(board, source="peek")
    blob = peeked.text()
    assert "secret-file" in blob, blob
    payloads = [
        p for p in (peeked.message, *peeked.followups, *harness.alice.ephemerals()) if p
    ]
    named = []
    for payload in payloads:
        named.extend(
            str(att.get("filename") or "") for att in (payload.get("attachments") or [])
        )
        stored = harness.discord.messages.get(int(payload["id"]))
        if stored is not None:
            named.extend(stored.attachment_filenames)
    assert any(name == "edge.txt" for name in named), named
    assert not any(m["source"] == "peek" for m in await harness.moves(match_id))

    board = find_message(harness.thread_messages(thread.id), source="boom")
    boom = await harness.alice.click(board, source="boom")
    boom_blob = boom.text()
    assert harness.shows(boom_blob, "common.error"), boom_blob
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    board = find_message(harness.thread_messages(thread.id), source="pass")
    await harness.alice.click(board, source="pass")
    finished = await _wait_abandoned(harness, match_id)
    assert finished["status"] == "completed"


async def test_form_fields_invalid_value_then_submit(boot) -> None:
    harness = await _boot_edges(boot)
    thread = await start_match(
        harness,
        "edges",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"mode": "form"},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    board = await wait_source(harness, thread.id, "go")
    color = next(s for s in selects(board) if s.source == "color" and s.custom_id)
    bad = await harness.alice.click_custom_id(
        board, color.custom_id, component_type=3, values=["not-a-color"]
    )
    assert harness.shows(bad.text(), "errors.invalid_action"), bad.text()
    assert not any(m["source"] == "go" for m in await harness.moves(match_id))

    board = find_message(harness.thread_messages(thread.id), source="go")
    await harness.alice.select(board, ["blue"], source="color")
    board = find_message(harness.thread_messages(thread.id), source="go")
    await harness.alice.click(board, source="go")

    async def _went() -> bool:
        return any(m["source"] == "go" for m in await harness.moves(match_id))

    await harness.wait_for(_went, timeout=8.0, message="form go never persisted")
    go = next(m for m in await harness.moves(match_id) if m["source"] == "go")
    assert (go["arguments"] or {}).get("color") == "blue"
    finished = await _wait_abandoned(harness, match_id)
    assert finished["status"] == "completed"


async def test_until_all_concealed_with_bots_hides_pending(boot) -> None:
    harness = await _boot_edges(boot)
    thread = await start_match(
        harness,
        "edges",
        creator=harness.alice,
        joiners=[harness.bob],
        bots=1,
        settings={"mode": "conceal"},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    await wait_source(harness, thread.id, "vote")
    await harness.wait_for(
        lambda: harness.shows(
            all_public_text(harness, thread.id), "lobby.awaiting_hidden_actions"
        ),
        timeout=8.0,
        message="concealed until=all header never hid actors",
    )
    header_row = await harness.match_row(thread_id=thread.id)
    assert header_row is not None and header_row["header_message_id"]
    header = harness.discord.get_message(int(header_row["header_message_id"]))
    assert header is not None
    header_blob = text(header)
    assert harness.shows(header_blob, "lobby.awaiting_hidden_actions")
    assert not harness.shows(header_blob, "lobby.awaiting_action_line")
    board = find_message(harness.thread_messages(thread.id), source="vote")
    await harness.alice.click(board, source="vote")
    board = find_message(harness.thread_messages(thread.id), source="vote")
    await harness.bob.click(board, source="vote")
    finished = await _wait_abandoned(harness, match_id)
    assert finished["status"] == "completed"
    votes = [m for m in await harness.moves(match_id) if m["source"] == "vote"]
    assert len(votes) >= 2


async def test_until_any_bots_only_finishes_or_times_out(boot) -> None:
    harness = await _boot_edges(boot)
    thread = await start_match(
        harness,
        "edges",
        creator=harness.alice,
        joiners=[harness.bob],
        bots=1,
        settings={"mode": "bots_any"},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    finished = await _wait_abandoned(harness, match_id)
    assert finished["status"] == "completed"
    sources = [m["source"] for m in await harness.moves(match_id)]
    assert "timeout" in sources, sources
    assert "pass" not in sources, sources


async def test_stale_click_occupied_tile_rejected(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = tictactoe_board(harness, thread.id)
    board_id = int(board["id"])
    first_tile = tile_button(board, 0, 0)
    assert first_tile.custom_id
    board = await click_tile(harness.alice, board, 0, 0)
    stale_id = first_tile.custom_id
    older = _revision_custom_id(harness, board_id, "tile_00")
    assert older
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    before = [m["source"] for m in await harness.moves(match_id)]
    result = await harness.alice.click_custom_id(board, stale_id)
    blob = result.text()
    assert harness.shows(blob, "common.cannot_act"), blob
    after = [m["source"] for m in await harness.moves(match_id)]
    assert after == before
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    board = tictactoe_board(harness, thread.id)
    await click_tile(harness.bob, board, 1, 0)
    assert any(m["source"] == "tile_10" for m in await harness.moves(match_id))


# --- owner cancel, pause during finalize, finalize errors ---------------------


async def test_pause_during_finalize_lock_then_restart(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = tictactoe_board(harness, thread.id)
    actors = (harness.alice, harness.bob)
    for i, (col, row) in enumerate(_WIN[:-1]):
        board = await click_tile(actors[i % 2], board, col, row)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])

    conn = await asyncpg.connect(harness.database_url)
    try:
        await conn.execute("BEGIN")
        await conn.execute("LOCK TABLE matches IN ACCESS EXCLUSIVE MODE")
        win = asyncio.create_task(click_tile(harness.alice, board, *_WIN[-1]))
        await harness.wait_for(
            lambda: _bot_waiting_on_lock(harness),
            timeout=8.0,
            message="finalize never blocked on the matches lock",
        )
        restart = asyncio.create_task(harness.restart())
        await conn.execute("COMMIT")
        await asyncio.gather(win, restart, return_exceptions=True)
    finally:
        if not conn.is_closed():
            with suppress(Exception):
                await conn.execute("ROLLBACK")
            await conn.close()

    finished = await harness.match_row(match_id=match_id)
    assert finished is not None
    if finished["status"] == "live":
        await wait_resumed(harness, thread.id)
        moves = await harness.moves(match_id)
        assert any(m["source"] == "tile_22" for m in moves), moves
        live = await harness.match_row(match_id=match_id)
        assert live is not None and live["status"] == "live"
    else:
        assert finished["status"] == "completed"
        results = await harness.player_results(match_id)
        assert results[harness.alice.id] == "win"
        assert results[harness.bob.id] == "loss"


async def test_finalize_discord_errors_still_complete(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = tictactoe_board(harness, thread.id)
    actors = (harness.alice, harness.bob)
    for i, (col, row) in enumerate(_WIN[:-1]):
        board = await click_tile(actors[i % 2], board, col, row)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    harness.discord.fail_next("PATCH", "/channels/{channel_id}", status=403)
    harness.discord.fail_next(
        "PATCH", "/channels/{channel_id}/messages/{message_id}", status=500
    )
    harness.discord.fail_next(
        "PATCH", "/channels/{channel_id}/messages/{message_id}", status=403
    )
    await click_tile(harness.alice, board, *_WIN[-1])
    finished = await _wait_abandoned(harness, match_id)
    assert finished["status"] == "completed"
    results = await harness.player_results(match_id)
    assert results[harness.alice.id] == "win"
    assert results[harness.bob.id] == "loss"
    await assert_released(harness, harness.alice, harness.bob)


async def test_finalize_save_failed_when_finish_denied(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = tictactoe_board(harness, thread.id)
    actors = (harness.alice, harness.bob)
    for i, (col, row) in enumerate(_WIN[:-1]):
        board = await click_tile(actors[i % 2], board, col, row)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    # Database fault: finish() cannot flip the live row (retries then save_failed).
    await harness.db.execute(
        """
        CREATE OR REPLACE FUNCTION strife_deny_finish() RETURNS trigger AS $$
        BEGIN
          IF NEW.status IS DISTINCT FROM OLD.status AND OLD.status = 'live' THEN
            RAISE EXCEPTION 'finish denied';
          END IF;
          RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        DROP TRIGGER IF EXISTS strife_deny_finish ON matches;
        CREATE TRIGGER strife_deny_finish
        BEFORE UPDATE ON matches
        FOR EACH ROW EXECUTE FUNCTION strife_deny_finish();
        """
    )
    await click_tile(harness.alice, board, *_WIN[-1])
    await harness.wait_for(
        lambda: harness.shows(all_public_text(harness, thread.id), "match.save_failed"),
        timeout=12.0,
        message="save_failed never posted after denied finish",
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None
    assert live["status"] == "live"
    await assert_released(harness, harness.alice, harness.bob)
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    find_message(harness.discord.messages_in(harness.games_channel_id), source="join")


async def test_terminate_backends_during_finish_retries_or_saves_failed(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = tictactoe_board(harness, thread.id)
    actors = (harness.alice, harness.bob)
    for i, (col, row) in enumerate(_WIN[:-1]):
        board = await click_tile(actors[i % 2], board, col, row)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    killed = await harness.terminate_bot_backends()
    assert killed >= 1
    await click_tile(harness.alice, board, *_WIN[-1])

    async def _settled() -> bool:
        live = await harness.match_row(match_id=match_id)
        if live is None:
            return False
        if live["status"] != "live":
            return True
        return harness.shows(all_public_text(harness, thread.id), "match.save_failed")

    await harness.wait_for(
        _settled, timeout=12.0, message="finish after backend kill never settled"
    )
    finished = await harness.match_row(match_id=match_id)
    assert finished is not None
    blob = all_public_text(harness, thread.id)
    if finished["status"] == "completed":
        results = await harness.player_results(match_id)
        assert results[harness.alice.id] == "win"
        assert results[harness.bob.id] == "loss"
    else:
        assert finished["status"] == "live"
        assert harness.shows(blob, "match.save_failed")
        await assert_released(harness, harness.alice, harness.bob)


# --- writer / MoveConflict / pool ---------------------------------------------


async def test_writer_match_not_live_interrupts(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = tictactoe_board(harness, thread.id)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    # Concurrent writer: another process already finished the row.
    await harness.db.execute(
        "UPDATE matches SET status = 'abandoned' WHERE id = $1", match_id
    )
    await click_tile(harness.alice, board, 0, 0)
    await harness.wait_for(
        lambda: harness.shows(all_public_text(harness, thread.id), "match.interrupted"),
        timeout=8.0,
        message="MatchNotLive never interrupted the session",
    )
    await assert_released(harness, harness.alice, harness.bob)
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    find_message(harness.discord.messages_in(harness.games_channel_id), source="join")


async def test_move_conflict_on_resume_interrupts(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = tictactoe_board(harness, thread.id)
    await click_tile(harness.alice, board, 0, 0)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    await harness.restart()
    await wait_resumed(harness, thread.id)
    seats = await harness.player_seats(match_id)
    bob_seat = seats[harness.bob.id]
    await insert_move(
        harness,
        match_id,
        source="conflict",
        kind="game",
        actor_seat=bob_seat,
    )
    board = tictactoe_board(harness, thread.id)
    await click_tile(harness.bob, board, 1, 0)
    await harness.wait_for(
        lambda: harness.shows(all_public_text(harness, thread.id), "match.interrupted"),
        timeout=8.0,
        message="MoveConflict after resume never interrupted",
    )
    await assert_released(harness, harness.alice, harness.bob)
    assert any(m["source"] == "conflict" for m in await harness.moves(match_id))


async def test_writer_blocked_then_restart_persists(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = tictactoe_board(harness, thread.id)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    conn = await asyncpg.connect(harness.database_url)
    try:
        await conn.execute("BEGIN")
        await conn.execute(
            "SELECT status FROM matches WHERE id = $1 FOR UPDATE", match_id
        )
        click = asyncio.create_task(click_tile(harness.alice, board, 0, 0))
        await harness.wait_for(
            lambda: _bot_waiting_on_lock(harness),
            timeout=8.0,
            message="move writer never blocked on the match row",
        )
        restart = asyncio.create_task(harness.restart())
        await conn.execute("COMMIT")
        await asyncio.wait_for(click, timeout=8.0)
        await asyncio.wait_for(restart, timeout=15.0)
    finally:
        await conn.close()
    row = await harness.match_row(match_id=match_id)
    assert row is not None
    assert row["status"] == "live"
    await wait_resumed(harness, thread.id)
    assert any(m["source"] == "tile_00" for m in await harness.moves(match_id))
    board = tictactoe_board(harness, thread.id)
    await click_tile(harness.bob, board, 1, 0)
    assert any(m["source"] == "tile_10" for m in await harness.moves(match_id))
