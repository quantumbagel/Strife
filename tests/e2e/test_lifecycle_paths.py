"""Lifecycle / rematch / router / writer / pool paths not covered by the area suites."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import asyncpg
import discord
import pytest

from strife.routing import prefixes as P
from tests.harness.bot import BotHarness
from tests.harness.driver import click_tile, forfeit, is_finished_status, start_match
from tests.harness.render import (
    all_public_text,
    buttons,
    find_board,
    find_lobby,
    find_message,
    refresh_message,
    selects,
    text,
)

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

_TIMER_SLACK_SECONDS = 8.0
_WIN = ((0, 0), (1, 0), (1, 1), (2, 0), (2, 2))

_PATHS_TOML = """\
key = "paths"
version = "1.0.0"
platform_version = "3.0.0"
dependencies = []
"""

_PATHS_INIT = "from .game import Paths\nGAME = Paths\n"

_PATHS_GAME = r"""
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
from strife.presentation.components import ActionRow, Button, ButtonStyle, LayoutView, ViewFile
from strife.presentation.game_ui import action_status, add_controls, game_container

_MODES = (
    "pass",
    "all",
    "conceal_go",
    "winner",
    "files",
    "badfiles",
    "boom_remove",
    "go",
)


@game_metadata_from(
    key="paths",
    name="Paths",
    summary="Coverage plugin for leftover lifecycle paths.",
    description="until=all, concealed go, files, removal errors, instant results.",
    player_count=PlayerCount(minimum=2, maximum=4),
    player_order=PlayerOrder.CREATOR_FIRST,
    bots=(BotSpec("easy", "Passes when allowed"),),
    settings=(
        SettingOption(
            key="mode",
            title="Mode",
            description="Which path to exercise",
            type=OptionType.CHOICE,
            default="pass",
            choices=_MODES,
        ),
    ),
)
class Paths(TurnBasedGame):
    def __init__(self, players, settings, rng):
        super().__init__(players, settings, rng)
        self.current = 0
        self.alive = {p.seat for p in players}

    def active_seats(self):
        return set(self.alive)

    def is_active(self, seat: int) -> bool:
        return seat in self.alive

    def remove_player(self, seat: int) -> None:
        if self.setting("mode", "pass") == "boom_remove":
            raise RuntimeError("paths remove_player exploded")
        self.alive.discard(seat)
        if self.current == seat:
            self.advance()

    def apply_move(self, move: Move) -> None:
        if move.source == "go":
            self.alive = {move.actor_seat}
            return
        if move.source in {"pass", "vote"}:
            self.advance()

    async def bot_move(self, request: BotRequest) -> Move:
        sources = request.sources or {"pass"}
        source = "pass" if "pass" in sources else next(iter(sources))
        return Move(actor_seat=request.seat, source=source, args={})

    def _outcome(self, winner: int | None = None) -> GameOutcome:
        seats = [p.seat for p in self.players]
        if winner is None:
            winner = next(iter(self.alive), seats[0])
        return GameOutcome(
            results={s: (Result.WIN if s == winner else Result.LOSS) for s in seats},
            summary={"winner": winner},
            description="",
            player_descriptions={s: ("Won" if s == winner else "Lost") for s in seats},
        )

    def _file_view(self, ctx: GameContext, *, bogus: bool) -> LayoutView:
        view = LayoutView()
        if bogus:
            view.files = ["not-a-viewfile"]
        else:
            view.files = [ViewFile(data=b"paths-bytes", filename="paths.bin")]
        container = game_container(
            ctx, lead=action_status(ctx, self.players[self.current])
        )
        row = ActionRow()
        row.add_button(Button(source="go", label="Go", style=ButtonStyle.PRIMARY))
        add_controls(container, ctx, row)
        view.add_container(container)
        return view

    async def play(self, ctx: GameContext) -> GameOutcome:
        mode = str(self.setting("mode", "pass"))
        if mode == "winner":
            return self._outcome(self.players[0].seat)
        if mode == "all":
            actors = {p.seat for p in self.players if not p.is_bot}
            await ctx.request_inputs(
                self.render(ctx, extra="vote"),
                actors=actors,
                sources={"vote"},
                until="all",
            )
            return self._outcome(self.players[0].seat)
        if mode == "conceal_go":
            await ctx.request_input(
                self.render(ctx, extra="go"),
                actor=self.current,
                sources={"go"},
                conceal_actors=True,
            )
            return self._outcome(self.current)
        if mode == "files":
            await ctx.request_input(
                self._file_view(ctx, bogus=False),
                actor=self.current,
                sources={"go"},
            )
            return self._outcome(self.current)
        if mode == "badfiles":
            await ctx.request_input(
                self._file_view(ctx, bogus=True),
                actor=self.current,
                sources={"go"},
            )
            return self._outcome(self.current)
        while len(self.alive) > 1:
            await self.take_turn(ctx, {"pass", "go"})
        winner = next(iter(self.alive), 0)
        return self._outcome(winner)

    def render(self, ctx: GameContext, *, lead=None, prefix_emoji=None, extra="pass"):
        view = LayoutView()
        container = game_container(
            ctx,
            lead=lead or action_status(ctx, self.players[self.current]),
            prefix_emoji=prefix_emoji,
        )
        row = ActionRow()
        row.add_button(Button(source=extra, label=extra.title(), style=ButtonStyle.PRIMARY))
        if extra != "go":
            row.add_button(Button(source="go", label="Go"))
        add_controls(container, ctx, row)
        view.add_container(container)
        return view
