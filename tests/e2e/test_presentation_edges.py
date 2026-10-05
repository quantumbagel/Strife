"""E2E edges for replay, profile, presentation compile, commands, and match lookup.

Corrupt / diverging / cloned match rows are written through Postgres on purpose:
the product rebuilds replays from stored moves, and these tests are about that
rebuild (timeout, divergence, empty frames, cache eviction) plus what Discord
users see afterward.
"""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from typing import Any

import pytest

from strife.replay import service as replay_service
from strife.routing import prefixes as P
from tests.harness.bot import BotHarness
from tests.harness.driver import (
    click_tile,
    open_settings,
    open_settings_tab,
    start_match,
)
from tests.harness.render import (
    buttons,
    find_board,
    find_message,
    refresh_message,
    selects,
    text,
    walk_components,
)
from tests.harness.users import FakeUser

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

_WIN_MOVES = ((0, 0), (1, 0), (1, 1), (2, 0), (2, 2))
_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"

_PASS_TOML = """\
key = "passgame"
version = "1.0.0"
platform_version = "3.0.0"
dependencies = []
"""

_PASS_INIT = "from .game import PassGame\nGAME = PassGame\n"

_PASS_GAME = r"""
import asyncio
from strife.engine import (
    GameContext,
    GameOutcome,
    Move,
    MoveParam,
    ParamType,
    PlayerCount,
    PlayerOrder,
    Result,
    SlashMove,
    TurnBasedGame,
    game_metadata_from,
)
from strife.presentation.components import (
    ActionRow,
    Button,
    ButtonStyle,
    LayoutView,
    Select,
    TextDisplay,
    TextSize,
)
from strife.presentation.game_ui import action_status, add_controls, game_container


@game_metadata_from(
    key="passgame",
    name="Pass Game",
    summary="One pass ends the match.",
    description="Coverage probe for replay frames, empty selects, and slash faults.",
    player_count=PlayerCount(minimum=2, maximum=3),
    player_order=PlayerOrder.CREATOR_FIRST,
    slash_moves=(
        SlashMove(
            name="pass",
            description="Pass and win",
            params=(
                MoveParam(
                    name="note",
                    type=ParamType.STRING,
                    description="Ignored",
                    required=False,
                ),
            ),
        ),
        SlashMove(name="boom", description="Illegal live source"),
    ),
)
class PassGame(TurnBasedGame):
    def __init__(self, players, settings, rng):
        super().__init__(players, settings, rng)
        self.current = 0

    def apply_move(self, move: Move) -> None:
        if move.source == "boom":
            raise RuntimeError("stored move cannot be applied")
        if move.source == "pass":
            self.current = 1 - self.current

    def replay_label(self) -> str | None:
        return "Opening"

    def render(self, ctx: GameContext, *, lead=None, prefix_emoji=None) -> LayoutView:
        view = LayoutView()
        view.children.append(
            TextDisplay(markdown_content="Pass header", size_style=TextSize.HEADER)
        )
        container = game_container(
            ctx,
            lead=lead or action_status(ctx, self.players[self.current]),
            prefix_emoji=prefix_emoji,
        )
        row = ActionRow()
        row.add_button(Button(source="pass", label="Pass", style=ButtonStyle.PRIMARY))
        add_controls(container, ctx, row)
        empty = ActionRow()
        empty.add_select(Select(source="noop", choices=[], query=True))
        container.add_action_row(empty)
        view.add_container(container)
        extra = ActionRow()
        extra.add_button(
            Button(source="info", label="Info", query=True, style=ButtonStyle.SECONDARY)
        )
        view.add_action_row(extra)
        return view

    async def play(self, ctx: GameContext) -> GameOutcome:
        await self.take_turn(ctx, {"pass"})
        move = await self.take_turn(ctx, {"pass"})
        winner = move.actor_seat if move.actor_seat is not None else 0
        return GameOutcome(
            results={
                p.seat: (Result.WIN if p.seat == winner else Result.LOSS)
                for p in self.players
            },
            summary={"winner": winner},
            description=f"{self.players[winner].mention} won",
            player_descriptions={
                p.seat: ("Won" if p.seat == winner else "Lost") for p in self.players
            },
        )
"""

_BLANK_TOML = """\
key = "blankgame"
version = "1.0.0"
platform_version = "3.0.0"
dependencies = []
"""

_BLANK_INIT = "from .game import BlankGame\nGAME = BlankGame\n"

_BLANK_GAME = r"""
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
from strife.presentation.components import LayoutView
from strife.presentation.game_ui import game_container


@game_metadata_from(
    key="blankgame",
    name="Blank Game",
    summary="Finishes without posting a board.",
    description="Replay rebuild produces no frames.",
    player_count=PlayerCount(fixed=2),
    player_order=PlayerOrder.CREATOR_FIRST,
)
class BlankGame(TurnBasedGame):
    def apply_move(self, move: Move) -> None:
        return

    def render(self, ctx: GameContext, *, lead=None, prefix_emoji=None) -> LayoutView:
        view = LayoutView()
        view.add_container(game_container(ctx, lead=lead, prefix_emoji=prefix_emoji))
        return view

    def render_replay(self, ctx: GameContext, live_view: LayoutView | None):
        return None

    async def final_view(self, ctx: GameContext, outcome) -> LayoutView | None:
        return None

    async def play(self, ctx: GameContext) -> GameOutcome:
        return GameOutcome(
            results={0: Result.WIN, 1: Result.LOSS},
            summary={"winner": 0},
            description="instant",
            player_descriptions={0: "Won", 1: "Lost"},
        )
"""

_OVER_TOML = """\
key = "oversize"
version = "1.0.0"
platform_version = "3.0.0"
dependencies = []
"""

