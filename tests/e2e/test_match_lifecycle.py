"""End-to-end live-match lifecycle: timeouts, forfeit, rematch, deletes, races."""

from __future__ import annotations

import asyncio
import random
from pathlib import Path
from typing import Any

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import is_finished_status, play_until_finished, start_match
from tests.harness.fake_discord import InteractionResult
from tests.harness.render import buttons, find_message, text, tile_button
from tests.harness.users import FakeUser

pytestmark = pytest.mark.e2e

_WIN_MOVES = (
    (0, 0),
    (1, 0),
    (1, 1),
    (2, 0),
    (2, 2),
)

_CYCLE_TOML = """\
key = "cycle"
version = "1.0.0"
platform_version = "3.0.0"
dependencies = []
"""

_CYCLE_INIT = "from .game import Cycle\nGAME = Cycle\n"

_CYCLE_GAME = """\
from strife.engine import (
    GameContext,
    GameOutcome,
    Move,
    PlayerCount,
    PlayerOrder,
    Result,
    TurnBasedGame,
    game_metadata_from,
)
from strife.presentation.components import ActionRow, Button, ButtonStyle, LayoutView
from strife.presentation.game_ui import action_status, add_controls, game_container


@game_metadata_from(
    key="cycle",
    name="Cycle",
    summary="Pass-token game for timeout lifecycle tests.",
    description="Players pass a token. Used by e2e match-lifecycle tests.",
    player_count=PlayerCount(minimum=2, maximum=3),
    player_order=PlayerOrder.CREATOR_FIRST,
)
class Cycle(TurnBasedGame):
    def __init__(self, players, settings, rng):
        super().__init__(players, settings, rng)
        self.alive = {p.seat for p in players}
        self.current = 0

    def active_seats(self) -> set[int]:
        return set(self.alive)

    def is_active(self, seat: int) -> bool:
        return seat in self.alive

    def remove_player(self, seat: int) -> None:
        self.alive.discard(seat)
        if self.current == seat:
            self.advance()

    def apply_move(self, move: Move) -> None:
        if move.source == "pass":
            self.advance()

    def render(self, ctx: GameContext, *, lead=None, prefix_emoji=None) -> LayoutView:
        view = LayoutView()
        container = game_container(
            ctx,
            lead=lead or action_status(ctx, self.players[self.current]),
            prefix_emoji=prefix_emoji,
        )
        row = ActionRow()
        row.add_button(Button(source="pass", label="Pass", style=ButtonStyle.PRIMARY))
        add_controls(container, ctx, row)
        view.add_container(container)
        return view

    async def play(self, ctx: GameContext) -> GameOutcome:
        while len(self.alive) > 1:
            await self.take_turn(ctx, {"pass"})
        winner = next(iter(self.alive))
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
"""


def _write_cycle(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "plugin.toml").write_text(_CYCLE_TOML, encoding="utf-8")
    (dest / "__init__.py").write_text(_CYCLE_INIT, encoding="utf-8")
    (dest / "game.py").write_text(_CYCLE_GAME, encoding="utf-8")


def _short_timers(
    *,
    consequence: str,
    seconds: int = 1,
    warning: int = 1,
    max_strikes: int = 3,
    extra_games: dict[str, dict] | None = None,
) -> dict[str, Any]:
    games = {
        "tictactoe": {
            "turn_timeout_consequence": consequence,
            "turn_timeout_seconds": seconds,
            "turn_timeout_max_strikes": max_strikes,
            "settings_overrides": {"first_move": "creator"},
        },
        "cycle": {
            "enabled": True,
            "turn_timeout_consequence": consequence,
            "turn_timeout_seconds": seconds,
            "turn_timeout_max_strikes": max_strikes,
        },
        "connect_four": {"turn_timeout_seconds": seconds},
        "liars_dice": {"turn_timeout_seconds": seconds},
        "spyfall": {"turn_timeout_seconds": seconds},
        "mafia": {"turn_timeout_seconds": seconds},
        "chess": {"turn_timeout_seconds": seconds},
        "coup": {"turn_timeout_seconds": seconds},
    }
    if extra_games:
        games.update(extra_games)
    return {
        "defaults": {
            "turn_timeout_seconds": seconds,
            "turn_warning_seconds": warning,
            "play_hang_seconds": 45,
            "turn_timeout_max_strikes": max_strikes,
            "turn_timeout_consequence": consequence,
        },
        "games": games,
    }


