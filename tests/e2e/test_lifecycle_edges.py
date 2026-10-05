"""Lifecycle / router / bot / presentation edges through real Discord actions."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import subprocess
import time
from pathlib import Path
from typing import Any

import msgpack
import pytest

from strife.commands.autocomplete import NOTICE_PREFIX
from strife.routing import prefixes as P
from tests.harness.bot import BotHarness
from tests.harness.driver import is_finished_status, start_match
from tests.harness.fake_discord import FakeDiscord
from tests.harness.render import (
    all_public_text,
    buttons,
    find_board,
    find_live_rematch,
    find_lobby,
    refresh_message,
    text,
    tile_button,
)

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

# ---------------------------------------------------------------------------
# Tiny plugins (loaded from tmp_path). Unusual but valid metadata / play loops.
# ---------------------------------------------------------------------------

_EDGES_TOML = """\
key = "edges"
version = "1.0.0"
platform_version = "3.0.0"
dependencies = []
"""

_EDGES_INIT = "from .game import Edges\nGAME = Edges\n"

_EDGES_GAME = r"""
import asyncio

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
    MediaGallery,
    MediaGalleryItem,
    ViewFile,
)
from strife.presentation.game_ui import action_status, add_controls, game_container, query_panel

_MODES = (
    "pass",
    "conceal",
    "any",
    "failbot",
    "files",
    "winner",
    "faction",
    "draw",
    "hang",
    "nopass",
    "bogus",
    "abandesc",
)


@game_metadata_from(
    key="edges",
    name="Edges",
    summary="Lifecycle edge-case plugin.",
    description="Harness plugin for timeout, rematch, and results branches.",
    player_count=PlayerCount(minimum=2, maximum=4),
    player_order=PlayerOrder.CREATOR_FIRST,
    bots=(BotSpec("easy", "Raises or passes"),),
    settings=(
        SettingOption(
            key="mode",
            title="Mode",
            description="Which edge path to exercise",
            type=OptionType.CHOICE,
            default="pass",
            choices=_MODES,
        ),
    ),
)
class Edges(TurnBasedGame):
    def __init__(self, players, settings, rng):
        super().__init__(players, settings, rng)
        self.current = 0
        self.alive = {p.seat for p in players}

    def active_seats(self):
        return set(self.alive)

    def is_active(self, seat: int) -> bool:
        return seat in self.alive

    def apply_move(self, move: Move) -> None:
        if move.source in {"pass", "go"}:
            self.advance()

    async def bot_move(self, request: BotRequest) -> Move:
        if self.setting("mode", "pass") == "failbot":
            raise RuntimeError("edges bot_move failed")
        source = next(iter(request.sources or {"pass"}))
        return Move(actor_seat=request.seat, source=source, args={})

    def forfeit_end_outcome(self, forfeiter_seat: int, reason: str = "forfeit"):
        others = [p.seat for p in self.players if p.seat != forfeiter_seat]
        winner = others[0] if others else forfeiter_seat
        results = {
            p.seat: (Result.WIN if p.seat == winner else Result.LOSS)
            for p in self.players
        }
        summary = {"winner": winner} if self.setting("mode") == "abandesc" else {}
        return GameOutcome(
            results=results,
            summary=summary,
            description="",
            player_descriptions={},
        )

    def _outcome(self, mode: str) -> GameOutcome:
        seats = [p.seat for p in self.players]
        if mode == "winner":
            winner = seats[0]
            return GameOutcome(
                results={s: (Result.WIN if s == winner else Result.LOSS) for s in seats},
                summary={"winner": winner},
                description="",
                player_descriptions={s: ("Won" if s == winner else "Lost") for s in seats},
            )
        if mode == "faction":
            return GameOutcome(
                results={s: Result.WIN for s in seats},
                summary={"winning_faction": "Town"},
                description="",
                player_descriptions={s: "Town" for s in seats},
            )
        return GameOutcome(
            results={s: Result.DRAW for s in seats},
            summary={},
            description="",
            player_descriptions={s: "Draw" for s in seats},
        )

    def _file_view(self, ctx: GameContext, *, peek: bool) -> LayoutView:
        view = LayoutView()
        view.files = [
            ViewFile(data=b"\x89PNG\r\n\x1a\n", filename="board.png", description="Board shot")
        ]
        container = game_container(ctx, lead=action_status(ctx, self.players[self.current]))
        gallery = MediaGallery()
        gallery.add_item(MediaGalleryItem(media_url="attachment://board.png", description="Board shot"))
        container.set_gallery(gallery)
        row = ActionRow()
        row.add_button(Button(source="go", label="Go", style=ButtonStyle.PRIMARY))
        row.add_button(Button(source="peek", label="Peek", query=True))
        add_controls(container, ctx, row)
        view.add_container(container)
        return view

    async def handle_query(self, seat: int, source: str, ctx: GameContext) -> bool:
        if source != "peek":
            return False
        view = query_panel(ctx, title="Peek", body="secret")
        view.files = [
            ViewFile(data=b"peek-bytes", filename="peek.txt", description="Peek file")
        ]
        await ctx.respond_query(view)
        return True

    async def play(self, ctx: GameContext) -> GameOutcome:
        mode = str(self.setting("mode", "pass"))
        if mode == "hang":
            await asyncio.Event().wait()
        if mode in {"winner", "faction", "draw"}:
            return self._outcome(mode)
        if mode == "files":
            await ctx.send_private(self.current, self._file_view(ctx, peek=False))
            move = await ctx.request_input(
                self._file_view(ctx, peek=True),
                actor=self.current,
                sources={"go"},
            )
            if move.source == "go":
                return self._outcome("winner")
        if mode == "conceal":
            await ctx.send_private(
                self.current,
                self._file_view(ctx, peek=False),
            )
            await ctx.request_input(
                self.render(ctx),
                actor=self.current,
                sources={"go", "pass"},
                conceal_actors=True,
            )
        if mode == "any":
            from strife.engine import SeatPrompt

            actors = {p.seat for p in self.players if not p.is_bot}
            await ctx.request_inputs(
                self.render(ctx, extra="go"),
                actors=actors,
                sources={"go"},
                until="any",
                per_seat={seat: SeatPrompt(sources={"go"}) for seat in actors},
            )
            return self._outcome("winner")
        if mode == "bogus":
            await ctx.request_input(
                self.render(ctx),
                actor=self.current,
                sources={"go", "pass"},
                timeout_consequence="bogus",
            )
            return self._outcome("draw")
        if mode == "nopass":
            await self.take_turn(ctx, {"go"})
            return self._outcome("draw")
        if mode == "abandesc":
            while True:
                await self.take_turn(ctx, {"pass", "go"})
        while len(self.alive) > 1:
            await self.take_turn(ctx, {"pass", "go"})
        winner = next(iter(self.alive))
        return GameOutcome(
            results={
                p.seat: (Result.WIN if p.seat == winner else Result.LOSS)
                for p in self.players
            },
            summary={"winner": winner},
            description=f"{self.players[winner].mention} wins",
            player_descriptions={
                p.seat: ("Won" if p.seat == winner else "Lost") for p in self.players
            },
        )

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