_OVER_INIT = "from .game import Oversize\nGAME = Oversize\n"

_OVER_GAME = r"""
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
from strife.presentation.components import (
    ActionRow,
    Button,
    ButtonStyle,
    Container,
    LayoutView,
    TextDisplay,
)
from strife.presentation.game_ui import add_controls, game_container


@game_metadata_from(
    key="oversize",
    name="Oversize",
    summary="Live view exceeds Discord component limits.",
    description="Forty-plus text blocks so compile raises LayoutError.",
    player_count=PlayerCount(fixed=2),
    player_order=PlayerOrder.CREATOR_FIRST,
)
class Oversize(TurnBasedGame):
    def __init__(self, players, settings, rng):
        super().__init__(players, settings, rng)
        self.current = 0

    def apply_move(self, move: Move) -> None:
        return

    def render(self, ctx: GameContext, *, lead=None, prefix_emoji=None) -> LayoutView:
        view = LayoutView()
        container = game_container(ctx, lead=lead, prefix_emoji=prefix_emoji)
        for i in range(40):
            container.add_text(TextDisplay(markdown_content=f"block {i}"))
        row = ActionRow()
        row.add_button(Button(source="pass", label="Pass", style=ButtonStyle.PRIMARY))
        add_controls(container, ctx, row)
        view.add_container(container)
        return view

    async def play(self, ctx: GameContext) -> GameOutcome:
        await self.take_turn(ctx, {"pass"})
        return GameOutcome(
            results={0: Result.WIN, 1: Result.LOSS},
            summary={"winner": 0},
            description="done",
            player_descriptions={0: "Won", 1: "Lost"},
        )
"""

_BIG_TOML = """\
key = "bigreplay"
version = "1.0.0"
platform_version = "3.0.0"
dependencies = []
"""

_BIG_INIT = "from .game import BigReplay\nGAME = BigReplay\n"

_BIG_GAME = r"""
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
from strife.presentation.components import (
    ActionRow,
    Button,
    ButtonStyle,
    LayoutView,
    TextDisplay,
)
from strife.presentation.game_ui import action_status, add_controls, game_container


@game_metadata_from(
    key="bigreplay",
    name="Big Replay",
    summary="Live view is small; replay view exceeds Discord limits.",
    description="render_replay emits too many components.",
    player_count=PlayerCount(fixed=2),
    player_order=PlayerOrder.CREATOR_FIRST,
)
class BigReplay(TurnBasedGame):
    def __init__(self, players, settings, rng):
        super().__init__(players, settings, rng)
        self.current = 0

    def apply_move(self, move: Move) -> None:
        if move.source == "pass":
            self.current = 1 - self.current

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

    def render_replay(self, ctx: GameContext, live_view: LayoutView | None) -> LayoutView:
        view = LayoutView()
        container = game_container(ctx, lead="replay")
        for i in range(40):
            container.add_text(TextDisplay(markdown_content=f"replay-block {i}"))
        view.add_container(container)
        return view

    async def play(self, ctx: GameContext) -> GameOutcome:
        await self.take_turn(ctx, {"pass"})
        return GameOutcome(
            results={0: Result.WIN, 1: Result.LOSS},
            summary={"winner": 0},
            description="done",
            player_descriptions={0: "Won", 1: "Lost"},
        )
"""

_SLOW_TOML = """\
key = "slowreplay"
version = "1.0.0"
platform_version = "3.0.0"
dependencies = []
"""

_SLOW_INIT = "from .game import SlowReplay\nGAME = SlowReplay\n"

_SLOW_GAME = r"""
import asyncio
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
    key="slowreplay",
    name="Slow Replay",
    summary="Replay rebuild sleeps past the reconstruct timeout.",
    description="Live play is instant; replay hangs.",
    player_count=PlayerCount(fixed=2),
    player_order=PlayerOrder.CREATOR_FIRST,
)
class SlowReplay(TurnBasedGame):
    def __init__(self, players, settings, rng):
        super().__init__(players, settings, rng)
        self.current = 0

    def apply_move(self, move: Move) -> None:
        return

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
        if ctx.is_replay:
            await asyncio.sleep(2)
        await self.take_turn(ctx, {"pass"})
        return GameOutcome(
            results={0: Result.WIN, 1: Result.LOSS},
            summary={"winner": 0},
            description="done",
            player_descriptions={0: "Won", 1: "Lost"},
        )
"""


def _write_plugin(dest: Path, *, toml: str, init: str, game: str) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "plugin.toml").write_text(toml, encoding="utf-8")
    (dest / "__init__.py").write_text(init, encoding="utf-8")
    (dest / "game.py").write_text(game, encoding="utf-8")


def _write_passgame(dest: Path) -> None:
    _write_plugin(dest, toml=_PASS_TOML, init=_PASS_INIT, game=_PASS_GAME)


def _write_blankgame(dest: Path) -> None:
    _write_plugin(dest, toml=_BLANK_TOML, init=_BLANK_INIT, game=_BLANK_GAME)


def _write_oversize(dest: Path) -> None:
    _write_plugin(dest, toml=_OVER_TOML, init=_OVER_INIT, game=_OVER_GAME)


def _write_bigreplay(dest: Path) -> None:
    _write_plugin(dest, toml=_BIG_TOML, init=_BIG_INIT, game=_BIG_GAME)


def _write_slowreplay(dest: Path) -> None:
    _write_plugin(dest, toml=_SLOW_TOML, init=_SLOW_INIT, game=_SLOW_GAME)


def _plugin_games(*keys: str) -> dict[str, dict]:
    return {key: {"enabled": True} for key in keys}


def _nth_code(index: int) -> str:
    n = index
    chars: list[str] = []
    for _ in range(6):
        chars.append(_ALPHABET[n % 32])
        n //= 32
    return "".join(reversed(chars))