async def _boot_life(boot, *, consequence: str, **timer_kw: Any) -> BotHarness:
    cfg = _short_timers(consequence=consequence, **timer_kw)
    return await boot(plugins={"cycle": _write_cycle}, **cfg)


def _thread_text(harness: BotHarness, thread_id: int) -> str:
    return "\n".join(text(m) for m in harness.thread_messages(thread_id))


def _interaction_blob(user: FakeUser, result: InteractionResult) -> str:
    payloads = [p for p in (result.message, *result.followups) if p]
    payloads.extend(user.ephemerals())
    return "\n".join(text(p) for p in payloads if p)


def _board_ttt(harness: BotHarness, thread_id: int) -> dict[str, Any]:
    for message in reversed(harness.thread_messages(thread_id)):
        tiles = [b for b in buttons(message) if (b.source or "").startswith("tile_")]
        if len(tiles) == 9:
            return message
    raise AssertionError(f"no tic-tac-toe board in thread {thread_id}")


def _pass_board(harness: BotHarness, thread_id: int) -> dict[str, Any]:
    return find_message(harness.thread_messages(thread_id), button_label="Pass")


async def _click_tile(
    harness: BotHarness, user: FakeUser, board: dict[str, Any], col: int, row: int
) -> dict[str, Any]:
    tile = tile_button(board, col, row)
    await user.click(board, custom_id=tile.custom_id)
    updated = harness.discord.get_message(int(board["id"]))
    assert updated is not None
    return updated


async def _play_ttt_win(harness: BotHarness, thread_id: int) -> dict[str, Any]:
    board = _board_ttt(harness, thread_id)
    actors = (harness.alice, harness.bob)
    for i, (col, row) in enumerate(_WIN_MOVES):
        board = await _click_tile(harness, actors[i % 2], board, col, row)
    await harness.wait_for(
        lambda: (
            "won" in text(harness.discord.get_message(int(board["id"])) or {}).lower()
        ),
        message="tictactoe never showed a winner",
    )
    return harness.discord.get_message(int(board["id"])) or board


def _rematch_message(harness: BotHarness) -> dict[str, Any]:
    for message in reversed(harness.discord.messages_in(harness.games_channel_id)):
        if any((b.label or "").startswith("Rematch") for b in buttons(message)):
            return message
    raise AssertionError("no rematch offer in the games channel")


def _ready_lobbies(harness: BotHarness) -> list[dict[str, Any]]:
    return [
        m
        for m in harness.discord.messages_in(harness.games_channel_id)
        if any((b.label or "") == "Ready" for b in buttons(m))
        and not any((b.label or "").startswith("Rematch") for b in buttons(m))
    ]


async def _match_players(harness: BotHarness, match_id: int) -> dict[int, Any]:
    rows = await harness.db.fetch(
        "SELECT user_id, result, is_bot FROM match_players WHERE match_id = $1",
        match_id,
    )
    return {int(r["user_id"]): r for r in rows if r["user_id"] is not None}


async def _stats(harness: BotHarness, user_id: int, game_key: str) -> Any:
    return await harness.db.fetchrow(
        "SELECT wins, losses, draws, played FROM user_game_stats "
        "WHERE user_id = $1 AND game_key = $2",
        user_id,
        game_key,
    )


async def _wait_move_source(
    harness: BotHarness, match_id: int, source: str, *, timeout: float = 8.0
) -> None:
    async def _found() -> bool:
        moves = await harness.moves(match_id)
        return any(m["source"] == source for m in moves)

    await harness.wait_for(
        _found, timeout=timeout, message=f"move source {source!r} never persisted"
    )


@pytest.fixture
async def fast(harness: BotHarness) -> BotHarness:
    return harness


async def test_turn_warning_appears_before_timeout(boot) -> None:
    harness = await _boot_life(boot, consequence="skip", seconds=4, warning=2)
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    warning = "about **2s** left to act"
    await harness.wait_for(
        lambda: (
            warning in _thread_text(harness, thread.id)
            or "left to act" in _thread_text(harness, thread.id)
        ),
        timeout=5.0,
        message="turn warning never posted",
    )
    blob = _thread_text(harness, thread.id)
    assert harness.alice.mention in blob
    assert "left to act" in blob
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    assert row["status"] == "live"