"""


def _write_paths(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "plugin.toml").write_text(_PATHS_TOML, encoding="utf-8")
    (dest / "__init__.py").write_text(_PATHS_INIT, encoding="utf-8")
    (dest / "game.py").write_text(_PATHS_GAME, encoding="utf-8")


def _short(
    *,
    consequence: str = "skip",
    seconds: int = 3,
    warning: int = 1,
    max_strikes: int = 3,
    hang: int = 45,
    mode: str | None = None,
) -> dict[str, Any]:
    paths: dict[str, Any] = {
        "enabled": True,
        "turn_timeout_consequence": consequence,
        "turn_timeout_seconds": seconds,
        "turn_timeout_max_strikes": max_strikes,
        "play_hang_seconds": hang,
    }
    if mode is not None:
        paths["settings_overrides"] = {"mode": mode}
    return {
        "defaults": {
            "turn_timeout_seconds": seconds,
            "turn_warning_seconds": warning,
            "play_hang_seconds": hang,
            "turn_timeout_max_strikes": max_strikes,
            "turn_timeout_consequence": consequence,
        },
        "games": {
            "tictactoe": {
                "turn_timeout_consequence": consequence,
                "turn_timeout_seconds": seconds,
                "turn_timeout_max_strikes": max_strikes,
                "settings_overrides": {"first_move": "creator"},
            },
            "paths": paths,
        },
    }


def _wait_budget(seconds: int) -> float:
    return float(seconds) + _TIMER_SLACK_SECONDS


async def _boot_paths(boot, *, mode: str = "pass", **timer_kw: Any) -> BotHarness:
    cfg = _short(mode=mode, **timer_kw)
    return await boot(plugins={"paths": _write_paths}, **cfg)


def _find_source(messages: list[dict[str, Any]], source: str) -> dict[str, Any]:
    for message in reversed(messages):
        if any(b.source == source for b in buttons(message)):
            return message
        if any(s.source == source for s in selects(message)):
            return message
    raise AssertionError(f"no message with source={source!r}")


def _ready_lobbies(harness: BotHarness) -> list[dict[str, Any]]:
    return [
        m
        for m in harness.discord.messages_in(harness.games_channel_id)
        if any(b.source == "ready" for b in buttons(m))
    ]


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


def _deny_view(harness: BotHarness, channel_id: int, *blocked) -> None:
    """Deny view_channel for *blocked* members via a CHANNEL_UPDATE overwrite."""
    fake = harness.discord
    guild = fake.guilds[harness.guild_id]
    view_bit = str(discord.Permissions(view_channel=True).value)
    overwrites: list[dict[str, Any]] = [
        {"id": str(guild.id), "type": 0, "allow": view_bit, "deny": "0"}
    ]
    for user in blocked:
        overwrites.append(
            {"id": str(user.id), "type": 1, "allow": "0", "deny": view_bit}
        )
    payload = fake.channels[channel_id].payload(fake)
    payload["permission_overwrites"] = overwrites
    if harness.bot is not None:
        harness.bot._connection.parse_channel_update(payload)


async def _play_ttt_win(harness: BotHarness, thread_id: int) -> None:
    board = find_board(harness, thread_id, source_prefix="tile_", count=9)
    actors = (harness.alice, harness.bob)
    for i, (col, row) in enumerate(_WIN):
        board = await click_tile(actors[i % 2], board, col, row)
    row = await harness.match_row(thread_id=thread_id)
    assert row is not None
    await harness.wait_status(row, "completed")


async def _wait_move(harness: BotHarness, match_id: int, source: str) -> None:
    async def _found() -> bool:
        return any(m["source"] == source for m in await harness.moves(match_id))

    await harness.wait_for(
        _found, timeout=15.0, message=f"move {source!r} never persisted"
    )


# ---------------------------------------------------------------------------
# Router: until=all acknowledgement, forfeit permission, empty server select
# ---------------------------------------------------------------------------


async def test_until_all_first_click_locks_in_choice(boot) -> None:
    harness = await _boot_paths(boot, mode="all", seconds=30)
    thread = await start_match(
        harness, "paths", creator=harness.alice, joiners=[harness.bob]
    )
    await harness.wait_for(
        lambda: any(
            b.source == "vote" and not b.disabled
            for m in harness.thread_messages(thread.id)
            for b in buttons(m)
        ),
        message="until=all vote never appeared",
    )
    board = _find_source(harness.thread_messages(thread.id), "vote")
    first = await harness.alice.click(board, source="vote")
    assert harness.shows(first.text(), "game.action_received"), first.text()
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    assert row["status"] == "live"
    votes = [m for m in await harness.moves(int(row["id"])) if m["source"] == "vote"]
    assert len(votes) == 1
    board = _find_source(harness.thread_messages(thread.id), "vote")
    await harness.bob.click(board, source="vote")
    finished = await harness.wait_status(row, "completed", "abandoned")
    assert is_finished_status(finished["status"])
    votes = [m for m in await harness.moves(int(row["id"])) if m["source"] == "vote"]
    assert len(votes) == 2


async def test_spectator_forfeit_button_is_not_in_game(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    catalog = await harness.eve.slash("strife", subcommand="catalog")
    scratch = catalog.message or harness.eve.ephemerals()[-1]
    forged = harness.signed_custom_id(P.FORFEIT, thread.id, "forfeit", {})
    denied = await harness.eve.click_custom_id(scratch, forged)
    blob = denied.text()
    assert harness.shows(blob, "errors.not_in_game"), blob
    live = await harness.match_row(match_id=int(row["id"]))
    assert live is not None and live["status"] == "live"


async def test_concurrent_two_player_forfeits_end_once(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    alice_res, bob_res = await asyncio.gather(
        harness.alice.slash("strife", subcommand="forfeit", channel=thread.id),
        harness.bob.slash("strife", subcommand="forfeit", channel=thread.id),
    )
    blobs = (alice_res.text(), bob_res.text())
    forfeited = [b for b in blobs if harness.shows(b, "match.forfeited")]
    ending = [
        b
        for b in blobs
        if harness.shows(b, "errors.game_ending")
        or harness.shows(b, "errors.no_session")
        or harness.shows(b, "errors.not_in_game")
    ]
    assert forfeited, blobs
    assert len(forfeited) + len(ending) == 2, blobs
    finished = await harness.wait_status(row, "abandoned", "completed")
    assert is_finished_status(finished["status"])
    results = await harness.player_results(int(row["id"]))
    assert results[harness.alice.id] == "loss" or results[harness.bob.id] == "loss"


async def test_empty_server_channel_select_is_noop(harness: BotHarness) -> None:
    opened = await harness.owner.slash("strife", subcommand="server")
    view = opened.message or harness.owner.ephemerals()[-1]
    view = harness.discord.get_message(int(view["id"])) or view
    channel_select = next(
        s for s in selects(view) if s.source == "channel" and s.custom_id
    )
    before = await harness.db.fetchval(
        "SELECT default_channel_id FROM guilds WHERE guild_id = $1",
        harness.guild_id,
    )
    await harness.owner.click_custom_id(
        view, channel_select.custom_id, component_type=8, values=[]
    )
    stored = await harness.db.fetchval(
        "SELECT default_channel_id FROM guilds WHERE guild_id = $1",
        harness.guild_id,
    )
    assert stored == before
    extra = harness.add_text_channel("tables")
    view = refresh_message(harness, view)
    await harness.owner.select(
        view, [str(extra.id)], custom_id=channel_select.custom_id
    )
    stored = await harness.db.fetchval(
        "SELECT default_channel_id FROM guilds WHERE guild_id = $1",
        harness.guild_id,
    )
    assert stored == extra.id


# ---------------------------------------------------------------------------
# Lifecycle service: concealed auto-pass without pass, removal crash, warning
# ---------------------------------------------------------------------------


async def test_concealed_go_timeout_injects_system_timeout(boot) -> None:
    seconds = 3
    harness = await _boot_paths(
        boot, mode="conceal_go", consequence="skip", seconds=seconds
    )
    harness.discord.close_dms(harness.alice.id)
    thread = await start_match(
        harness, "paths", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    await _wait_move(harness, int(row["id"]), "timeout")
    moves = await harness.moves(int(row["id"]))
    timeouts = [m for m in moves if m["source"] == "timeout"]
    assert timeouts
    assert timeouts[0]["kind"] == "system"
    assert not any(m["source"] == "pass" for m in moves)
    live = await harness.match_row(match_id=int(row["id"]))
    assert live is not None
    assert live["status"] in {"live", "completed", "abandoned"}


async def test_remove_player_exception_abandons_match(boot) -> None:
    harness = await _boot_paths(boot, mode="boom_remove", seconds=30)
    thread = await start_match(
        harness,
        "paths",
        creator=harness.alice,
        joiners=[harness.bob, harness.carol],
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    result = await harness.carol.slash(
        "strife", subcommand="forfeit", channel=thread.id
    )
    blob = result.text()
    assert harness.shows(blob, "match.forfeited"), blob
    await harness.wait_for(
        lambda: any(
            b.source in {"go", "pass"} and not b.disabled
            for m in harness.thread_messages(thread.id)
            for b in buttons(m)
        ),
        message="board controls missing after forfeit",
    )
    board = _find_source(harness.thread_messages(thread.id), "go")
    await harness.alice.click(board, source="go")
    finished = await harness.wait_status(row, "abandoned")
    assert finished["status"] == "abandoned"
    crash = all_public_text(harness, thread.id)
    assert harness.shows(crash, "match.session_crashed"), crash
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    find_lobby(harness, source="join")


async def test_turn_warning_skipped_when_window_shorter_than_two_ticks(boot) -> None:
    seconds = 3
    harness = await boot(
        plugins={"paths": _write_paths},
        tick_seconds=5.0,
        **_short(consequence="skip", seconds=seconds, warning=1, mode="pass"),
    )
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None

    async def _skipped() -> bool:
        live = await harness.match_row(match_id=int(row["id"]))
        if live is None:
            return False
        return any(
            m["source"] == "timeout" for m in await harness.moves(int(row["id"]))
        )

    await harness.wait_for(
        _skipped,
        timeout=_wait_budget(seconds) + 8.0,
        message="skip timeout never logged with a too-short warning window",
    )
    public = all_public_text(harness, thread.id)
    assert not harness.shows(public, "match.turn_warning"), public
    live = await harness.match_row(match_id=int(row["id"]))
    assert live is not None and live["status"] == "live"


async def test_strike_when_thread_is_gone_still_logs(boot) -> None:
    seconds = 3
    harness = await _boot_paths(
        boot, mode="pass", consequence="strike", seconds=seconds, max_strikes=20
    )
    thread = await start_match(
        harness, "paths", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    harness.discord.delete_channel_silently(thread.id)
    await _wait_move(harness, match_id, "timeout_strike")
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"


# ---------------------------------------------------------------------------
# bot.py: parent-channel delete, ready event, concurrent close, pool terminate
# ---------------------------------------------------------------------------


async def test_deleting_parent_channel_cancels_live_match(harness: BotHarness) -> None:
    other = harness.add_text_channel("tables")
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])
    harness.discord.user_delete_channel(harness.games_channel_id)
    await harness.settle()
    finished = await harness.wait_status(
        match_id, "abandoned", "cancelled", "errored", "completed"
    )
    assert is_finished_status(finished["status"])
    await harness.alice.slash("play", game="tictactoe", channel=other.id)
    find_message(harness.discord.messages_in(other.id), source="join")


async def test_shutdown_terminates_pool_after_close_timeout(boot, monkeypatch) -> None:
    import strife.bot as botmod

    # Product close waits this long before terminate(); shrink the constant only.
    monkeypatch.setattr(botmod, "_SHUTDOWN_POOL_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(botmod, "_SHUTDOWN_GAMES_TIMEOUT_SECONDS", 0.05)
    harness = await _boot_paths(boot, mode="winner", seconds=30)
    thread = await start_match(
        harness, "paths", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    await harness.wait_status(row, "completed", "abandoned")
    import strife.persistence.pool as pool_mod

    orig_close = pool_mod.Pool.close

    async def _slow_close(self) -> None:
        await asyncio.sleep(0.4)
        await orig_close(self)

    monkeypatch.setattr(pool_mod.Pool, "close", _slow_close)
    await harness.bot.close()
    assert harness.bot.is_closed()


# ---------------------------------------------------------------------------
# message.py: files without description, TypeError, disable_all edit fault
# ---------------------------------------------------------------------------


async def test_viewfile_without_description_still_attaches(boot) -> None:
    harness = await _boot_paths(boot, mode="files", seconds=30)
    thread = await start_match(
        harness, "paths", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None

    async def _attached() -> bool:
        return any(
            (m.get("attachments") or []) for m in harness.thread_messages(thread.id)
        )

    await harness.wait_for(_attached, message="paths board never attached a file")
    attached = [m for m in harness.thread_messages(thread.id) if m.get("attachments")]
    names = [str(a.get("filename") or "") for m in attached for a in m["attachments"]]
    assert any(n.endswith(".bin") for n in names), names
    board = _find_source(harness.thread_messages(thread.id), "go")
    await harness.alice.click(board, source="go")
    finished = await harness.wait_status(row, "completed", "abandoned")
    assert is_finished_status(finished["status"])


async def test_bad_files_entry_abandons_match(boot) -> None:
    harness = await _boot_paths(boot, mode="badfiles", seconds=30)
    thread = await start_match(
        harness, "paths", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await harness.wait_status(row, "abandoned", timeout=20.0)
    assert finished["status"] == "abandoned"
    blob = all_public_text(harness, thread.id)
    assert harness.shows(blob, "match.session_crashed"), blob
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    find_lobby(harness, source="join")


async def test_disable_all_survives_edit_failure(boot) -> None:
    harness = await _boot_paths(boot, mode="winner", seconds=30)

    async def _arm_board_disable_faults() -> None:
        await harness.wait_for(
            lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
            message="paths thread never appeared",
        )
        harness.discord.fail_next(
            "PATCH",
            "/channels/{channel_id}/messages/{message_id}",
            status=500,
        )

    thread, _ = await asyncio.gather(
        start_match(harness, "paths", creator=harness.alice, joiners=[harness.bob]),
        _arm_board_disable_faults(),
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await harness.wait_status(row, "completed", "abandoned")
    assert is_finished_status(finished["status"])
    rematch = await harness.wait_live_rematch()
    assert any(b.source == "vote" for b in buttons(rematch))


# ---------------------------------------------------------------------------
# rematch.py: privacy, creator reassignment, view_channel, uninstall, PATCH
# ---------------------------------------------------------------------------


async def test_rematch_private_lobby_keeps_privacy(harness: BotHarness) -> None:
    await harness.alice.slash(
        "play",
        game="tictactoe",
        private=True,
        channel=harness.games_channel_id,
    )
    lobby = find_lobby(harness, source="join")
    assert harness.shows(text(lobby), "lobby.private_indicator")
    requested = await harness.bob.click(lobby, source="join")
    assert harness.shows(requested.text(), "lobby.request_sent")
    lobby = refresh_message(harness, lobby)
    approve = next(s for s in selects(lobby) if s.source == "approve" and s.custom_id)
    await harness.alice.select(
        lobby, [str(harness.bob.id)], custom_id=approve.custom_id
    )
    lobby = refresh_message(harness, lobby)
    await harness.alice.click(lobby, source="ready")
    lobby = refresh_message(harness, lobby)
    await harness.bob.click(lobby, source="ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="private tictactoe thread missing",
    )
    thread = harness.thread_for(
        harness.games_channel_id, name_contains=harness.game_name("tictactoe")
    )
    await _play_ttt_win(harness, thread.id)
    rematch = await harness.wait_live_rematch()
    before = {int(m["id"]) for m in _ready_lobbies(harness)}
    await harness.alice.click(rematch, source="vote")
    rematch = refresh_message(harness, rematch)
    await harness.bob.click(rematch, source="vote")
    await harness.wait_for(
        lambda: any(int(m["id"]) not in before for m in _ready_lobbies(harness)),
        timeout=8.0,
        message="private rematch never posted a lobby",
    )
    new_lobby = next(m for m in _ready_lobbies(harness) if int(m["id"]) not in before)
    blob = text(new_lobby)
    assert harness.shows(blob, "lobby.private_indicator"), blob
    assert not any(b.source == "join" for b in buttons(new_lobby)), blob


async def test_rematch_after_creator_forfeit_reassigns_host(boot) -> None:
    harness = await _boot_paths(boot, mode="pass", seconds=30)
    thread = await start_match(
        harness,
        "paths",
        creator=harness.alice,
        joiners=[harness.bob, harness.carol],
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    forfeited = await harness.alice.slash(
        "strife", subcommand="forfeit", channel=thread.id
    )
    assert harness.shows(forfeited.text(), "match.forfeited")
    await harness.wait_for(
        lambda: any(
            b.source == "go" and not b.disabled
            for m in harness.thread_messages(thread.id)
            for b in buttons(m)
        ),
        message="go control missing after creator forfeit",
    )
    board = _find_source(harness.thread_messages(thread.id), "go")
    await harness.bob.click(board, source="go")
    finished = await harness.wait_status(row, "completed", "abandoned")
    assert is_finished_status(finished["status"])
    rematch = await harness.wait_live_rematch()
    alice_denied = await harness.alice.click(rematch, source="vote")
    assert harness.shows(alice_denied.text(), "errors.rematch_not_eligible")
    rematch = refresh_message(harness, rematch)
    before = {int(m["id"]) for m in _ready_lobbies(harness)}
    await harness.bob.click(rematch, source="vote")
    rematch = refresh_message(harness, rematch)
    await harness.carol.click(rematch, source="vote")
    await harness.wait_for(
        lambda: any(int(m["id"]) not in before for m in _ready_lobbies(harness)),
        timeout=8.0,
        message="rematch after creator forfeit never posted a lobby",
    )
    new_lobby = next(m for m in _ready_lobbies(harness) if int(m["id"]) not in before)
    blob = text(new_lobby)
    assert harness.alice.mention not in blob
    assert harness.bob.mention in blob or harness.bob.name in blob
    assert harness.carol.mention in blob or harness.carol.name in blob


async def test_rematch_denied_when_voter_cannot_view_channel(boot) -> None:
    harness = await _boot_paths(boot, mode="winner", seconds=30)
    thread = await start_match(
        harness, "paths", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    await harness.wait_status(row, "completed")
    rematch = await harness.wait_live_rematch()
    await harness.alice.click(rematch, source="vote")
    rematch = refresh_message(harness, rematch)
    _deny_view(harness, harness.games_channel_id, harness.bob)
    denied = await harness.bob.click(rematch, source="vote")
    blob = denied.text()
    assert harness.shows(blob, "errors.rematch_unavailable"), blob
    rematch = refresh_message(harness, rematch)
    vote = next(b for b in buttons(rematch) if b.source == "vote")
    assert not vote.disabled


async def test_rematch_vote_after_uninstall_is_unavailable(boot) -> None:
    harness = await _boot_paths(boot, mode="winner", seconds=30)
    thread = await start_match(
        harness, "paths", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    await harness.wait_status(row, "completed")
    rematch = await harness.wait_live_rematch()
    await harness.alice.click(rematch, source="vote")
    rematch = refresh_message(harness, rematch)
    await harness.owner.say(harness.games_channel_id, "strife/uninstall paths confirm")
    await harness.settle()
    denied = await harness.bob.click(rematch, source="vote")
    blob = denied.text()
    assert harness.shows(blob, "errors.rematch_unavailable"), blob


async def test_rematch_still_posts_when_disable_edit_fails(boot) -> None:
    harness = await _boot_paths(boot, mode="winner", seconds=30)
    thread = await start_match(
        harness, "paths", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    await harness.wait_status(row, "completed")
    rematch = await harness.wait_live_rematch()
    await harness.alice.click(rematch, source="vote")
    rematch = refresh_message(harness, rematch)
    before = {int(m["id"]) for m in _ready_lobbies(harness)}
    harness.discord.fail_next(
        "PATCH", "/channels/{channel_id}/messages/{message_id}", status=500
    )
    await harness.bob.click(rematch, source="vote")
    await harness.wait_for(
        lambda: any(int(m["id"]) not in before for m in _ready_lobbies(harness)),
        timeout=8.0,
        message="rematch lobby never posted after disable-edit 500",
    )


async def test_taken_over_seat_cannot_vote_rematch(boot) -> None:
    seconds = 3
    harness = await _boot_paths(
        boot, mode="pass", consequence="abandon", seconds=seconds
    )
    thread = await start_match(
        harness,
        "paths",
        creator=harness.alice,
        joiners=[harness.bob, harness.carol],
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    await _wait_move(harness, int(row["id"]), "bot_takeover")
    await harness.wait_for(
        lambda: any(
            b.source == "go" and not b.disabled
            for m in harness.thread_messages(thread.id)
            for b in buttons(m)
        ),
        timeout=_wait_budget(seconds),
        message="go never returned after takeover",
    )
    board = _find_source(harness.thread_messages(thread.id), "go")
    await harness.bob.click(board, source="go")
    finished = await harness.wait_status(row, "completed", "abandoned")
    assert is_finished_status(finished["status"])
    rematch = await harness.wait_live_rematch()
    denied = await harness.alice.click(rematch, source="vote")
    assert harness.shows(denied.text(), "errors.rematch_not_eligible")
    rematch = refresh_message(harness, rematch)
    vote = next(b for b in buttons(rematch) if b.source == "vote")
    assert not vote.disabled


async def test_completed_match_keeps_the_taken_over_seats_result(boot) -> None:
    """A bot finished Alice's seat and the game gave that seat the win: she wins."""
    seconds = 3
    harness = await _boot_paths(
        boot, mode="all", consequence="abandon", seconds=seconds
    )
    thread = await start_match(
        harness, "paths", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    assert (await harness.player_seats(match_id))[harness.alice.id] == 0
    await harness.wait_for(
        lambda: any(
            b.source == "vote" and not b.disabled
            for m in harness.thread_messages(thread.id)
            for b in buttons(m)
        ),
        message="until=all vote never appeared",
    )
    # Bob answers; Alice sits out, a bot answers for her, and "all" mode
    # reports seat 0 (Alice) as the winner.
    board = _find_source(harness.thread_messages(thread.id), "vote")
    await harness.bob.click(board, source="vote")
    finished = await harness.wait_status(
        match_id, "completed", "abandoned", timeout=_wait_budget(seconds) + 10
    )
    assert finished["status"] == "completed"
    assert "bot_takeover" in [m["source"] for m in await harness.moves(match_id)]
    results = await harness.player_results(match_id)
    assert results == {harness.alice.id: "win", harness.bob.id: "loss"}, results
    stats = {
        int(r["user_id"]): (r["wins"], r["losses"], r["draws"])
        for r in await harness.db.fetch(
            "SELECT user_id, wins, losses, draws FROM user_game_stats "
            "WHERE game_key = 'paths'"
        )
    }
    assert stats[harness.alice.id] == (1, 0, 0), stats
    assert stats[harness.bob.id] == (0, 1, 0), stats
    card = await harness.wait_live_rematch()
    blob = text(card)
    assert not harness.shows(blob, "match.result_taken_over"), blob
    alice_line = next(
        line for line in blob.splitlines() if str(harness.alice.id) in line
    )
    assert "Won" in alice_line, blob


async def test_abandoned_match_stores_the_taken_over_seat_as_a_loss(boot) -> None:
    """A match that ends abandoned keeps an AFK seat a loss, even if the game says win."""
    seconds = 3
    harness = await _boot_paths(
        boot, mode="pass", consequence="abandon", seconds=seconds
    )
    thread = await start_match(
        harness, "paths", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    await _wait_move(harness, match_id, "bot_takeover")
    # Bob quits: the game reports Alice's (bot-held) seat as the winner.
    await forfeit(harness.bob, thread.id)
    finished = await harness.wait_status(match_id, "abandoned", "completed")
    assert finished["status"] == "abandoned"
    results = await harness.player_results(match_id)
    assert results == {harness.alice.id: "loss", harness.bob.id: "loss"}, results
    stats = {
        int(r["user_id"]): (r["wins"], r["losses"], r["draws"])
        for r in await harness.db.fetch(
            "SELECT user_id, wins, losses, draws FROM user_game_stats "
            "WHERE game_key = 'paths'"
        )
    }
    assert stats[harness.alice.id] == (0, 1, 0), stats
    card = await harness.wait_live_rematch()
    assert harness.shows(text(card), "match.result_taken_over"), text(card)
    # Bob's vote redraws the card from the rematch offer: still the AFK loss.
    await harness.bob.click(card, source="vote")
    card = refresh_message(harness, card)
    assert harness.shows(text(card), "match.result_taken_over"), text(card)


# ---------------------------------------------------------------------------
# writer.py / pool.py: serialization retry, blocked stop, post-fail click
# ---------------------------------------------------------------------------


async def test_serialization_failure_retries_and_persists_move(
    harness: BotHarness, monkeypatch
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    import strife.session.writer as writer_mod

    # Sequences survive the aborted insert so the retry can succeed.
    monkeypatch.setattr(writer_mod, "_RETRY_INITIAL_SECONDS", 0.05)
    await harness.db.execute(
        """
        CREATE SEQUENCE IF NOT EXISTS strife_paths_retry_seq;
        CREATE OR REPLACE FUNCTION strife_paths_serialize_once() RETURNS trigger AS $$
        BEGIN
          IF nextval('strife_paths_retry_seq') = 1 THEN
            RAISE EXCEPTION 'serialization' USING ERRCODE = '40001';
          END IF;
          RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        DROP TRIGGER IF EXISTS strife_paths_serialize_once ON moves;
        CREATE TRIGGER strife_paths_serialize_once
        BEFORE INSERT ON moves
        FOR EACH ROW EXECUTE FUNCTION strife_paths_serialize_once();
        """
    )
    await click_tile(harness.alice, board, 0, 0)
    await _wait_move(harness, match_id, "tile_00")
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    await click_tile(harness.bob, board, 1, 0)
    await _wait_move(harness, match_id, "tile_10")


async def test_writer_stop_during_blocked_append(boot, monkeypatch) -> None:
    import strife.session.writer as writer_mod

    # Drain-on-cancel waits this long; shrink so close does not sit on the lock.
    monkeypatch.setattr(writer_mod, "_CANCEL_APPEND_SECONDS", 0.05)
    harness = await boot()
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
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
        await harness.bot.close()
        await conn.execute("COMMIT")
        await asyncio.gather(click, return_exceptions=True)
    finally:
        if not conn.is_closed():
            await conn.close()
    assert harness.bot.is_closed()
    stored = await harness.match_row(match_id=match_id)
    assert stored is not None and stored["status"] == "live"