def _modal_fields(modal: dict, value: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for item in walk_components(modal.get("components") or []):
        if int(item.get("type") or 0) == 4 and item.get("custom_id"):
            fields[str(item["custom_id"])] = value
    if not fields:
        raise AssertionError(f"modal has no text inputs: {modal}")
    return fields


def _button(message: dict, *, source: str):
    for button in buttons(message):
        if button.source == source:
            return button
    raise AssertionError(
        f"no button source={source!r} "
        f"available={[(b.source, b.label) for b in buttons(message)]}"
    )


def _leave_guild(harness: BotHarness, user_id: int) -> None:
    """Gateway GUILD_MEMBER_REMOVE plus store cleanup (local helper)."""
    fake = harness.discord
    gid = harness.guild_id
    user = fake.users[user_id]
    fake.members.pop((gid, user_id), None)
    guild = fake.guilds[gid]
    if user_id in guild.member_ids:
        guild.member_ids.remove(user_id)
    if fake.bot is not None:
        fake.bot._connection.parse_guild_member_remove(
            {"guild_id": str(gid), "user": user.payload()}
        )


def _assert_shows(harness: BotHarness, blob: str, key: str, **fmt: object) -> None:
    assert harness.shows(blob, key, **fmt), f"missing {key!r} in:\n{blob}"


async def _play_ttt(harness: BotHarness) -> Any:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    actors = (harness.alice, harness.bob)
    for i, (col, row) in enumerate(_WIN_MOVES):
        board = await click_tile(actors[i % 2], board, col, row)
    await harness.wait_for(
        lambda: (
            "won" in text(harness.discord.get_message(int(board["id"])) or {}).lower()
        ),
        message="tictactoe never showed a winner",
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "completed"
    return row


async def _finish_pass(
    harness: BotHarness,
    *,
    game: str = "passgame",
    joiners: list[FakeUser] | None = None,
) -> Any:
    seated = joiners if joiners is not None else [harness.bob]
    thread = await start_match(harness, game, creator=harness.alice, joiners=seated)
    await harness.wait_for(
        lambda: any(
            b.source == "pass"
            for m in harness.thread_messages(thread.id)
            for b in buttons(m)
        ),
        message=f"{game} Pass never appeared",
    )
    board = find_message(harness.thread_messages(thread.id), source="pass")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    seats = await harness.player_seats(row["id"])
    by_seat = {seat: user_id for user_id, seat in seats.items()}
    actors = {
        harness.alice.id: harness.alice,
        harness.bob.id: harness.bob,
        harness.carol.id: harness.carol,
        harness.dave.id: harness.dave,
        harness.eve.id: harness.eve,
    }
    for _ in range(4):
        live = await harness.match_row(thread_id=thread.id)
        if live is not None and live["status"] != "live":
            break
        n_pass = sum(
            1 for m in await harness.moves(live["id"]) if m["source"] == "pass"
        )
        actor = actors[by_seat[n_pass % 2]]
        board = find_message(harness.thread_messages(thread.id), source="pass")
        await actor.click(board, source="pass")

    async def _done() -> bool:
        live = await harness.match_row(thread_id=thread.id)
        return live is not None and live["status"] != "live"

    await harness.wait_for(_done, message=f"{game} never finished after pass")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    return row


async def _clone_match(harness: BotHarness, src_id: int, code: str) -> int:
    new_id = await harness.db.fetchval(
        """
        INSERT INTO matches (
            code, game_key, guild_id, thread_id, seed, settings, status, outcome,
            total_turns, created_at, started_at, ended_at, log_format, game_version,
            game_build, board_message_id, header_message_id, lobby_channel_id,
            lobby_message_id, turn_timeout_seconds, turn_timeout_max_strikes,
            turn_timeout_consequence, lobby_private, lobby_creator_id
        )
        SELECT $2, game_key, guild_id, NULL, seed, settings, status, outcome,
            total_turns, created_at, started_at, ended_at, log_format, game_version,
            game_build, NULL, NULL, lobby_channel_id, NULL, turn_timeout_seconds,
            turn_timeout_max_strikes, turn_timeout_consequence, lobby_private,
            lobby_creator_id
        FROM matches WHERE id = $1
        RETURNING id
        """,
        src_id,
        code,
    )
    assert new_id is not None
    await harness.db.execute(
        """
        INSERT INTO match_players (
            match_id, seat_index, user_id, is_bot, bot_difficulty,
            display_name, role_key, result
        )
        SELECT $2, seat_index, user_id, is_bot, bot_difficulty,
            display_name, role_key, result
        FROM match_players WHERE match_id = $1
        """,
        src_id,
        new_id,
    )
    await harness.db.execute(
        """
        INSERT INTO moves (
            match_id, turn_index, actor_seat, source, arguments, kind, created_at
        )
        SELECT $2, turn_index, actor_seat, source, arguments, kind, created_at
        FROM moves WHERE match_id = $1
        """,
        src_id,
        new_id,
    )
    return int(new_id)


async def _open_replay(user: FakeUser, code: str, *, channel: int | None = None):
    return await user.slash(
        "strife",
        subcommand="replay",
        match=code,
        channel=channel or user.harness.games_channel_id,
    )


async def test_replay_corrupt_diverge_eviction_and_stale_nav(boot, monkeypatch) -> None:
    # Product caps are 64 entries / 4000 frames; shrink so eviction is observable
    # without 64 sequential rebuilds (same _remember loop).
    monkeypatch.setattr(replay_service, "_CACHE_MAX_ENTRIES", 8)
    monkeypatch.setattr(replay_service, "_CACHE_MAX_FRAMES", 8)
    harness = await boot()
    finished = await _play_ttt(harness)
    src_id = int(finished["id"])
    orig_code = str(finished["code"])

    diverge_code = _nth_code(1)
    if diverge_code == orig_code:
        diverge_code = _nth_code(2)
    diverge_id = await _clone_match(harness, src_id, diverge_code)
    await harness.db.execute(
        """
        INSERT INTO moves (match_id, turn_index, actor_seat, source, arguments, kind)
        SELECT $1, COALESCE(MAX(turn_index), -1) + 1, 0, 'tile_00', '{}'::jsonb, 'game'
        FROM moves WHERE match_id = $1
        """,
        diverge_id,
    )
    diverged = await _open_replay(harness.alice, diverge_code)
    _assert_shows(harness, diverged.text(), "common.replay_load_failed")

    boom_code = _nth_code(3)
    boom_id = await _clone_match(harness, src_id, boom_code)
    await harness.db.execute(
        """
        UPDATE moves SET source = 'not_a_tile'
        WHERE match_id = $1 AND kind = 'game'
        """,
        boom_id,
    )
    boom = await _open_replay(harness.alice, boom_code)
    _assert_shows(harness, boom.text(), "common.replay_load_failed")

    opened = await _open_replay(harness.alice, orig_code)
    view = opened.view()
    assert orig_code in text(view)
    assert any(b.source == "next" and not b.disabled for b in buttons(view))

    clones: list[str] = []
    n_extra = 3
    i = 100
    used = {orig_code, diverge_code, boom_code}
    while len(clones) < n_extra:
        code = _nth_code(i)
        i += 1
        if code in used:
            continue
        used.add(code)
        await _clone_match(harness, src_id, code)
        clones.append(code)
        cloned = await _open_replay(harness.alice, code)
        assert code in cloned.text()

    await harness.db.execute(
        "UPDATE moves SET source = 'tile_99' WHERE match_id = $1 AND kind = 'game'",
        src_id,
    )
    evicted = await _open_replay(harness.alice, orig_code)
    _assert_shows(harness, evicted.text(), "common.replay_load_failed")

    clean_code = clones[-1]
    live_view = (await _open_replay(harness.alice, clean_code)).view()
    await harness.alice.click(live_view, source="last")
    live_view = refresh_message(harness, live_view)
    assert not _button(live_view, source="prev").disabled
    match_id = int(
        await harness.db.fetchval("SELECT id FROM matches WHERE code = $1", clean_code)
    )
    await harness.db.execute(
        "UPDATE matches SET log_format = 0 WHERE id = $1", match_id
    )
    await harness.restart()
    stale = await harness.alice.click(
        refresh_message(harness, live_view), source="prev"
    )
    _assert_shows(harness, stale.text(), "common.replay_old_format")

    still = refresh_message(harness, live_view)
    await harness.db.execute("DELETE FROM matches WHERE id = $1", match_id)
    missing = await harness.alice.click(still, source="prev")
    _assert_shows(harness, missing.text(), "common.match_not_found")

    old_code = _nth_code(4)
    if old_code in used:
        old_code = _nth_code(5)
    old_id = await _clone_match(harness, src_id, old_code)
    await harness.db.execute("UPDATE matches SET log_format = 0 WHERE id = $1", old_id)
    ancient = await _open_replay(harness.alice, old_code)
    _assert_shows(harness, ancient.text(), "common.replay_old_format")


async def test_replay_outcome_variants_three_players_and_duration(
    boot,
) -> None:
    harness = await boot(
        plugins={"passgame": _write_passgame},
        games=_plugin_games("passgame"),
    )
    two = await _finish_pass(harness)
    three = await _finish_pass(harness, joiners=[harness.bob, harness.carol])
    src = int(two["id"])

    faction_code = _nth_code(500)
    faction_id = await _clone_match(harness, src, faction_code)
    await harness.db.execute(
        "UPDATE matches SET outcome = $2::jsonb WHERE id = $1",
        faction_id,
        {"summary": {"winning_faction": "town"}},
    )
    faction = await _open_replay(harness.alice, faction_code)
    blob = text(faction.view())
    _assert_shows(harness, blob, "match.winner", winner="town")
    assert faction_code in blob

    seat_code = _nth_code(501)
    seat_id = await _clone_match(harness, src, seat_code)
    await harness.db.execute(
        "UPDATE matches SET outcome = $2::jsonb WHERE id = $1",
        seat_id,
        {"summary": {"winner": 99}},
    )
    seat = await _open_replay(harness.alice, seat_code)
    _assert_shows(harness, text(seat.view()), "match.winner", winner="Seat 99")

    draw_code = _nth_code(502)
    draw_id = await _clone_match(harness, src, draw_code)
    await harness.db.execute(
        "UPDATE matches SET outcome = $2::jsonb, status = 'completed' WHERE id = $1",
        draw_id,
        {"summary": {}},
    )
    draw = await _open_replay(harness.alice, draw_code)
    _assert_shows(harness, text(draw.view()), "match.draw")

    ab_code = _nth_code(503)
    ab_id = await _clone_match(harness, src, ab_code)
    await harness.db.execute(
        """
        UPDATE matches
        SET outcome = $2::jsonb, status = 'abandoned', started_at = NULL, ended_at = NULL
        WHERE id = $1
        """,
        ab_id,
        {"summary": {}},
    )
    abandoned = await _open_replay(harness.alice, ab_code)
    abandoned_blob = text(abandoned.view())
    _assert_shows(harness, abandoned_blob, "replay.abandoned")
    assert harness.alice.mention in abandoned_blob
    assert harness.carol.mention not in abandoned_blob

    trio = await _open_replay(harness.alice, three["code"])
    trio_blob = text(trio.view())
    assert harness.alice.mention in trio_blob
    assert harness.bob.mention in trio_blob
    assert harness.carol.mention in trio_blob
    assert (
        f"{harness.alice.mention}, {harness.bob.mention}, {harness.carol.mention}"
        in trio_blob
    )

    opened = (await _open_replay(harness.alice, three["code"])).view()
    assert _button(opened, source="first").disabled
    await harness.alice.click(opened, source="next")
    jumped = refresh_message(harness, opened)
    jumped_blob = text(jumped)
    _assert_shows(harness, jumped_blob, "replay.action_label_detail")
    jump = await harness.alice.click(jumped, source="jump")
    assert jump.modal
    await harness.alice.submit_modal(jump, **_modal_fields(jump.modal, "1"))
    after_jump = refresh_message(harness, jumped)
    assert three["code"] in text(after_jump)


async def test_replay_bot_takeover_and_timeout_removal_notices(boot) -> None:
    harness = await boot(
        defaults={
            "turn_timeout_seconds": 1,
            "turn_warning_seconds": 1,
            "turn_timeout_consequence": "strike",
            "turn_timeout_max_strikes": 1,
        },
        games={
            "tictactoe": {
                "turn_timeout_seconds": 1,
                "turn_timeout_max_strikes": 1,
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

    async def _taken() -> bool:
        return any(
            m["source"] == "bot_takeover" for m in await harness.moves(row["id"])
        )

    await harness.wait_for(_taken, timeout=15.0, message="bot takeover never logged")

    async def _done() -> bool:
        live = await harness.match_row(match_id=row["id"])
        return live is not None and live["status"] != "live"

    await harness.wait_for(
        _done, timeout=20.0, message="match never ended after takeover"
    )
    finished = await harness.match_row(match_id=row["id"])
    assert finished is not None
    sources = [m["source"] for m in await harness.moves(row["id"])]
    assert "bot_takeover" in sources
    replay = await _open_replay(harness.alice, finished["code"])
    view = replay.view()
    blob = text(view)
    while not _button(view, source="next").disabled:
        await harness.alice.click(view, source="next")
        view = refresh_message(harness, view)
        blob = f"{blob}\n{text(view)}"
    assert finished["code"] in blob
    _assert_shows(harness, blob, "replay.notice_bot_takeover")

    removal_code = _nth_code(530)
    removal_id = await _clone_match(harness, int(finished["id"]), removal_code)
    first = await harness.db.fetchval(
        """
        SELECT MIN(turn_index) FROM moves
        WHERE match_id = $1 AND kind = 'game'
        """,
        removal_id,
    )
    assert first is not None
    await harness.db.execute(
        """
        UPDATE moves SET turn_index = turn_index + 1000
        WHERE match_id = $1 AND turn_index > $2
        """,
        removal_id,
        first,
    )
    await harness.db.execute(
        """
        UPDATE moves SET turn_index = turn_index - 999
        WHERE match_id = $1 AND turn_index >= 1000
        """,
        removal_id,
    )
    await harness.db.execute(
        """
        INSERT INTO moves (match_id, turn_index, actor_seat, source, arguments, kind)
        VALUES ($1, $2, 0, 'forfeit', $3::jsonb, 'system')
        """,
        removal_id,
        int(first) + 1,
        {"reason": "forfeit", "removed": True},
    )
    freplay = await _open_replay(harness.alice, removal_code)
    fview = freplay.view()
    fblob = text(fview)
    while not _button(fview, source="next").disabled:
        await harness.alice.click(fview, source="next")
        fview = refresh_message(harness, fview)
        fblob = f"{fblob}\n{text(fview)}"
    _assert_shows(harness, fblob, "replay.notice_removal")


async def test_replay_of_match_with_no_frames_is_unavailable(boot) -> None:
    harness = await boot(
        plugins={"blankgame": _write_blankgame}, games=_plugin_games("blankgame")
    )
    blank_thread = await start_match(
        harness, "blankgame", creator=harness.alice, joiners=[harness.bob]
    )

    async def _blank_done() -> bool:
        live = await harness.match_row(thread_id=blank_thread.id)
        return live is not None and live["status"] != "live"

    await harness.wait_for(_blank_done, message="blankgame never finished")
    blank = await harness.match_row(thread_id=blank_thread.id)
    assert blank is not None
    empty = await _open_replay(harness.alice, blank["code"])
    _assert_shows(harness, empty.text(), "common.replay_unavailable")
    catalog = await harness.alice.slash("strife", subcommand="catalog")
    empty_nav = harness.signed_custom_id(
        P.R_NAV,
        int(blank["id"]),
        "next",
        {"owner": harness.alice.id, "frame": 1},
    )
    empty_frame = await harness.alice.click_custom_id(catalog.view(), empty_nav)
    _assert_shows(harness, empty_frame.text(), "common.replay_unavailable")


async def test_oversize_live_layout_crashes_and_abandons_the_match(boot) -> None:
    harness = await boot(
        plugins={"oversize": _write_oversize}, games=_plugin_games("oversize")
    )
    over_thread = await start_match(
        harness, "oversize", creator=harness.alice, joiners=[harness.bob]
    )
    over = await harness.wait_status(
        await harness.match_row(thread_id=over_thread.id), "abandoned"
    )
    assert over["status"] == "abandoned"
    crash_blob = "\n".join(text(m) for m in harness.thread_messages(over_thread.id))
    _assert_shows(harness, crash_blob, "match.session_crashed")


@pytest.mark.xfail(
    strict=True,
    reason="ReplayService.open compiles the first frame outside its try, so a "
    "LayoutError reaches the generic handler (common.error)",
)
async def test_oversize_replay_frame_reports_load_failed(boot) -> None:
    harness = await boot(
        plugins={"bigreplay": _write_bigreplay}, games=_plugin_games("bigreplay")
    )
    big = await _finish_pass(harness, game="bigreplay")
    huge = await _open_replay(harness.alice, big["code"])
    _assert_shows(harness, huge.text(), "common.replay_load_failed")


async def test_slow_replay_rebuild_times_out(boot, monkeypatch) -> None:
    # Product rebuild budget is 15s; FakeUser slash wait is 8s. Shrink so a
    # hanging replay play() is still a real timeout, just fast enough to observe.
    monkeypatch.setattr(replay_service, "_REBUILD_TIMEOUT", 0.4)
    harness = await boot(
        plugins={"slowreplay": _write_slowreplay}, games=_plugin_games("slowreplay")
    )
    slow = await _finish_pass(harness, game="slowreplay")
    timed = await _open_replay(harness.alice, slow["code"])
    _assert_shows(harness, timed.text(), "common.replay_load_failed")


async def test_replay_disables_noop_select_and_serves_concurrent_opens(boot) -> None:
    harness = await boot(
        plugins={"passgame": _write_passgame}, games=_plugin_games("passgame")
    )
    passed = await _finish_pass(harness)
    replay = await _open_replay(harness.alice, passed["code"])
    view = replay.view()
    assert passed["code"] in text(view)
    noop = next(s for s in selects(view) if s.source == "noop")
    assert noop.disabled
    both = await asyncio.gather(
        _open_replay(harness.alice, passed["code"]),
        _open_replay(harness.bob, passed["code"]),
    )
    assert passed["code"] in both[0].text()
    assert passed["code"] in both[1].text()


async def test_game_slash_command_refusals_and_followup_fault(boot) -> None:
    harness = await boot(
        plugins={"passgame": _write_passgame}, games=_plugin_games("passgame")
    )
    live_thread = await start_match(
        harness, "passgame", creator=harness.alice, joiners=[harness.bob]
    )
    await harness.wait_for(
        lambda: any(
            b.source == "pass"
            for m in harness.thread_messages(live_thread.id)
            for b in buttons(m)
        ),
        message="live passgame Pass never appeared",
    )
    cannot = await harness.bob.slash(
        "passgame", subcommand="pass", channel=live_thread.id
    )
    _assert_shows(harness, cannot.text(), "common.cannot_act")
    illegal = await harness.alice.slash(
        "passgame", subcommand="boom", channel=live_thread.id
    )
    _assert_shows(harness, illegal.text(), "errors.invalid_action")
    outsider = await harness.carol.slash(
        "passgame", subcommand="pass", channel=live_thread.id
    )
    _assert_shows(harness, outsider.text(), "errors.not_a_player")
    wrong = await harness.alice.slash(
        "chess", subcommand="move", move="e4", channel=live_thread.id
    )
    _assert_shows(harness, wrong.text(), "errors.wrong_game_command")
    harness.discord.fail_next(
        "POST", "/webhooks/{webhook_id}/{webhook_token}", status=500
    )
    faulted = await harness.alice.slash(
        "passgame", subcommand="pass", note="ok", channel=live_thread.id
    )
    _assert_shows(harness, faulted.text(), "common.error")


async def test_uninstalled_game_profile_replay_and_fetch_user(boot) -> None:
    harness = await boot(
        plugins={"passgame": _write_passgame},
        games=_plugin_games("passgame"),
    )
    row = await _finish_pass(harness)
    await harness.db.execute(
        """
        UPDATE matches
        SET started_at = NULL, ended_at = NULL, total_turns = 12
        WHERE id = $1
        """,
        row["id"],
    )
    await harness.db.execute(
        "UPDATE match_players SET result = 'stalemate' WHERE match_id = $1",
        row["id"],
    )
    await harness.db.execute(
        "UPDATE matches SET outcome = $2::jsonb WHERE id = $1",
        row["id"],
        {"summary": {}, "player_descriptions": {}},
    )
    await harness.db.execute(
        "UPDATE match_players SET role_key = 'town' WHERE match_id = $1",
        row["id"],
    )
    abandoned_code = _nth_code(520)
    abandoned_id = await _clone_match(harness, int(row["id"]), abandoned_code)
    await harness.db.execute(
        """
        UPDATE matches
        SET status = 'abandoned', started_at = NULL, ended_at = NULL, total_turns = 0
        WHERE id = $1
        """,
        abandoned_id,
    )
    await harness.db.execute(
        "UPDATE match_players SET result = 'win' WHERE match_id = $1",
        abandoned_id,
    )

    async def _drop_plugin(database_url, config_dir, plugins_dir) -> None:
        dest = Path(plugins_dir) / "passgame"
        if dest.exists():
            shutil.rmtree(dest)

    await harness.restart(before_boot=_drop_plugin)

    missing_game = await _open_replay(harness.alice, row["code"])
    _assert_shows(harness, missing_game.text(), "common.replay_load_failed")

    profile = await harness.alice.slash("strife", subcommand="profile")
    blob = text(profile.view())
    assert row["code"] in blob
    select_blob = " ".join(
        f"{lab} {val}" for sel in selects(profile.view()) for lab, val in sel.options
    )
    assert "passgame" in f"{blob}\n{select_blob}".lower()
    total_turns = await harness.db.fetchval(
        "SELECT total_turns FROM matches WHERE id = $1", row["id"]
    )
    assert total_turns == 12
    assert f"{total_turns} actions" in blob
    stalemate = await harness.db.fetchval(
        "SELECT result FROM match_players WHERE match_id = $1 AND user_id = $2",
        row["id"],
        harness.alice.id,
    )
    assert stalemate == "stalemate"
    assert stalemate.capitalize() in blob
    role_key = await harness.db.fetchval(
        "SELECT role_key FROM match_players WHERE match_id = $1 AND user_id = $2",
        row["id"],
        harness.alice.id,
    )
    assert role_key == "town"
    assert f"({role_key.title()})" in blob
    assert abandoned_code in blob
    assert harness.shows(
        blob, "profile.result_forfeit", result=harness.t("profile.result_win")
    )

    unknown = await harness.alice.slash("strife", subcommand="profile", game="passgame")
    _assert_shows(harness, unknown.text(), "errors.unknown_game")

    choices = await harness.alice.autocomplete(
        "strife", focused="match", subcommand="replay", match=""
    )
    again = await harness.alice.autocomplete(
        "strife", focused="match", subcommand="replay", match=""
    )
    assert [c.get("value") for c in again] == [c.get("value") for c in choices]
    labels = " ".join(str(c.get("name") or "") for c in choices)
    assert row["code"] in labels or row["code"] in {
        str(c.get("value") or "") for c in choices
    }
    assert f"{total_turns} actions" in labels or "passgame" in labels.lower()

    shown = profile.view()
    ghost_id = harness.discord.ids.next()
    harness.discord.add_user(ghost_id, "ghost")
    cid = harness.signed_custom_id(
        P.PROF_NAV,
        harness.alice.id,
        "next",
        {"game": None, "page": 0, "user": ghost_id},
    )
    fetched = await harness.alice.click_custom_id(shown, cid)
    fetched_blob = fetched.text()
    assert "ghost" in fetched_blob.lower()
    _assert_shows(harness, fetched_blob, "profile.no_matches")

    jump_id = harness.signed_custom_id(
        P.PROF_NAV,
        harness.alice.id,
        "jump",
        {"game": None, "jump": True, "pages": 1, "page": 0, "user": ghost_id},
    )
    jump = await harness.alice.click_custom_id(shown, jump_id)
    assert jump.modal
    await harness.alice.submit_modal(jump, **_modal_fields(jump.modal, "1"))
    after = refresh_message(harness, shown)
    after_blob = text(after)
    assert "ghost" in after_blob.lower()
    _assert_shows(harness, after_blob, "profile.no_matches")

    other = await harness.add_guild("Elsewhere", users=[harness.alice])
    away = await harness.alice.slash(
        "strife",
        subcommand="replay",
        match=row["code"],
        channel=other.games_channel_id,
    )
    _assert_shows(harness, away.text(), "common.match_not_found")

    catalog = await harness.alice.slash(
        "strife", subcommand="catalog", channel=other.games_channel_id
    )
    nav = harness.signed_custom_id(
        P.R_NAV,
        int(row["id"]),
        "next",
        {"owner": harness.alice.id, "frame": 1},
    )
    scoped = await harness.alice.click_custom_id(catalog.view(), nav)
    _assert_shows(harness, scoped.text(), "common.match_not_found")


async def test_live_replay_include_live_and_profile_pagination_end(
    harness: BotHarness,
) -> None:
    live_thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    live = await harness.match_row(thread_id=live_thread.id)
    assert live is not None
    still = await _open_replay(harness.alice, live["code"])
    _assert_shows(harness, still.text(), "common.replay_still_live")

    by_hash = await _open_replay(harness.alice, f"#{live['code'].lower()}")
    _assert_shows(harness, by_hash.text(), "common.replay_still_live")

    await harness.alice.slash("strife", subcommand="forfeit", channel=live_thread.id)

    async def _live_done() -> bool:
        current = await harness.match_row(match_id=live["id"])
        return current is not None and current["status"] != "live"

    await harness.wait_for(_live_done, message="live tictactoe never forfeited")

    finished = await _play_ttt(harness)
    rematch = None
    for message in reversed(harness.discord.messages_in(harness.games_channel_id)):
        if any(b.source == "open" for b in buttons(message)):
            rematch = message
            break
    assert rematch is not None
    by_id = await harness.alice.click(rematch, source="open")
    assert finished["code"] in text(by_id.view())

    extras = []
    used = {str(finished["code"]), str(live["code"])}
    i = 600
    while len(extras) < 7:
        code = _nth_code(i)
        i += 1
        if code in used:
            continue
        used.add(code)
        await _clone_match(harness, int(finished["id"]), code)
        extras.append(code)
    page = await harness.alice.slash("strife", subcommand="profile", page=99)
    view = page.view()
    blob = text(view)
    assert _button(view, source="next").disabled
    assert any(code in blob for code in extras)
    assert not _button(view, source="prev").disabled

    invalid = await harness.alice.slash("strife", subcommand="replay", match="!!!!!!")
    _assert_shows(harness, invalid.text(), "common.match_not_found")


async def test_server_settings_deleted_channel_and_permission_fetch(
    harness: BotHarness,
) -> None:
    refused = await harness.alice.slash("strife", subcommand="server")
    _assert_shows(harness, refused.text(), "errors.admin_required")

    opened = await harness.owner.slash("strife", subcommand="server")
    view = opened.view()
    gone = harness.add_text_channel("ephemeral-tables")
    harness.discord.user_delete_channel(gone.id)
    denied = await harness.owner.select(view, [str(gone.id)], source="channel")
    joined = "\n".join(
        (denied.text(), *(text(m) for m in harness.owner.ephemerals()[-4:]))
    )
    _assert_shows(
        harness,
        joined,
        "errors.server_channel_missing_permissions",
        channel=f"<#{gone.id}>",
    )
    stored = await harness.db.fetchval(
        "SELECT default_channel_id FROM guilds WHERE guild_id = $1",
        harness.guild_id,
    )
    assert stored is None

    tables = harness.add_text_channel("tables")
    set_it = await harness.owner.select(
        refresh_message(harness, view), [str(tables.id)], source="channel"
    )
    set_blob = "\n".join(
        (set_it.text(), *(text(m) for m in harness.owner.ephemerals()[-4:]))
    )
    _assert_shows(harness, set_blob, "guild.channel_set", mention=f"<#{tables.id}>")
    assert (
        await harness.db.fetchval(
            "SELECT default_channel_id FROM guilds WHERE guild_id = $1",
            harness.guild_id,
        )
        == tables.id
    )
    cleared = await harness.owner.click(refresh_message(harness, view), source="clear")
    _assert_shows(harness, cleared.text(), "guild.channel_cleared")
    assert (
        await harness.db.fetchval(
            "SELECT default_channel_id FROM guilds WHERE guild_id = $1",
            harness.guild_id,
        )
        is None
    )


async def test_autocomplete_member_fetch_fallback_and_option_value(
    harness: BotHarness,
) -> None:
    idle_value = await harness.alice.autocomplete(
        "strife",
        focused="value",
        subcommand="lobby option",
        key="first_move",
        value="",
    )
    assert idle_value
    assert str(idle_value[0].get("value") or "").startswith("notice:")

    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    lobby = find_message(
        harness.discord.messages_in(harness.games_channel_id),
        source="join",
    )
    await harness.alice.slash(
        "strife", subcommand="lobby blacklist-add", user=harness.carol
    )

    ghost_id = harness.discord.ids.next()
    harness.discord.add_user(ghost_id, "ghost")
    harness.discord.add_member(harness.guild_id, ghost_id)
    settings = await open_settings(harness.alice, lobby)
    access = await open_settings_tab(harness.alice, settings, "access")
    await harness.alice.select(access, [str(ghost_id)], source="add_blacklist")

    named = await harness.alice.autocomplete(
        "strife", focused="user", subcommand="lobby blacklist-remove"
    )
    named_blob = " ".join(f"{c.get('name')}={c.get('value')}" for c in named)
    assert str(ghost_id) in named_blob
    assert "ghost" in named_blob.lower()

    harness.discord.fail_next(
        "GET", "/guilds/{guild_id}/members/{member_id}", status=404
    )
    unknown = await harness.alice.autocomplete(
        "strife", focused="user", subcommand="lobby blacklist-remove", user=""
    )
    unknown_blob = " ".join(str(c.get("name") or "") for c in unknown)
    assert str(ghost_id) in " ".join(str(c.get("value") or "") for c in unknown)
    assert "ghost" in unknown_blob.lower()

    _leave_guild(harness, harness.carol.id)
    left = await harness.alice.autocomplete(
        "strife", focused="user", subcommand="lobby blacklist-remove", user=""
    )
    left_blob = " ".join(f"{c.get('name')}={c.get('value')}" for c in left)
    assert str(harness.carol.id) in left_blob

    other = await harness.add_guild("Second", users=[harness.alice, harness.dave])
    away = await harness.alice.autocomplete(
        "strife",
        focused="user",
        subcommand="lobby blacklist-remove",
        channel=other.games_channel_id,
    )
    away_vals = {str(c.get("value") or "") for c in away}
    assert str(ghost_id) in away_vals or str(harness.carol.id) in away_vals

    opts = await harness.alice.autocomplete(
        "strife",
        focused="value",
        subcommand="lobby option",
        key="first_move",
        value="c",
    )
    assert any("creator" in str(c.get("value") or "").lower() for c in opts)


async def test_game_slash_followup_fault_and_replay_autocomplete_duration(
    harness: BotHarness,
) -> None:
    finished = await _play_ttt(harness)
    await harness.db.execute(
        """
        UPDATE matches
        SET started_at = NULL, ended_at = NULL, total_turns = 7
        WHERE id = $1
        """,
        finished["id"],
    )
    await harness.db.execute(
        "UPDATE match_players SET result = NULL WHERE match_id = $1",
        finished["id"],
    )
    choices = await harness.alice.autocomplete(
        "strife", focused="match", subcommand="replay", match=finished["code"][:2]
    )
    names = " ".join(str(c.get("name") or "") for c in choices)
    assert finished["code"] in {
        str(c.get("value") or "") for c in choices
    } or finished["code"] in names
    total_turns = await harness.db.fetchval(
        "SELECT total_turns FROM matches WHERE id = $1", finished["id"]
    )
    assert total_turns == 7
    assert f"{total_turns} actions" in names

    thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"color": "white"},
    )
    await harness.wait_for(
        lambda: bool(harness.thread_messages(thread.id)),
        message="chess never went live",
    )
    harness.discord.fail_next(
        "POST", "/webhooks/{webhook_id}/{webhook_token}", status=500
    )
    faulted = await harness.alice.slash(
        "chess", subcommand="move", move="e4", channel=thread.id
    )
    _assert_shows(harness, faulted.text(), "common.error")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    sources = [m["source"] for m in await harness.moves(row["id"])]
    assert "move" in sources


async def test_forfeit_from_lobby_and_replay_from_live_code_hash(
    harness: BotHarness,
) -> None:
    await harness.alice.slash("play", game="tictactoe")
    lobby_forfeit = await harness.alice.slash("strife", subcommand="forfeit")
    _assert_shows(harness, lobby_forfeit.text(), "errors.not_in_game")

    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    spectator = await harness.carol.slash(
        "strife", subcommand="forfeit", channel=thread.id
    )
    _assert_shows(harness, spectator.text(), "errors.not_in_game")

    dm = harness.ensure_dm_channel(harness.alice)
    dm_replay = await harness.alice.slash(
        "strife", subcommand="replay", match="222222", channel=dm
    )
    _assert_shows(harness, dm_replay.text(), "common.match_not_found")