async def test_timeout_skip_continues_and_reposts_deleted_board(boot) -> None:
    harness = await _boot_life(boot, consequence="skip")
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = _board_ttt(harness, thread.id)
    board_id = int(board["id"])
    header = _thread_text(harness, thread.id)
    assert "action skipped" in header

    harness.discord.user_delete_message(board_id)
    await harness.settle()
    assert harness.discord.get_message(board_id) is None

    async def _skipped() -> bool:
        row = await harness.match_row(thread_id=thread.id)
        if row is None or row["status"] != "live":
            return False
        moves = await harness.moves(row["id"])
        return any(m["source"] == "timeout" for m in moves)

    await harness.wait_for(_skipped, timeout=8.0, message="skip timeout never logged")

    await harness.wait_for(
        lambda: any(
            b.source == "tile_00" and not b.disabled
            for m in harness.thread_messages(thread.id)
            for b in buttons(m)
        ),
        timeout=8.0,
        message="board was not reposted after delete + skip",
    )
    new_board = _board_ttt(harness, thread.id)
    assert int(new_board["id"]) != board_id

    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    assert row["status"] == "live"
    timeout_moves = [
        m for m in await harness.moves(row["id"]) if m["source"] == "timeout"
    ]
    assert timeout_moves
    assert timeout_moves[0]["kind"] == "system"

    blob = _thread_text(harness, thread.id)
    assert harness.bob.mention in blob
    new_board = await _click_tile(harness, harness.bob, new_board, 1, 0)
    tile = tile_button(new_board, 1, 0)
    assert tile.disabled or tile.source == "tile_10"
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"