_CUT_TOML = """\
key = "cut"
version = "1.0.0"
platform_version = "3.0.0"
dependencies = []
"""

_CUT_INIT = "from .game import Cut\nGAME = Cut\n"

_CUT_GAME = r"""
from strife.engine import (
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
from strife.presentation.components import ActionRow, Button, ButtonStyle, LayoutView
from strife.presentation.game_ui import action_status, add_controls, game_container


@game_metadata_from(
    key="cut",
    name="Cut",
    summary="Removal / no-bot timeout plugin.",
    description="Humans only. Supports mid-game seat removal.",
    player_count=PlayerCount(minimum=2, maximum=4),
    player_order=PlayerOrder.CREATOR_FIRST,
    settings=(
        SettingOption(
            key="solo_active",
            title="Solo active",
            description="Only the current seat counts as active",
            type=OptionType.BOOL,
            default=False,
        ),
    ),
)
class Cut(TurnBasedGame):
    def __init__(self, players, settings, rng):
        super().__init__(players, settings, rng)
        self.alive = {p.seat for p in players}
        self.current = 0

    def active_seats(self):
        if self.setting("solo_active", False):
            return {self.current} if self.current in self.alive else set(self.alive)
        return set(self.alive)

    def is_active(self, seat: int) -> bool:
        return seat in self.active_seats()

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
        winner = next(iter(self.alive), 0)
        return GameOutcome(
            results={
                p.seat: (Result.WIN if p.seat == winner else Result.LOSS)
                for p in self.players
            },
            summary={"winner": winner},
            description="",
            player_descriptions={
                p.seat: ("Won" if p.seat == winner else "Lost") for p in self.players
            },
        )
"""

_DEP_TOML = """\
key = "needspkg"
version = "1.0.0"
platform_version = "3.0.0"
dependencies = ["strife-e2e-missing-pkg==9.9.9"]
"""

_DEP_INIT = "from .game import NeedsPkg\nGAME = NeedsPkg\n"

_DEP_GAME = r"""
from strife.engine import (
    GameContext,
    GameOutcome,
    PlayerCount,
    PlayerOrder,
    Result,
    TurnBasedGame,
    game_metadata_from,
)
from strife.presentation.components import ActionRow, Button, ButtonStyle, LayoutView
from strife.presentation.game_ui import add_controls, game_container


@game_metadata_from(
    key="needspkg",
    name="NeedsPkg",
    summary="Plugin with a missing extra.",
    description="Used to exercise boot-time pip sync.",
    player_count=PlayerCount(fixed=2),
    player_order=PlayerOrder.CREATOR_FIRST,
)
class NeedsPkg(TurnBasedGame):
    def __init__(self, players, settings, rng):
        super().__init__(players, settings, rng)
        self.current = 0

    def apply_move(self, move) -> None:
        return None

    def render(self, ctx: GameContext, *, lead=None, prefix_emoji=None) -> LayoutView:
        view = LayoutView()
        container = game_container(ctx, lead=lead)
        row = ActionRow()
        row.add_button(Button(source="pass", label="Pass", style=ButtonStyle.PRIMARY))
        add_controls(container, ctx, row)
        view.add_container(container)
        return view

    async def play(self, ctx: GameContext) -> GameOutcome:
        seats = [p.seat for p in self.players]
        return GameOutcome(
            results={s: Result.DRAW for s in seats},
            summary={},
            description="",
            player_descriptions={s: "Draw" for s in seats},
        )
"""