async def test_timeout_auto_pass_injects_pass_and_continues(boot) -> None:
    harness = await _boot_life(boot, consequence="auto_pass")
    thread = await start_match(
        harness, "cycle", creator=harness.alice, joiners=[harness.bob]
    )
    header = _thread_text(harness, thread.id)
    assert "action passed" in header

    async def _passed() -> bool:
        row = await harness.match_row(thread_id=thread.id)
        if row is None:
            return False
        seats = await harness.player_seats(row["id"])
        alice_seat = seats[harness.alice.id]
        moves = await harness.moves(row["id"])
        return any(
            m["source"] == "pass" and m["actor_seat"] == alice_seat for m in moves
        )

    await harness.wait_for(
        _passed, timeout=8.0, message="auto-pass never injected pass"
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    assert row["status"] == "live"
    blob = _thread_text(harness, thread.id)
    assert harness.bob.mention in blob
    board = _pass_board(harness, thread.id)
    await harness.bob.click(board, label="Pass")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    passes = [m for m in await harness.moves(row["id"]) if m["source"] == "pass"]
    assert len(passes) >= 2


async def test_timeout_strike_then_bot_takeover(boot) -> None:
    harness = await _boot_life(boot, consequence="strike", max_strikes=2)
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    header = _thread_text(harness, thread.id)
    assert "you get a strike" in header

    await harness.wait_for(
        lambda: "Strike 1/2" in _thread_text(harness, thread.id),
        timeout=8.0,
        message="first strike notice never posted",
    )
    blob = _thread_text(harness, thread.id)
    assert harness.alice.mention in blob
    assert "timed out" in blob
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    await _wait_move_source(harness, row["id"], "timeout_strike")

    board = _board_ttt(harness, thread.id)
    board = await _click_tile(harness, harness.bob, board, 1, 0)

    dms_before = len(harness.alice.dms())

    async def _taken_over() -> bool:
        live = await harness.match_row(thread_id=thread.id)
        if live is None:
            return False
        moves = await harness.moves(live["id"])
        return any(m["source"] == "bot_takeover" for m in moves)

    await harness.wait_for(
        _taken_over, timeout=8.0, message="bot takeover never logged"
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    takeover = [
        m for m in await harness.moves(row["id"]) if m["source"] == "bot_takeover"
    ]
    assert takeover
    header = _thread_text(harness, thread.id)
    assert harness.alice.mention in header or "replaced by a bot" in header
    assert len(harness.alice.dms()) == dms_before

    await harness.alice.slash(
        "play", game="connect_four", channel=harness.games_channel_id
    )
    find_message(
        harness.discord.messages_in(harness.games_channel_id),
        button_label="Join",
    )


async def test_timeout_bot_takeover_plays_to_end(fast: BotHarness) -> None:
    harness = fast
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    dms_before = list(harness.alice.dms())
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None

    async def _taken_over() -> bool:
        moves = await harness.moves(row["id"])
        return any(m["source"] == "bot_takeover" for m in moves)

    await harness.wait_for(
        _taken_over, timeout=10.0, message="default abandon never took over alice"
    )
    header = _thread_text(harness, thread.id)
    assert "replaced by a bot" in header or "alice" in header.lower()

    await play_until_finished(
        harness,
        thread_id=thread.id,
        humans=[harness.bob],
        rng=random.Random(0),
        budget_seconds=18,
        max_steps=80,
    )
    finished = await harness.match_row(match_id=row["id"])
    assert finished is not None
    assert is_finished_status(finished["status"])
    players = await _match_players(harness, row["id"])
    assert players[harness.alice.id]["result"] == "loss"
    assert players[harness.alice.id]["is_bot"] is False
    assert len(harness.alice.dms()) == len(dms_before)
    seats = await harness.player_seats(row["id"])
    alice_seat = seats[harness.alice.id]
    bot_moves = [
        m
        for m in await harness.moves(row["id"])
        if m["source"].startswith("tile_") and m["actor_seat"] == alice_seat
    ]
    assert bot_moves, "taken-over seat never placed a tile"


async def test_timeout_game_ends_abandons_and_awards_opponent(boot) -> None:
    harness = await _boot_life(boot, consequence="game_ends")
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    header = _thread_text(harness, thread.id)
    assert "the game ends" in header

    async def _done() -> bool:
        live = await harness.match_row(thread_id=thread.id)
        return live is not None and live["status"] != "live"

    await harness.wait_for(
        _done, timeout=8.0, message="game_ends timeout never finished"
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    assert row["status"] == "abandoned"
    players = await _match_players(harness, row["id"])
    assert players[harness.alice.id]["result"] == "loss"
    assert players[harness.bob.id]["result"] == "win"
    blob = _thread_text(harness, thread.id)
    assert (
        "Game finished" in blob
        or "timed out" in blob.lower()
        or "abandon" in blob.lower()
    )
    stats_alice = await _stats(harness, harness.alice.id, "tictactoe")
    stats_bob = await _stats(harness, harness.bob.id, "tictactoe")
    assert stats_alice is not None and stats_alice["losses"] >= 1
    assert stats_bob is not None and stats_bob["wins"] >= 1
    sources = [m["source"] for m in await harness.moves(row["id"])]
    assert "game_end" in sources


async def test_timeout_removal_leaves_match_running(boot) -> None:
    harness = await _boot_life(boot, consequence="abandon")
    thread = await start_match(
        harness,
        "cycle",
        creator=harness.alice,
        joiners=[harness.bob, harness.carol],
    )
    header = _thread_text(harness, thread.id)
    assert "removed from the game" in header

    async def _removed() -> bool:
        live = await harness.match_row(thread_id=thread.id)
        if live is None or live["status"] != "live":
            return False
        moves = await harness.moves(live["id"])
        return any(
            m["source"] == "forfeit" and (m["arguments"] or {}).get("removed")
            for m in moves
        )

    await harness.wait_for(
        _removed, timeout=8.0, message="timeout never removed a seat"
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    assert row["status"] == "live"
    board = _pass_board(harness, thread.id)
    await harness.bob.click(board, label="Pass")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    find_message(
        harness.discord.messages_in(harness.games_channel_id),
        button_label="Join",
    )


async def test_forfeit_two_player_opponent_wins_and_stats(fast: BotHarness) -> None:
    harness = fast
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    result = await harness.alice.slash(
        "strife", subcommand="forfeit", channel=thread.id
    )
    blob = _interaction_blob(harness.alice, result)
    assert "You have forfeited." in blob

    async def _done() -> bool:
        live = await harness.match_row(thread_id=thread.id)
        return live is not None and live["status"] != "live"

    await harness.wait_for(_done, timeout=8.0, message="forfeit never ended the match")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    assert row["status"] in {"abandoned", "completed"}
    players = await _match_players(harness, row["id"])
    assert players[harness.alice.id]["result"] == "loss"
    assert players[harness.bob.id]["result"] == "win"
    stats_alice = await _stats(harness, harness.alice.id, "tictactoe")
    stats_bob = await _stats(harness, harness.bob.id, "tictactoe")
    assert stats_alice is not None and stats_alice["losses"] == 1
    assert stats_bob is not None and stats_bob["wins"] == 1
    header = _thread_text(harness, thread.id)
    assert "Game finished" in header or "forfeit" in header.lower()


async def test_forfeit_three_player_play_continues(fast: BotHarness) -> None:
    harness = fast
    thread = await start_match(
        harness,
        "liars_dice",
        creator=harness.alice,
        joiners=[harness.bob, harness.carol],
        settings={"dice_count": 2},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    result = await harness.carol.slash(
        "strife", subcommand="forfeit", channel=thread.id
    )
    blob = _interaction_blob(harness.carol, result)
    assert "You have forfeited." in blob

    async def _forfeit_logged() -> bool:
        live = await harness.match_row(thread_id=thread.id)
        if live is None:
            return False
        moves = await harness.moves(live["id"])
        return any(m["source"] == "forfeit" for m in moves)

    await harness.wait_for(
        _forfeit_logged, timeout=8.0, message="3p forfeit never logged"
    )
    live = await harness.match_row(thread_id=thread.id)
    assert live is not None
    assert live["status"] == "live"
    await harness.carol.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    find_message(
        harness.discord.messages_in(harness.games_channel_id),
        button_label="Join",
    )
    already = await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    assert "already" in _interaction_blob(harness.alice, already).lower()


async def test_delete_game_thread_cancels_live_match(fast: BotHarness) -> None:
    harness = fast
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])
    harness.discord.user_delete_channel(thread.id)
    await harness.settle()

    async def _cancelled() -> bool:
        live = await harness.match_row(match_id=match_id)
        return live is not None and live["status"] != "live"

    await harness.wait_for(
        _cancelled, timeout=8.0, message="deleting the thread left the match live"
    )
    finished = await harness.match_row(match_id=match_id)
    assert finished is not None
    assert finished["status"] != "live"
    assert is_finished_status(finished["status"])
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    find_message(
        harness.discord.messages_in(harness.games_channel_id),
        button_label="Join",
    )


async def test_delete_board_message_does_not_cancel_match(fast: BotHarness) -> None:
    harness = fast
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = _board_ttt(harness, thread.id)
    board_id = int(board["id"])
    harness.discord.user_delete_message(board_id)
    await harness.settle()
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    assert row["status"] == "live"
    assert harness.discord.get_message(board_id) is None

    async def _board_back() -> bool:
        live = await harness.match_row(thread_id=thread.id)
        if live is None:
            return False
        if live["status"] != "live":
            return True
        return any(
            int(m["id"]) != board_id
            and any((b.source or "").startswith("tile_") for b in buttons(m))
            for m in harness.thread_messages(thread.id)
        )

    await harness.wait_for(
        _board_back, timeout=12.0, message="deleted board was never replaced"
    )
    live = await harness.match_row(thread_id=thread.id)
    assert live is not None
    if live["status"] == "live":
        replacement = _board_ttt(harness, thread.id)
        assert int(replacement["id"]) != board_id


async def test_rematch_votes_blacklist_and_ineligible(fast: BotHarness) -> None:
    harness = fast
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    lobby = find_message(
        harness.discord.messages_in(harness.games_channel_id),
        button_label="Join",
    )
    await harness.alice.slash(
        "strife",
        subcommand="lobby blacklist-add",
        user=harness.carol,
        channel=harness.games_channel_id,
    )
    await harness.bob.click(lobby, label="Join")
    lobby = harness.discord.get_message(int(lobby["id"]))
    assert lobby is not None
    await harness.alice.click(lobby, label="Ready")
    lobby = harness.discord.get_message(int(lobby["id"]))
    assert lobby is not None
    await harness.bob.click(lobby, label="Ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="tictactoe thread missing after ready",
    )
    thread = harness.thread_for(harness.games_channel_id, name_contains="Tic-Tac-Toe")
    await _play_ttt_win(harness, thread.id)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    assert row["status"] == "completed"

    rematch = _rematch_message(harness)
    readies_before = {int(m["id"]) for m in _ready_lobbies(harness)}
    rematch_btn = next(
        b for b in buttons(rematch) if (b.label or "").startswith("Rematch")
    )
    await harness.alice.click(rematch, custom_id=rematch_btn.custom_id)
    rematch = harness.discord.get_message(int(rematch["id"]))
    assert rematch is not None
    label = next(
        b.label or "" for b in buttons(rematch) if (b.label or "").startswith("Rematch")
    )
    assert "1/2" in label
    assert {int(m["id"]) for m in _ready_lobbies(harness)} == readies_before

    eve = await harness.eve.click(rematch, custom_id=rematch_btn.custom_id)
    eve_blob = _interaction_blob(harness.eve, eve).lower()
    assert "not a player" in eve_blob or "cannot vote" in eve_blob
    assert {int(m["id"]) for m in _ready_lobbies(harness)} == readies_before

    rematch = harness.discord.get_message(int(rematch["id"]))
    assert rematch is not None
    rematch_btn = next(
        b for b in buttons(rematch) if (b.label or "").startswith("Rematch")
    )
    await harness.bob.click(rematch, custom_id=rematch_btn.custom_id)

    await harness.wait_for(
        lambda: any(
            int(m["id"]) not in readies_before for m in _ready_lobbies(harness)
        ),
        timeout=8.0,
        message="rematch lobby was not posted after both votes",
    )
    new_lobby = next(
        m for m in _ready_lobbies(harness) if int(m["id"]) not in readies_before
    )
    new_text = text(new_lobby)
    assert harness.alice.mention in new_text or harness.alice.name in new_text
    assert harness.bob.mention in new_text or harness.bob.name in new_text

    denied = await harness.carol.slash(
        "strife",
        subcommand="lobby join",
        creator=str(harness.alice.id),
        channel=harness.games_channel_id,
    )
    denied_blob = _interaction_blob(harness.carol, denied)
    assert "blacklist" in denied_blob.lower()
    settings = await harness.alice.click(new_lobby, label="Settings")
    settings_view = settings.message or (
        settings.followups[-1] if settings.followups else None
    )
    if settings_view is not None:
        settings_view = (
            harness.discord.get_message(int(settings_view["id"])) or settings_view
        )
        settings_blob = text(settings_view)
        if "Access" in " ".join(b.label or "" for b in buttons(settings_view)):
            clicked = await harness.alice.click(settings_view, label="Access")
            access = clicked.message or settings_view
            access = harness.discord.get_message(int(access["id"])) or access
            settings_blob = text(access)
        assert "carol" in settings_blob.lower() or "blacklist" in settings_blob.lower()


async def test_until_any_race_exactly_one_move(fast: BotHarness) -> None:
    harness = fast
    thread = await start_match(
        harness,
        "spyfall",
        creator=harness.alice,
        joiners=[harness.bob, harness.carol],
    )
    await harness.wait_for(
        lambda: any(
            (b.label or "") == "Pass" and not b.disabled
            for m in harness.thread_messages(thread.id)
            for b in buttons(m)
        ),
        timeout=8.0,
        message="spyfall Pass control never appeared",
    )
    board = find_message(harness.thread_messages(thread.id), button_label="Pass")
    pass_btn = next(b for b in buttons(board) if b.label == "Pass" and b.custom_id)
    bob_res, carol_res = await asyncio.gather(
        harness.bob.click_custom_id(board, pass_btn.custom_id),
        harness.carol.click_custom_id(board, pass_btn.custom_id),
    )
    blobs = (
        _interaction_blob(harness.bob, bob_res),
        _interaction_blob(harness.carol, carol_res),
    )
    polite = [
        b for b in blobs if "cannot act" in b.lower() or "not allowed" in b.lower()
    ]
    assert len(polite) == 1, blobs
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    pass_moves = [m for m in await harness.moves(row["id"]) if m["source"] == "pass"]
    assert len(pass_moves) == 1


async def test_non_player_click_rejected(fast: BotHarness) -> None:
    harness = fast
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = _board_ttt(harness, thread.id)
    before = text(board)
    tile = tile_button(board, 0, 0)
    result = await harness.eve.click(board, custom_id=tile.custom_id)
    blob = _interaction_blob(harness.eve, result)
    assert "not a player" in blob.lower()
    after = harness.discord.get_message(int(board["id"]))
    assert after is not None
    assert text(after) == before
    still = tile_button(after, 0, 0)
    assert not still.disabled
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    tile_moves = [
        m
        for m in await harness.moves(row["id"])
        if (m["source"] or "").startswith("tile_")
    ]
    assert tile_moves == []