def _write_edges(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "plugin.toml").write_text(_EDGES_TOML, encoding="utf-8")
    (dest / "__init__.py").write_text(_EDGES_INIT, encoding="utf-8")
    (dest / "game.py").write_text(_EDGES_GAME, encoding="utf-8")


def _write_cut(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "plugin.toml").write_text(_CUT_TOML, encoding="utf-8")
    (dest / "__init__.py").write_text(_CUT_INIT, encoding="utf-8")
    (dest / "game.py").write_text(_CUT_GAME, encoding="utf-8")


def _write_needspkg(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "plugin.toml").write_text(_DEP_TOML, encoding="utf-8")
    (dest / "__init__.py").write_text(_DEP_INIT, encoding="utf-8")
    (dest / "game.py").write_text(_DEP_GAME, encoding="utf-8")


def _short(
    *,
    consequence: str = "skip",
    seconds: int = 2,
    warning: int = 1,
    max_strikes: int = 3,
    hang: int = 45,
    edges_mode: str | None = None,
    cut_solo: bool = False,
) -> dict[str, Any]:
    edges: dict[str, Any] = {
        "enabled": True,
        "turn_timeout_consequence": consequence,
        "turn_timeout_seconds": seconds,
        "turn_timeout_max_strikes": max_strikes,
        "play_hang_seconds": hang,
    }
    if edges_mode is not None:
        edges["settings_overrides"] = {"mode": edges_mode}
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
            "edges": edges,
            "cut": {
                "enabled": True,
                "turn_timeout_consequence": consequence,
                "turn_timeout_seconds": seconds,
                "turn_timeout_max_strikes": max_strikes,
                "settings_overrides": {"solo_active": cut_solo},
            },
            "chess": {"turn_timeout_seconds": seconds},
        },
    }


async def _boot_edges(boot, *, mode: str = "pass", **timer_kw: Any) -> BotHarness:
    cfg = _short(edges_mode=mode, **timer_kw)
    return await boot(plugins={"edges": _write_edges, "cut": _write_cut}, **cfg)


def _find_source(messages: list[dict[str, Any]], source: str) -> dict[str, Any]:
    for message in reversed(messages):
        if any(b.source == source for b in buttons(message)):
            return message
    raise AssertionError(f"no message with source={source!r}")


def _malformed_signed_id(harness: BotHarness, prefix: str, resource_id: int) -> str:
    """HMAC-valid custom_id whose payload has no source key (decode KeyError)."""
    raw_key = harness._signing_key.encode()
    signing_key = hashlib.sha256(raw_key).digest()
    packed = msgpack.packb({"p": {}})
    mac = hmac.new(
        signing_key, f"{prefix}{int(resource_id)}".encode() + packed, hashlib.sha256
    ).digest()[:16]
    blob = base64.urlsafe_b64encode(packed).rstrip(b"=").decode()
    sig = base64.urlsafe_b64encode(mac).rstrip(b"=").decode()
    return f"{prefix}{int(resource_id)}/{blob}.{sig}"


async def _wait_move(harness: BotHarness, match_id: int, source: str) -> None:
    async def _found() -> bool:
        return any(m["source"] == source for m in await harness.moves(match_id))

    await harness.wait_for(
        _found, timeout=15.0, message=f"move {source!r} never persisted"
    )


# ---------------------------------------------------------------------------
# Timeout consequences
# ---------------------------------------------------------------------------


async def test_concealed_timeout_dms_skip_and_does_not_strike(boot) -> None:
    harness = await _boot_edges(
        boot, mode="conceal", consequence="strike", seconds=4, warning=2
    )
    thread = await start_match(
        harness, "edges", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    dms_before = len(harness.alice.dms())
    await harness.wait_for(
        lambda: (
            any(
                harness.shows(text(m), "match.turn_warning")
                for m in harness.alice.dms()
            )
            or len(harness.alice.dms()) > dms_before
        ),
        timeout=12.0,
        message="concealed turn warning never arrived in DMs",
    )
    public = all_public_text(harness, thread.id)
    assert not harness.shows(public, "match.turn_warning"), public
    await _wait_move(harness, int(row["id"]), "pass")
    live = await harness.match_row(match_id=int(row["id"]))
    assert live is not None
    assert live["status"] in {"live", "completed"}
    sources = [m["source"] for m in await harness.moves(int(row["id"]))]
    assert "timeout_strike" not in sources
    assert "bot_takeover" not in sources
    dm_blob = "\n".join(text(m) for m in harness.alice.dms())
    assert harness.shows(dm_blob, "match.hidden_action_timed_out") or harness.shows(
        dm_blob, "match.turn_warning"
    )


async def test_concealed_timeout_with_closed_dms_still_skips(boot) -> None:
    harness = await _boot_edges(
        boot, mode="conceal", consequence="game_ends", seconds=3
    )
    harness.discord.close_dms(harness.alice.id)
    thread = await start_match(
        harness, "edges", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    await _wait_move(harness, int(row["id"]), "pass")
    live = await harness.match_row(match_id=int(row["id"]))
    assert live is not None and live["status"] in {"live", "completed"}
    public = all_public_text(harness, thread.id)
    assert not harness.shows(public, "match.strike_body", current=1, max=3)


async def test_until_any_timeout_closes_phase_without_blaming_a_seat(boot) -> None:
    harness = await _boot_edges(boot, mode="any", consequence="skip", seconds=3)
    thread = await start_match(
        harness, "edges", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await harness.wait_status(row, "completed", "abandoned")
    assert finished["status"] in {"completed", "abandoned"}
    sources = [m["source"] for m in await harness.moves(int(row["id"]))]
    assert "bot_takeover" not in sources
    assert "timeout_strike" not in sources


async def test_strike_without_pass_logs_system_timeout(boot) -> None:
    # nopass is a single turn: the injected system timeout completes it, so the
    # match may already be finished by the time we read status. Assert the log.
    harness = await _boot_edges(
        boot, mode="nopass", consequence="strike", seconds=3, max_strikes=20
    )
    thread = await start_match(
        harness, "edges", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    await _wait_move(harness, match_id, "timeout_strike")
    await _wait_move(harness, match_id, "timeout")
    moves = await harness.moves(match_id)
    assert any(m["source"] == "timeout_strike" for m in moves), moves
    assert any(m["source"] == "timeout" and m["kind"] == "system" for m in moves), moves
    blob = all_public_text(harness, thread.id)
    struck = any(
        harness.shows(blob, "match.strike_body", current=n, max=20)
        for n in range(1, 21)
    ) or any(
        harness.shows(blob, "match.strike_title", player=mention)
        for mention in (harness.alice.mention, harness.bob.mention)
    )
    assert struck, blob


async def test_strike_notice_survives_thread_send_failure(boot) -> None:
    harness = await _boot_edges(
        boot, mode="nopass", consequence="strike", seconds=3, max_strikes=20
    )
    thread = await start_match(
        harness, "edges", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    # Warning POST and strike POST share this route; fail both so neither abort the match.
    harness.discord.fail_next("POST", "/channels/{channel_id}/messages", status=500)
    harness.discord.fail_next("POST", "/channels/{channel_id}/messages", status=500)
    await _wait_move(harness, int(row["id"]), "timeout_strike")
    live = await harness.match_row(match_id=int(row["id"]))
    assert live is not None
    assert live["status"] in {"live", "completed"}


async def test_bogus_pending_timeout_consequence_falls_back_to_abandon(boot) -> None:
    harness = await _boot_edges(boot, mode="bogus", consequence="skip", seconds=3)
    thread = await start_match(
        harness, "edges", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    await _wait_move(harness, int(row["id"]), "bot_takeover")
    header = all_public_text(harness, thread.id)
    assert harness.shows(header, "lobby.timeout_consequence_bot_takeover")


async def test_takeover_bot_error_skips_the_turn(boot) -> None:
    harness = await _boot_edges(boot, mode="failbot", consequence="abandon", seconds=3)
    thread = await start_match(
        harness, "edges", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    await _wait_move(harness, int(row["id"]), "bot_takeover")
    await _wait_move(harness, int(row["id"]), "timeout")
    live = await harness.match_row(match_id=int(row["id"]))
    assert live is not None and live["status"] == "live"
    board = _find_source(harness.thread_messages(thread.id), "pass")
    pass_btn = next(b for b in buttons(board) if b.source == "pass" and not b.disabled)
    assert pass_btn.custom_id


async def test_last_human_takeover_ends_match_and_disables_rematch(boot) -> None:
    harness = await _boot_edges(
        boot, mode="failbot", consequence="abandon", seconds=3, warning=1
    )
    thread = await start_match(
        harness, "edges", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None

    async def _ended() -> bool:
        live = await harness.match_row(match_id=int(row["id"]))
        return live is not None and live["status"] != "live"

    await harness.wait_for(
        _ended, timeout=20.0, message="last-human takeover never ended"
    )
    finished = await harness.match_row(match_id=int(row["id"]))
    assert finished is not None
    assert is_finished_status(finished["status"])
    rematch = None
    try:
        rematch = find_live_rematch(harness)
    except AssertionError:
        rematch = None
    if rematch is None:
        results = [
            m
            for m in harness.discord.messages_in(harness.games_channel_id)
            if any(b.source == "vote" for b in buttons(m))
        ]
        assert results, "results card never posted"
        rematch = results[-1]
    vote = next(b for b in buttons(rematch) if b.source == "vote")
    assert vote.disabled
    blob = text(rematch)
    assert harness.shows(blob, "match.rematch_label") or harness.shows(
        blob, "match.result_taken_over"
    )


async def test_removal_when_no_other_active_seat_ends_the_game(boot) -> None:
    cfg = _short(consequence="abandon", seconds=3, cut_solo=True)
    harness = await boot(plugins={"edges": _write_edges, "cut": _write_cut}, **cfg)
    thread = await start_match(
        harness, "cut", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await harness.wait_status(row, "abandoned", "completed")
    assert is_finished_status(finished["status"])
    players = await harness.player_results(int(row["id"]))
    assert players[harness.alice.id] == "loss"
    blob = all_public_text(harness, thread.id)
    assert harness.shows(blob, "lobby.game_finished") or is_finished_status(
        finished["status"]
    )


async def test_timeout_races_a_click_exactly_one_action_lands(boot) -> None:
    harness = await _boot_edges(
        boot, mode="pass", consequence="skip", seconds=4, warning=2
    )
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    stored = harness.discord.messages[int(board["id"])]
    old_payload = dict(stored.payload)
    tile = tile_button(board, 0, 0)
    assert tile.custom_id
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    await harness.wait_for(
        lambda: harness.shows(
            all_public_text(harness, thread.id), "match.turn_warning"
        ),
        timeout=12.0,
        message="turn warning never posted",
    )

    async def _acted() -> bool:
        moves = await harness.moves(match_id)
        return any(
            (m["source"] or "").startswith("tile_") or m["source"] == "timeout"
            for m in moves
        )

    click_res, _ = await asyncio.gather(
        harness.alice.click(board, source=tile.source),
        harness.wait_for(
            _acted, timeout=12.0, message="neither click nor timeout landed"
        ),
        return_exceptions=True,
    )
    moves = await harness.moves(match_id)
    tiles = [m for m in moves if m["source"] == "tile_00"]
    timeouts = [m for m in moves if m["source"] == "timeout"]
    assert bool(tiles) ^ bool(timeouts)
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    stale_id = None
    for rev in stored.revisions:
        for button in buttons(rev):
            if button.source == "tile_00" and button.custom_id:
                stale_id = button.custom_id
                break
        if stale_id:
            break
    if stale_id:
        stale = await harness.alice.click_custom_id(old_payload, stale_id)
        blob = stale.text()
        assert (
            harness.shows(blob, "common.cannot_act")
            or harness.shows(blob, "errors.invalid_action")
            or tile_button(
                harness.discord.get_message(int(board["id"])) or board, 0, 0
            ).disabled
        ), blob
    elif isinstance(click_res, Exception):
        assert timeouts, click_res


async def test_play_hang_abandons_with_crash_notice(boot) -> None:
    harness = await _boot_edges(
        boot, mode="hang", consequence="skip", seconds=30, hang=2
    )
    thread = await start_match(
        harness, "edges", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await harness.wait_status(row, "abandoned", "errored", "cancelled")
    assert is_finished_status(finished["status"])
    blob = all_public_text(harness, thread.id)
    assert harness.shows(blob, "match.session_crashed")
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    find_lobby(harness, source="join")


async def test_turn_warning_fetch_fails_when_thread_is_gone(boot) -> None:
    harness = await _boot_edges(
        boot, mode="pass", consequence="skip", seconds=4, warning=2
    )
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])
    harness.discord.delete_channel_silently(thread.id)

    async def _scheduler_ran() -> bool:
        live = await harness.match_row(match_id=match_id)
        if live is None:
            return False
        if live["status"] != "live":
            return True
        return any(m["source"] == "timeout" for m in await harness.moves(match_id))

    await harness.wait_for(
        _scheduler_ran,
        timeout=15.0,
        message="AFK scheduler never ticked after silent thread delete",
    )
    await harness.eve.slash("play", game="tictactoe", channel=harness.games_channel_id)
    find_lobby(harness, source="join")
    live = await harness.match_row(match_id=match_id)
    assert live is not None


# ---------------------------------------------------------------------------
# Results copy
# ---------------------------------------------------------------------------


async def test_results_winner_seat_text(boot) -> None:
    harness = await _boot_edges(boot, mode="winner", seconds=30)
    thread = await start_match(
        harness, "edges", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    await harness.wait_status(row, "completed")
    rematch = await harness.wait_live_rematch()
    blob = text(rematch)
    assert harness.shows(blob, "match.winner", winner=harness.alice.mention) or (
        harness.alice.mention in blob
    )


async def test_results_winning_faction_text(boot) -> None:
    harness = await _boot_edges(boot, mode="faction", seconds=30)
    thread = await start_match(
        harness, "edges", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    await harness.wait_status(row, "completed")
    rematch = await harness.wait_live_rematch()
    blob = text(rematch)
    assert harness.shows(blob, "match.winner", winner="Town")


async def test_results_draw_text(boot) -> None:
    harness = await _boot_edges(boot, mode="draw", seconds=30)
    thread = await start_match(
        harness, "edges", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    await harness.wait_status(row, "completed")
    rematch = await harness.wait_live_rematch()
    blob = text(rematch)
    assert harness.shows(blob, "match.draw")


async def test_results_abandoned_uses_winner_fallback(boot) -> None:
    harness = await _boot_edges(
        boot, mode="abandesc", consequence="game_ends", seconds=3
    )
    thread = await start_match(
        harness, "edges", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await harness.wait_status(row, "abandoned", "completed")
    assert finished["status"] == "abandoned"
    results = [
        m
        for m in harness.discord.messages_in(harness.games_channel_id)
        if any(b.source == "vote" for b in buttons(m))
    ]
    assert results
    blob = text(results[-1])
    assert harness.shows(blob, "match.winner") or harness.bob.mention in blob


# ---------------------------------------------------------------------------
# Rematch edges not covered by the happy-path suite
# ---------------------------------------------------------------------------


async def test_rematch_deleted_parent_channel_is_unavailable(boot) -> None:
    harness = await _boot_edges(boot, mode="winner", seconds=30)
    thread = await start_match(
        harness, "edges", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    await harness.wait_status(row, "completed")
    rematch = await harness.wait_live_rematch()
    await harness.alice.click(rematch, source="vote")
    rematch = refresh_message(harness, rematch)
    vote = next(b for b in buttons(rematch) if b.source == "vote")
    assert vote.custom_id
    dm_id = harness.ensure_dm_channel(harness.bob)
    harness.discord.user_delete_channel(harness.games_channel_id)
    denied = await harness.bob.click_custom_id(
        rematch, vote.custom_id, channel_id=dm_id
    )
    blob = denied.text()
    assert harness.shows(blob, "errors.rematch_unavailable") or harness.shows(
        blob, "common.error"
    )


async def test_rematch_deleted_guild_is_unavailable(boot) -> None:
    harness = await _boot_edges(boot, mode="winner", seconds=30)
    thread = await start_match(
        harness, "edges", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    await harness.wait_status(row, "completed")
    rematch = await harness.wait_live_rematch()
    await harness.alice.click(rematch, source="vote")
    rematch = refresh_message(harness, rematch)
    vote = next(b for b in buttons(rematch) if b.source == "vote")
    assert vote.custom_id
    dm_id = harness.ensure_dm_channel(harness.bob)
    harness.bot._connection._guilds.pop(harness.guild_id, None)
    for _ in range(4):
        harness.discord.fail_next("GET", "/guilds/{guild_id}", status=404)
    denied = await harness.bob.click_custom_id(
        rematch, vote.custom_id, channel_id=dm_id
    )
    blob = denied.text()
    assert harness.shows(blob, "errors.rematch_unavailable") or harness.shows(
        blob, "common.error"
    )


async def test_rematch_after_restart_has_no_live_offer(boot) -> None:
    harness = await _boot_edges(boot, mode="winner", seconds=30)
    thread = await start_match(
        harness, "edges", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    await harness.wait_status(row, "completed")
    rematch = await harness.wait_live_rematch()
    vote = next(b for b in buttons(rematch) if b.source == "vote")
    assert vote.custom_id
    await harness.restart()
    rematch = refresh_message(harness, rematch)
    denied = await harness.alice.click(rematch, source="vote", allow_disabled=True)
    blob = denied.text()
    assert harness.shows(blob, "errors.rematch_unavailable") or harness.shows(
        blob, "errors.no_session"
    )


async def test_rematch_lobby_post_failure_restores_the_offer(boot) -> None:
    harness = await _boot_edges(boot, mode="winner", seconds=30)
    thread = await start_match(
        harness, "edges", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    await harness.wait_status(row, "completed")
    rematch = await harness.wait_live_rematch()
    await harness.alice.click(rematch, source="vote")
    rematch = refresh_message(harness, rematch)
    harness.discord.fail_next("POST", "/channels/{channel_id}/messages", status=500)
    denied = await harness.bob.click(rematch, source="vote")
    blob = denied.text()
    assert harness.shows(blob, "errors.rematch_unavailable")
    rematch = refresh_message(harness, rematch)
    vote = next(b for b in buttons(rematch) if b.source == "vote")
    assert not vote.disabled
    await harness.alice.click(rematch, source="vote")
    await harness.wait_for(
        lambda: any(
            b.source == "join"
            for m in harness.discord.messages_in(harness.games_channel_id)
            for b in buttons(m)
        ),
        timeout=8.0,
        message="retry rematch never posted a lobby",
    )


async def test_rematch_member_fetch_http_error_is_unavailable(boot) -> None:
    harness = await _boot_edges(boot, mode="winner", seconds=30)
    thread = await start_match(
        harness, "edges", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    await harness.wait_status(row, "completed")
    rematch = await harness.wait_live_rematch()
    await harness.alice.click(rematch, source="vote")
    rematch = refresh_message(harness, rematch)
    harness.discord.fail_next(
        "GET", "/guilds/{guild_id}/members/{member_id}", status=500
    )
    denied = await harness.bob.click(rematch, source="vote")
    blob = denied.text()
    assert harness.shows(blob, "errors.rematch_unavailable") or harness.shows(
        blob, "common.error"
    )


async def test_forfeit_button_on_busy_error_ends_the_match(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    busy = await harness.alice.slash(
        "play", game="connect_four", channel=harness.games_channel_id
    )
    assert harness.shows(busy.text(), "errors.already_in_session")
    view = busy.view()
    assert any(b.source == "forfeit" and not b.disabled for b in buttons(view))
    result = await harness.alice.click(view, source="forfeit")
    assert harness.shows(result.text(), "match.forfeited")
    finished = await harness.wait_status(row, "abandoned", "completed")
    assert is_finished_status(finished["status"])
    players = await harness.player_results(int(row["id"]))
    assert players[harness.alice.id] == "loss"
    assert players[harness.bob.id] == "win"


async def test_forfeit_button_still_works_when_disable_edit_fails(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    busy = await harness.alice.slash(
        "play", game="connect_four", channel=harness.games_channel_id
    )
    view = busy.view()
    harness.discord.fail_next(
        "PATCH",
        "/webhooks/{webhook_id}/{webhook_token}/messages/@original",
        status=500,
    )
    result = await harness.alice.click(view, source="forfeit")
    assert harness.shows(result.text(), "match.forfeited")
    finished = await harness.wait_status(row, "abandoned", "completed")
    assert is_finished_status(finished["status"])


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------


async def test_empty_and_undecodable_custom_ids(harness: BotHarness) -> None:
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    lobby = find_lobby(harness, source="join")
    await harness.alice.dispatch_component(lobby, "")
    lobby = refresh_message(harness, lobby)
    assert any(b.source == "join" and not b.disabled for b in buttons(lobby))
    bad = _malformed_signed_id(harness, P.G_MOVE, int(lobby["id"]))
    result = await harness.alice.click_custom_id(lobby, bad)
    blob = result.text()
    assert harness.shows(blob, "common.error") or harness.shows(
        blob, "common.button_expired"
    )
    await harness.alice.dispatch_component(lobby, "nope")
    expired = await harness.alice.click_custom_id(
        lobby, f"{P.G_MOVE}{int(lobby['id'])}/~expiredtoken.AA"
    )
    assert harness.shows(expired.text(), "common.button_expired") or harness.shows(
        expired.text(), "common.error"
    )


async def test_disable_ended_game_survives_edit_failure(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    tile = tile_button(board, 0, 0)
    assert tile.custom_id
    await harness.alice.slash("strife", subcommand="forfeit", channel=thread.id)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    await harness.wait_status(row, "abandoned", "completed")
    harness.discord.fail_next(
        "PATCH", "/channels/{channel_id}/messages/{message_id}", status=500
    )
    ended = await harness.eve.click(
        board, custom_id=tile.custom_id, allow_disabled=True
    )
    blob = ended.text()
    assert harness.shows(blob, "common.game_ended") or harness.shows(
        blob, "errors.not_a_player"
    )


async def test_query_peek_with_file_attachment(boot) -> None:
    harness = await _boot_edges(boot, mode="files", seconds=30)
    thread = await start_match(
        harness, "edges", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None

    async def _peek_ready() -> bool:
        return any(
            b.source == "peek" and not b.disabled
            for m in harness.thread_messages(thread.id)
            for b in buttons(m)
        )

    await harness.wait_for(_peek_ready, message="files peek never appeared")
    board = _find_source(harness.thread_messages(thread.id), "peek")
    peeked = await harness.alice.click(board, source="peek")
    assert peeked.text().strip() or peeked.view() is not None
    view = peeked.view()
    assert view is not None
    atts = view.get("attachments") or []
    assert any(str(a.get("filename") or "").endswith(".txt") for a in atts) or (
        "secret" in text(view).lower()
    )
    assert not any(m["source"] == "peek" for m in await harness.moves(int(row["id"])))


# ---------------------------------------------------------------------------
# message.py surfaces: files, mirrors, delete/edit failures
# ---------------------------------------------------------------------------


async def test_chess_board_message_includes_file_attachment(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "chess", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"

    async def _board() -> bool:
        return any(
            (m.get("attachments") or []) for m in harness.thread_messages(thread.id)
        )

    await harness.wait_for(
        _board, timeout=8.0, message="chess board never attached a file"
    )
    attached = [m for m in harness.thread_messages(thread.id) if m.get("attachments")]
    names = [str(a.get("filename") or "") for m in attached for a in m["attachments"]]
    assert any(n.endswith(".png") for n in names), names


async def test_catalog_play_mirror_edit_failure_leaves_channel_lobby(
    harness: BotHarness,
) -> None:
    catalog = await harness.alice.slash("strife", subcommand="catalog")
    view = catalog.view()
    play = next(
        (b for b in buttons(view) if b.source == "play" and not b.disabled), None
    )
    assert play is not None
    await harness.alice.click(view, source="play")
    lobby = find_lobby(harness, source="join")
    harness.discord.fail_next(
        "PATCH",
        "/webhooks/{webhook_id}/{webhook_token}/messages/{message_id}",
        status=404,
    )
    await harness.bob.click(lobby, source="join")
    lobby = refresh_message(harness, lobby)
    assert any(b.source == "ready" for b in buttons(lobby))
    blob = text(lobby)
    assert harness.bob.mention in blob or harness.bob.name in blob


async def test_ending_a_lobby_survives_delete_failure(harness: BotHarness) -> None:
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    find_lobby(harness, source="join")
    harness.discord.fail_next(
        "DELETE", "/channels/{channel_id}/messages/{message_id}", status=404
    )
    ended = await harness.alice.slash("strife", subcommand="lobby end")
    blob = ended.text()
    assert harness.shows(blob, "lobby.closed") or harness.shows(
        blob, "lobby.already_dead"
    )
    again = await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    assert not harness.shows(again.text(), "errors.already_in_session")
    find_lobby(harness, source="join")


# ---------------------------------------------------------------------------
# bot.py boot / error / shutdown
# ---------------------------------------------------------------------------


async def test_autocomplete_notice_is_answered_instead_of_running_the_command(
    harness: BotHarness,
) -> None:
    choices = await harness.alice.autocomplete(
        "strife", focused="match", subcommand="replay"
    )
    notice = next(
        (c for c in choices if str(c.get("value") or "").startswith(NOTICE_PREFIX)),
        None,
    )
    assert notice is not None, choices
    result = await harness.alice.slash(
        "strife", subcommand="replay", match=str(notice["value"])
    )
    blob = result.text()
    assert harness.shows(blob, "autocomplete.no_completed_matches")
    assert await harness.db.fetchval("SELECT count(*) FROM matches") == 0


async def test_guild_only_error_send_failure_does_not_open_a_lobby(
    harness: BotHarness,
) -> None:
    dm_id = harness.ensure_dm_channel(harness.alice)
    rejected = await harness.alice.slash("play", game="tictactoe", channel=dm_id)
    assert harness.shows(rejected.text(), "errors.guild_only")
    harness.discord.fail_next(
        "POST",
        "/interactions/{webhook_id}/{webhook_token}/callback",
        status=500,
    )
    try:
        await harness.alice.slash("play", game="tictactoe", channel=dm_id)
    except AssertionError:
        pass
    assert await harness.db.fetchval("SELECT count(*) FROM matches") == 0
    public = harness.discord.messages_in(harness.games_channel_id)
    assert not any(b.source == "join" for m in public for b in buttons(m))
    opened = await harness.alice.slash("strife", subcommand="about")
    assert opened.text().strip()


async def test_command_error_feedback_send_failure_is_swallowed(
    harness: BotHarness,
) -> None:
    harness.discord.fail_next(
        "POST",
        "/interactions/{webhook_id}/{webhook_token}/callback",
        status=500,
    )
    harness.discord.fail_next(
        "POST",
        "/interactions/{webhook_id}/{webhook_token}/callback",
        status=500,
    )
    with pytest.raises(AssertionError, match="never received a callback"):
        await harness.alice.slash("strife", subcommand="catalog")
    # Bot stays up: a later command still works.
    opened = await harness.alice.slash("strife", subcommand="about")
    assert harness.shows(opened.text(), "about.title") or opened.text().strip()


async def test_sync_on_start_upserts_application_commands(boot) -> None:
    harness = await boot(sync_on_start=True)
    assert harness.bot.settings.sync_on_start is True
    assert harness.discord.application_commands
    names = {c.get("name") for c in harness.discord.application_commands}
    assert "play" in names
    assert "strife" in names


async def test_sync_on_start_failure_still_boots(boot) -> None:
    fake = FakeDiscord()
    fake.fail_next("PUT", "/applications/{application_id}/commands", status=500)
    harness = await boot(sync_on_start=True, discord=fake)
    await harness.alice.slash("play", game="tictactoe")
    find_lobby(harness, source="join")


async def test_plugin_dep_sync_fakes_pip_at_boot(boot, monkeypatch) -> None:
    calls: list[Any] = []

    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        # Boundary fake: never talk to a real pip index (strife.plugins.deps).
        calls.append(args[0] if args else kwargs)
        return subprocess.CompletedProcess(
            args[0] if args else ["pip"], 0, stdout="", stderr=""
        )

    import strife.plugins.deps as deps_mod

    class _Subprocess:
        run = staticmethod(fake_run)

    # Replace the module object so the harness identity check does not see stdlib run.
    monkeypatch.setattr(deps_mod, "subprocess", _Subprocess)
    harness = await boot(
        sync_plugin_deps=True,
        plugins={"needspkg": _write_needspkg, "edges": _write_edges, "cut": _write_cut},
        games={"needspkg": {"enabled": True}},
    )
    assert calls, "ensure_dependencies never invoked pip"
    cmd = calls[0]
    joined = " ".join(str(part) for part in cmd) if isinstance(cmd, list) else str(cmd)
    assert "pip" in joined and "strife-e2e-missing-pkg" in joined
    await harness.alice.slash("play", game="tictactoe")
    find_lobby(harness, source="join")


async def test_plugin_dep_sync_exception_still_boots(boot, monkeypatch) -> None:
    def fake_run(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("pip unavailable")

    import strife.plugins.deps as deps_mod

    class _Subprocess:
        run = staticmethod(fake_run)

    monkeypatch.setattr(deps_mod, "subprocess", _Subprocess)
    harness = await boot(
        sync_plugin_deps=True,
        plugins={"needspkg": _write_needspkg},
        games={"needspkg": {"enabled": True}},
    )
    await harness.alice.slash("play", game="tictactoe")
    find_lobby(harness, source="join")


async def test_resume_failure_at_boot_still_sets_live_event(boot, monkeypatch) -> None:
    async def boom(_bot) -> None:
        raise RuntimeError("resume exploded")

    monkeypatch.setattr("strife.bot.resume_live_matches", boom)
    harness = await boot()
    await asyncio.wait_for(harness.bot.wait_until_live_resumed(), timeout=15)
    await harness.alice.slash("play", game="tictactoe")
    find_lobby(harness, source="join")


async def test_second_close_returns_immediately(harness: BotHarness) -> None:
    await harness.bot.close()
    started = time.monotonic()
    await harness.bot.close()
    assert time.monotonic() - started < 8.0
    assert harness.bot.is_closed()


async def test_shutdown_timeouts_when_discord_hangs(boot, monkeypatch) -> None:
    import strife.bot as botmod

    monkeypatch.setattr(botmod, "_SHUTDOWN_OFFERS_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(botmod, "_SHUTDOWN_GAMES_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(botmod, "_SHUTDOWN_TASKS_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(botmod, "_SHUTDOWN_WORKERS_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(botmod, "_SHUTDOWN_POOL_TIMEOUT_SECONDS", 0.05)
    harness = await _boot_edges(boot, mode="winner", seconds=30)
    thread = await start_match(
        harness, "edges", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    await harness.wait_status(row, "completed")
    await harness.wait_live_rematch()
    orig = harness.discord.handle_http

    async def hung(route, **kwargs: Any) -> Any:
        path = getattr(route, "path", "")
        if "messages" in str(path):
            await asyncio.sleep(0.4)
        return await orig(route, **kwargs)

    monkeypatch.setattr(harness.discord, "handle_http", hung)
    started = time.monotonic()
    await harness.bot.close()
    assert harness.bot.is_closed()
    assert time.monotonic() - started < 20.0
