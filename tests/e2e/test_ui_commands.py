"""E2E coverage for /strife UI commands, catalog/about, replay, profile, rematch."""

from __future__ import annotations

import random
from pathlib import Path
from typing import Any

import pytest
from discord.app_commands import Group

from strife import __platform_version__, __version__
from tests.harness.bot import BotHarness
from tests.harness.driver import play_until_finished, start_match
from tests.harness.fake_discord import InteractionResult
from tests.harness.render import (
    buttons,
    find_message,
    selects,
    text,
    tile_button,
    walk_components,
)
from tests.harness.users import FakeUser, _lookup_command, _nest_command_data

pytestmark = pytest.mark.e2e

_WIN_MOVES = ((0, 0), (1, 0), (1, 1), (2, 0), (2, 2))
_DRAW_MOVES = (
    (0, 0),
    (1, 1),
    (0, 1),
    (0, 2),
    (2, 0),
    (1, 0),
    (1, 2),
    (2, 1),
    (2, 2),
)

_ALL_OFF = {
    "tictactoe": {"enabled": False},
    "mafia": {"enabled": False},
    "connect_four": {"enabled": False},
    "liars_dice": {"enabled": False},
    "spyfall": {"enabled": False},
    "coup": {"enabled": False},
    "chess": {"enabled": False},
    "test": {"enabled": False},
}

_SLASHY_TOML = """\
key = "slashy"
version = "1.0.0"
platform_version = "3.0.0"
dependencies = []
"""

_SLASHY_INIT = "from .game import Slashy\nGAME = Slashy\n"

_SLASHY_GAME = r"""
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
from strife.presentation.components import ActionRow, Button, ButtonStyle, LayoutView
from strife.presentation.game_ui import action_status, add_controls, game_container


async def _hints(current: str):
    if current == "boom":
        raise RuntimeError("autocomplete boom")
    if current == "none":
        return []
    return [c for c in ("alpha", "beta", "gamma") if current.lower() in c]


async def _int_hints(current: str):
    return []


@game_metadata_from(
    key="slashy",
    name="Slashy",
    summary="Slash-command coverage probe.",
    description="Pass a token via button or slash.",
    player_count=PlayerCount(fixed=2),
    player_order=PlayerOrder.CREATOR_FIRST,
    slash_moves=(
        SlashMove(
            name="pass",
            description="Pass the token",
            params=(
                MoveParam(
                    name="n",
                    type=ParamType.INT,
                    description="Unused int with few choices",
                    required=False,
                    choices=("1", "2", "3"),
                ),
                MoveParam(
                    name="hint",
                    type=ParamType.STRING,
                    description="Autocomplete probe",
                    required=False,
                    autocomplete=_hints,
                ),
                MoveParam(
                    name="many",
                    type=ParamType.STRING,
                    description="Too many fixed choices",
                    required=False,
                    choices=tuple(str(i) for i in range(30)),
                ),
                MoveParam(
                    name="badint",
                    type=ParamType.INT,
                    description="Non-integer choices for an int param",
                    required=False,
                    choices=("x", "y"),
                ),
                MoveParam(
                    name="inum",
                    type=ParamType.INT,
                    description="Int autocomplete that is always empty",
                    required=False,
                    autocomplete=_int_hints,
                ),
            ),
        ),
        SlashMove(
            name="poke",
            description="Not a legal action this turn",
            params=(),
        ),
    ),
)
class Slashy(TurnBasedGame):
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

    async def play(self, ctx: GameContext) -> GameOutcome:
        for _ in range(2):
            await self.take_turn(ctx, {"pass"})
        return GameOutcome(
            results={0: Result.WIN, 1: Result.LOSS},
            summary={"winner": 0},
            description=f"{self.players[0].mention} won",
            player_descriptions={0: "Won", 1: "Lost"},
        )
"""

_TOME_TOML = """\
key = "tome"
version = "9.9.9"
platform_version = "3.0.0"
dependencies = []
"""

_TOME_INIT = "from .game import Tome\nGAME = Tome\n"

_TOME_GAME = r"""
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
    key="tome",
    name="Tome",
    summary="Changelog pagination probe.",
    description="Exists so /strife about can open a huge per-game changelog.",
    player_count=PlayerCount(fixed=2),
    player_order=PlayerOrder.CREATOR_FIRST,
)
class Tome(TurnBasedGame):
    def apply_move(self, move: Move) -> None:
        return

    def render(self, ctx: GameContext, *, lead=None, prefix_emoji=None) -> LayoutView:
        view = LayoutView()
        view.add_container(game_container(ctx, lead=lead, prefix_emoji=prefix_emoji))
        return view

    async def play(self, ctx: GameContext) -> GameOutcome:
        return GameOutcome(
            results={0: Result.WIN, 1: Result.LOSS},
            summary={"winner": 0},
            description="done",
            player_descriptions={0: "Won", 1: "Lost"},
        )
"""

_TOME_CHANGELOG = """\
[[release]]
version = "9.9.9"
date = "2026-10-04"
summary = "A very long release that must be trimmed to fit a Discord message."
added = [
  "{}",
]
changed = ["Rewrote the index"]
fixed = ["Torn page"]
removed = ["Dust"]

[[release]]
version = "1.0.0"
date = "2026-01-01"
summary = "Initial tome."
added = ["First note"]
""".format("W" * 3800)

_MUTE_TOML = """\
key = "mute"
version = "1.0.0"
platform_version = "3.0.0"
dependencies = []
"""

_MUTE_INIT = "from .game import Mute\nGAME = Mute\n"

_MUTE_GAME = r"""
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
    key="mute",
    name="Mute",
    summary="A game with no changelog.toml.",
    description="Exists so catalog can render a game without changelog notes.",
    player_count=PlayerCount(fixed=2),
    player_order=PlayerOrder.CREATOR_FIRST,
)
class Mute(TurnBasedGame):
    def apply_move(self, move: Move) -> None:
        return

    def render(self, ctx: GameContext, *, lead=None, prefix_emoji=None) -> LayoutView:
        view = LayoutView()
        view.add_container(game_container(ctx, lead=lead, prefix_emoji=prefix_emoji))
        return view

    async def play(self, ctx: GameContext) -> GameOutcome:
        return GameOutcome(
            results={0: Result.WIN, 1: Result.LOSS},
            summary={"winner": 0},
            description="done",
            player_descriptions={0: "Won", 1: "Lost"},
        )
"""


def _write_slashy(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "plugin.toml").write_text(_SLASHY_TOML, encoding="utf-8")
    (dest / "__init__.py").write_text(_SLASHY_INIT, encoding="utf-8")
    (dest / "game.py").write_text(_SLASHY_GAME, encoding="utf-8")


def _write_tome(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "plugin.toml").write_text(_TOME_TOML, encoding="utf-8")
    (dest / "__init__.py").write_text(_TOME_INIT, encoding="utf-8")
    (dest / "game.py").write_text(_TOME_GAME, encoding="utf-8")
    (dest / "changelog.toml").write_text(_TOME_CHANGELOG, encoding="utf-8")


def _write_mute(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "plugin.toml").write_text(_MUTE_TOML, encoding="utf-8")
    (dest / "__init__.py").write_text(_MUTE_INIT, encoding="utf-8")
    (dest / "game.py").write_text(_MUTE_GAME, encoding="utf-8")


async def _slash(
    user: FakeUser,
    *parts: str,
    channel: int | None = None,
    **options: Any,
) -> InteractionResult:
    """Invoke a slash command even when an option is named ``name``.

    FakeUser.slash binds the ``name`` keyword to the command path, so
    ``/strife bot remove name:...`` has to go through this helper.
    """
    command = _lookup_command(user.harness.bot.tree, list(parts))
    if isinstance(command, Group):
        raise AssertionError(f"/{' '.join(parts)} is a group, not a command")
    channel_id = int(channel or user.harness.games_channel_id)
    data = _nest_command_data(list(parts), command, options)
    payload = user._interaction_payload(
        type=2,
        channel_id=channel_id,
        data=user._with_resolved(data, channel_id),
    )
    return await user._dispatch(payload)


def _shown(user: FakeUser, result: InteractionResult) -> dict:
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
    payloads.extend(user.ephemerals()[-4:])
    return "\n".join(text(p) for p in payloads if p)


def _refresh(harness: BotHarness, message: dict) -> dict:
    current = harness.discord.get_message(int(message["id"]))
    assert current is not None, "message disappeared"
    return current


def _button(message: dict, *, source: str | None = None, label: str | None = None):
    for button in buttons(message):
        if source is not None and button.source != source:
            continue
        if label is not None and (button.label or "") != label:
            continue
        return button
    raise AssertionError(
        f"no button source={source!r} label={label!r} "
        f"available={[(b.source, b.label, b.disabled) for b in buttons(message)]}"
    )


def _select(message: dict, *, source: str):
    for sel in selects(message):
        if sel.source == source:
            return sel
    raise AssertionError(
        f"no select source={source!r} "
        f"available={[(s.source, s.placeholder) for s in selects(message)]}"
    )


def _modal_fields(modal: dict, value: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for item in walk_components(modal.get("components") or []):
        if int(item.get("type") or 0) == 4 and item.get("custom_id"):
            fields[str(item["custom_id"])] = value
    if not fields:
        raise AssertionError(f"modal has no text inputs: {modal}")
    return fields


def _board_ttt(harness: BotHarness, thread_id: int) -> dict:
    for message in reversed(harness.thread_messages(thread_id)):
        tiles = [b for b in buttons(message) if (b.source or "").startswith("tile_")]
        if len(tiles) == 9:
            return message
    raise AssertionError(f"no tic-tac-toe board in thread {thread_id}")


async def _click_tile(
    harness: BotHarness, user: FakeUser, board: dict, col: int, row: int
) -> dict:
    tile = tile_button(board, col, row)
    await user.click(board, custom_id=tile.custom_id)
    return _refresh(harness, board)


async def _play_ttt(
    harness: BotHarness,
    moves: tuple[tuple[int, int], ...] = _WIN_MOVES,
    *,
    creator: FakeUser | None = None,
    joiner: FakeUser | None = None,
) -> dict:
    creator = creator or harness.alice
    joiner = joiner or harness.bob
    thread = await start_match(harness, "tictactoe", creator=creator, joiners=[joiner])
    board = _board_ttt(harness, thread.id)
    actors = (creator, joiner)
    for i, (col, row) in enumerate(moves):
        board = await _click_tile(harness, actors[i % 2], board, col, row)
    await harness.wait_for(
        lambda: (
            "won" in text(harness.discord.get_message(int(board["id"])) or {}).lower()
            or "draw"
            in text(harness.discord.get_message(int(board["id"])) or {}).lower()
        ),
        message="tictactoe never finished",
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    assert row["status"] == "completed"
    return row


def _rematch_message(harness: BotHarness, *, allow_disabled: bool = False) -> dict:
    for message in reversed(harness.discord.messages_in(harness.games_channel_id)):
        votes = [b for b in buttons(message) if b.source == "vote"]
        if not votes:
            continue
        if allow_disabled or any(not b.disabled for b in votes):
            return message
    raise AssertionError("no rematch offer in the games channel")


async def _wait_live_rematch(
    harness: BotHarness, *, exclude_ids: set[int] | None = None
) -> dict:
    skip = exclude_ids or set()

    def _found() -> bool:
        return any(
            int(m["id"]) not in skip
            and any(b.source == "vote" and not b.disabled for b in buttons(m))
            for m in harness.discord.messages_in(harness.games_channel_id)
        )

    await harness.wait_for(_found, message="live rematch never posted")
    return _rematch_message(harness)


def _ready_lobbies(harness: BotHarness) -> list[dict]:
    return [
        m
        for m in harness.discord.messages_in(harness.games_channel_id)
        if any((b.label or "") == "Ready" for b in buttons(m))
        and not any(b.source == "vote" for b in buttons(m))
    ]


def _add_text_channel(harness: BotHarness, name: str):
    channel = harness.discord.add_text_channel(harness.guild_id, name)
    harness.bot._connection.parse_channel_create(channel.payload(harness.discord))
    return channel


def _strip_bot_admin_role(harness: BotHarness) -> None:
    """Drop the bot's managed Administrator role so channel perms fall back to @everyone."""
    guild = harness.discord.guilds[harness.guild_id]
    for rid in list(guild.role_ids):
        role = harness.discord.roles.get(rid)
        if role is None or not role.managed or rid == guild.id:
            continue
        role.permissions = "0"
        harness.bot._connection.parse_guild_role_update(
            {"guild_id": str(guild.id), "role": role.payload()}
        )


def _leave_guild(harness: BotHarness, user_id: int) -> None:
    """Simulate a member leaving: Discord GUILD_MEMBER_REMOVE plus store cleanup."""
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


async def _open_settings_ephemeral(user: FakeUser, lobby: dict) -> dict:
    result = await user.click(_refresh(user.harness, lobby), source="settings")
    return _shown(user, result)


# ---------------------------------------------------------------------------
# Catalog / about / changelog
# ---------------------------------------------------------------------------


async def test_catalog_page_option_jump_invalid_and_play_now(
    harness: BotHarness,
) -> None:
    clamped = await harness.alice.slash("strife", subcommand="catalog", page=0)
    view = _shown(harness.alice, clamped)
    blob = text(view)
    _assert_shows(harness, blob, "catalog.header")
    _assert_shows(harness, blob, "catalog.subtitle", count=7)
    assert "Chess" in blob or "Coup" in blob or "Tic-Tac-Toe" in blob
    assert _button(view, source="prev").disabled
    assert not _button(view, source="next").disabled

    jumped = await harness.alice.slash("strife", subcommand="catalog", page=99)
    view = _shown(harness.alice, jumped)
    last = text(view)
    assert last != blob
    assert _button(view, source="next").disabled
    assert not _button(view, source="prev").disabled

    jump = await harness.alice.click(view, source="jump")
    assert jump.modal
    invalid = await harness.alice.submit_modal(
        jump, **_modal_fields(jump.modal, "nope")
    )
    _assert_shows(harness, _blob(harness.alice, invalid), "common.invalid_page")
    still = _refresh(harness, view)
    assert _button(still, source="next").disabled

    jump = await harness.alice.click(still, source="jump")
    await harness.alice.submit_modal(jump, **_modal_fields(jump.modal, "1"))
    view = _refresh(harness, still)
    assert _button(view, source="prev").disabled
    await harness.alice.click(view, source="play")
    lobby = find_message(
        harness.discord.messages_in(harness.games_channel_id),
        button_label="Join",
    )
    assert (
        "Tic-Tac-Toe" in text(lobby)
        or "Connect Four" in text(lobby)
        or "Chess" in text(lobby)
    )


async def test_empty_catalog_when_every_game_is_disabled(boot) -> None:
    harness = await boot(games=_ALL_OFF)
    result = await harness.alice.slash("strife", subcommand="catalog")
    view = _shown(harness.alice, result)
    blob = text(view)
    _assert_shows(harness, blob, "catalog.empty")
    _assert_shows(harness, blob, "catalog.subtitle", count=0)
    assert not any(b.source == "play" for b in buttons(view))
    assert not any(b.source == "next" for b in buttons(view))

    none = await harness.alice.autocomplete(
        "strife", focused="game", subcommand="profile", game="tic"
    )
    # Profile autocomplete uses the registry, not the enabled-game filter.
    assert any(str(c.get("value") or "") == "tictactoe" for c in none)

    opened = await harness.alice.slash("strife", subcommand="about")
    view = _shown(harness.alice, opened)
    await harness.alice.click(view, source="changes")
    view = _refresh(harness, view)
    await harness.alice.click(view, source="games")
    view = _refresh(harness, view)
    _assert_shows(harness, text(view), "changes.no_games")
    assert not any(b.source == "game" for b in buttons(view))


async def test_about_tabs_changelog_games_and_catalog_entry(
    harness: BotHarness,
) -> None:
    opened = await harness.alice.slash("strife", subcommand="about")
    view = _shown(harness.alice, opened)
    blob = text(view)
    _assert_shows(harness, blob, "about.title")
    _assert_shows(
        harness,
        blob,
        "about.version_line",
        platform=__platform_version__,
        version=__version__,
    )
    assert any(b.url for b in buttons(view) if b.style == 5)

    await harness.alice.click(view, source="background")
    view = _refresh(harness, view)
    _assert_shows(harness, text(view), "about.bg_title")
    await harness.alice.click(view, source="back")
    view = _refresh(harness, view)
    _assert_shows(harness, text(view), "about.title")

    await harness.alice.click(view, source="attributions")
    view = _refresh(harness, view)
    _assert_shows(harness, text(view), "about.attributions_title")
    await harness.alice.click(view, source="back")
    view = _refresh(harness, view)

    await harness.alice.click(view, source="changes")
    view = _refresh(harness, view)
    changes = text(view)
    _assert_shows(harness, changes, "changes.title")
    _assert_shows(harness, changes, "changes.bot_heading")
    _assert_shows(harness, changes, "changes.platform_heading")

    await harness.alice.click(view, source="bot")
    view = _refresh(harness, view)
    assert _button(view, source="bot").disabled
    bot_page = text(view)
    nxt = _button(view, source="next")
    assert not nxt.disabled
    await harness.alice.click(view, source="next")
    view = _refresh(harness, view)
    assert text(view) != bot_page
    await harness.alice.click(view, source="prev")
    view = _refresh(harness, view)

    await harness.alice.click(view, source="platform")
    view = _refresh(harness, view)
    assert __platform_version__ in text(view) or "Platform" in text(view)

    await harness.alice.click(view, source="games")
    view = _refresh(harness, view)
    games_blob = text(view)
    _assert_shows(harness, games_blob, "changes.games_title")
    assert "Tic-Tac-Toe" in games_blob or "Chess" in games_blob
    assert any(b.source == "game" for b in buttons(view))
    games_next = _button(view, source="next")
    assert not games_next.disabled
    await harness.alice.click(view, source="next")
    view = _refresh(harness, view)
    page2_text = text(view)
    assert page2_text != games_blob
    await harness.alice.click(view, source="prev")
    view = _refresh(harness, view)

    await harness.alice.click(view, source="game")
    view = _refresh(harness, view)
    game_blob = text(view)
    _assert_shows(harness, game_blob, "changes.game_title")
    assert "v" in game_blob.lower() or "1." in game_blob
    await harness.alice.click(view, source="back")
    view = _refresh(harness, view)
    _assert_shows(harness, text(view), "changes.title")

    about = await harness.alice.slash("strife", subcommand="about")
    view = _shown(harness.alice, about)
    await harness.alice.click(view, source="catalog")
    view = _refresh(harness, view)
    _assert_shows(harness, text(view), "catalog.header")
    _assert_shows(harness, text(view), "catalog.subtitle", count=7)


async def test_huge_game_changelog_is_trimmed_and_paged(boot) -> None:
    harness = await boot(
        plugins={"tome": _write_tome, "mute": _write_mute},
        games={"tome": {"enabled": True}, "mute": {"enabled": True}},
    )
    catalog = await harness.alice.slash("strife", subcommand="catalog")
    cat_view = _shown(harness.alice, catalog)
    cat_blob = text(cat_view)
    for _ in range(8):
        if "Mute" in cat_blob:
            break
        nxt = next(
            (b for b in buttons(cat_view) if b.source == "next" and not b.disabled),
            None,
        )
        if nxt is None:
            break
        await harness.alice.click(cat_view, source="next")
        cat_view = _refresh(harness, cat_view)
        cat_blob = text(cat_view)
    assert "Mute" in cat_blob
    opened = await harness.alice.slash("strife", subcommand="about")
    view = _shown(harness.alice, opened)
    await harness.alice.click(view, source="changes")
    view = _refresh(harness, view)
    await harness.alice.click(view, source="games")
    view = _refresh(harness, view)
    tome_view = None
    for _ in range(6):
        if "Tome" in text(view):
            tome_view = view
            break
        nxt = next(
            (b for b in buttons(view) if b.source == "next" and not b.disabled), None
        )
        if nxt is None:
            break
        await harness.alice.click(view, source="next")
        view = _refresh(harness, view)
    assert tome_view is not None, text(view)
    game_btns = [b for b in buttons(tome_view) if b.source == "game" and not b.disabled]
    assert game_btns
    await harness.alice.click(tome_view, custom_id=game_btns[-1].custom_id)
    detail = _refresh(harness, tome_view)
    if "Tome" not in text(detail):
        await harness.alice.click(detail, source="games")
        detail = _refresh(harness, detail)
        while "Tome" not in text(detail) and any(
            b.source == "next" and not b.disabled for b in buttons(detail)
        ):
            await harness.alice.click(detail, source="next")
            detail = _refresh(harness, detail)
        game_btns = [
            b for b in buttons(detail) if b.source == "game" and not b.disabled
        ]
        await harness.alice.click(detail, custom_id=game_btns[0].custom_id)
        detail = _refresh(harness, detail)
    assert "Tome" in text(detail), text(detail)
    blob = text(detail)
    _assert_shows(harness, blob, "changes.game_title")
    assert "…" in blob or len(blob) < 4000
    assert "9.9.9" in blob


# ---------------------------------------------------------------------------
# Server settings
# ---------------------------------------------------------------------------


async def test_server_settings_set_clear_permissions_and_non_admin(
    harness: BotHarness,
) -> None:
    refused = await harness.alice.slash("strife", subcommand="server")
    _assert_shows(harness, _blob(harness.alice, refused), "errors.admin_required")

    harness.discord.grant(harness.guild_id, harness.alice.id, manage_guild=True)
    still = await harness.alice.slash("strife", subcommand="server")
    _assert_shows(harness, _blob(harness.alice, still), "errors.admin_required")

    opened = await harness.owner.slash("strife", subcommand="server")
    view = _shown(harness.owner, opened)
    _assert_shows(harness, text(view), "server.title")
    _assert_shows(harness, text(view), "server.no_channel")
    assert not any(b.source == "clear" for b in buttons(view))

    await harness.owner.click_custom_id(
        view, _select(view, source="channel").custom_id, component_type=8, values=[]
    )
    view = _refresh(harness, view)
    _assert_shows(harness, text(view), "server.no_channel")
    stored = await harness.db.fetchval(
        "SELECT default_channel_id FROM guilds WHERE guild_id = $1",
        harness.guild_id,
    )
    assert stored is None

    tables = _add_text_channel(harness, "tables")
    locked = _add_text_channel(harness, "locked")
    _strip_bot_admin_role(harness)
    denied = await harness.owner.select(view, [str(locked.id)], source="channel")
    denied_blob = _blob(harness.owner, denied)
    joined = "\n".join(
        (text(_shown(harness.owner, denied)), denied_blob)
        + tuple(text(m) for m in harness.owner.ephemerals()[-4:])
    )
    _assert_shows(
        harness,
        joined,
        "errors.server_channel_missing_permissions",
        channel=f"<#{locked.id}>",
        permissions=harness.t("lobby.permission_manage_threads"),
    )
    stored = await harness.db.fetchval(
        "SELECT default_channel_id FROM guilds WHERE guild_id = $1",
        harness.guild_id,
    )
    assert stored is None

    # Restore bot admin so the next pick succeeds: re-grant via a new admin role.
    harness.discord.grant(
        harness.guild_id, harness.discord.bot_user_id, administrator=True
    )
    opened = await harness.owner.slash("strife", subcommand="server")
    view = _shown(harness.owner, opened)
    view_id = int(view["id"])
    picked = await harness.owner.select(view, [str(tables.id)], source="channel")
    _assert_shows(
        harness,
        _blob(harness.owner, picked),
        "guild.channel_set",
        mention=f"<#{tables.id}>",
    )
    stored = await harness.db.fetchval(
        "SELECT default_channel_id FROM guilds WHERE guild_id = $1",
        harness.guild_id,
    )
    assert stored == tables.id
    view = harness.discord.get_message(view_id)
    assert view is not None
    _assert_shows(
        harness, text(view), "server.current_channel", mention=f"<#{tables.id}>"
    )
    assert _button(view, source="clear")

    cleared = await harness.owner.click(view, source="clear")
    clear_blob = "\n".join(
        (
            text(_refresh(harness, view)),
            _blob(harness.owner, cleared),
            *(text(m) for m in harness.owner.ephemerals()[-4:]),
        )
    )
    _assert_shows(harness, clear_blob, "guild.channel_cleared")
    stored = await harness.db.fetchval(
        "SELECT default_channel_id FROM guilds WHERE guild_id = $1",
        harness.guild_id,
    )
    assert stored is None
    view = _refresh(harness, view)
    _assert_shows(harness, text(view), "server.no_channel")
    assert not any(b.source == "clear" for b in buttons(view))


# ---------------------------------------------------------------------------
# Profile
# ---------------------------------------------------------------------------


async def test_profile_empty_other_user_bot_filter_page_and_invalid_jump(
    harness: BotHarness,
) -> None:
    empty = await harness.eve.slash("strife", subcommand="profile")
    empty_view = _shown(harness.eve, empty)
    empty_blob = text(empty_view)
    _assert_shows(harness, empty_blob, "profile.title", name="eve")
    _assert_shows(harness, empty_blob, "profile.no_matches")
    _assert_shows(harness, empty_blob, "profile.stats", wins=0, losses=0, draws=0)
    assert _button(empty_view, source="prev").disabled
    assert _button(empty_view, source="next").disabled

    unknown = await harness.eve.slash("strife", subcommand="profile", game="nonesuch")
    _assert_shows(harness, _blob(harness.eve, unknown), "errors.unknown_game")

    empty_replay = await harness.eve.autocomplete(
        "strife", focused="match", subcommand="replay", match=""
    )
    assert empty_replay

    bot_profile = await harness.alice.slash(
        "strife", subcommand="profile", user=harness.discord.bot_user_id
    )
    bot_blob = text(_shown(harness.alice, bot_profile))
    _assert_shows(harness, bot_blob, "profile.no_matches")

    win = await _play_ttt(harness, _WIN_MOVES)
    draw_row = await _play_ttt(harness, _DRAW_MOVES)
    extras = []
    for _ in range(5):
        thread = await start_match(
            harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
        )
        await harness.alice.slash("strife", subcommand="forfeit", channel=thread.id)

        async def _done(tid=thread.id) -> bool:
            row = await harness.match_row(thread_id=tid)
            return row is not None and row["status"] != "live"

        await harness.wait_for(_done, message="forfeit did not end match")
        extras.append(await harness.match_row(thread_id=thread.id))

    self_view = await harness.alice.slash(
        "strife", subcommand="profile", page=1, game="Tic-Tac-Toe"
    )
    shown = _shown(harness.alice, self_view)
    blob = text(shown)
    assert "Tic-Tac-Toe" in blob
    _assert_shows(harness, blob, "profile.stats", wins=1, losses=5, draws=1)
    assert win["code"] in blob or draw_row["code"] in blob or extras[0]["code"] in blob
    assert _button(shown, source="prev").disabled
    nxt = _button(shown, source="next")
    assert not nxt.disabled

    await harness.alice.click(shown, source="next")
    shown = _refresh(harness, shown)
    page2 = text(shown)
    assert page2 != blob
    assert _button(shown, source="next").disabled

    jump = await harness.alice.click(shown, source="jump")
    assert jump.modal
    invalid = await harness.alice.submit_modal(jump, **_modal_fields(jump.modal, "abc"))
    _assert_shows(harness, _blob(harness.alice, invalid), "common.invalid_page")

    jump = await harness.alice.click(_refresh(harness, shown), source="jump")
    await harness.alice.submit_modal(jump, **_modal_fields(jump.modal, "1"))
    shown = _refresh(harness, shown)
    assert _button(shown, source="prev").disabled

    choices = await harness.alice.autocomplete(
        "strife", focused="game", subcommand="profile", game="tic"
    )
    values = {str(c.get("value") or "") for c in choices}
    assert "tictactoe" in values

    other = await harness.alice.slash("strife", subcommand="profile", user=harness.bob)
    other_blob = text(_shown(harness.alice, other))
    assert "bob" in other_blob.lower()
    shown = _refresh(harness, shown)
    replay_sel = next((s for s in selects(shown) if s.source == "open"), None)
    if replay_sel is None:
        _assert_shows(harness, text(shown), "profile.no_completed_replays")
        assert extras
    else:
        await harness.alice.select(shown, [replay_sel.options[0][1]], source="open")
        replay_text = "\n".join(text(m) for m in harness.alice.ephemerals()[-3:])
        assert "Action " in replay_text


# ---------------------------------------------------------------------------
# Replay
# ---------------------------------------------------------------------------


async def test_replay_live_invalid_jump_owner_other_guild_and_files(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    live = await harness.match_row(thread_id=thread.id)
    assert live is not None
    live_code = live["code"]
    still_live = await harness.alice.slash(
        "strife", subcommand="replay", match=live_code
    )
    _assert_shows(harness, _blob(harness.alice, still_live), "common.replay_still_live")

    board = _board_ttt(harness, thread.id)
    for i, (col, row) in enumerate(_WIN_MOVES):
        actor = harness.alice if i % 2 == 0 else harness.bob
        board = await _click_tile(harness, actor, board, col, row)
    await harness.wait_for(
        lambda: (
            "won" in text(harness.discord.get_message(int(board["id"])) or {}).lower()
        ),
        message="tictactoe never showed a winner",
    )
    finished = await harness.match_row(thread_id=thread.id)
    assert finished is not None and finished["status"] == "completed"
    code = finished["code"]

    choices = await harness.alice.autocomplete(
        "strife", focused="match", subcommand="replay", match=code[:2]
    )
    values = {str(c.get("value") or "") for c in choices}
    names = " ".join(str(c.get("name") or "") for c in choices)
    assert code in values or code in names
    missed = await harness.alice.autocomplete(
        "strife", focused="match", subcommand="replay", match="zzzznotacode"
    )
    missed_values = {str(c.get("value") or "") for c in missed}
    assert code not in missed_values

    rematch = _rematch_message(harness)
    replay_btn = _button(rematch, source="open")
    opened = await harness.alice.click(rematch, custom_id=replay_btn.custom_id)
    view = _shown(harness.alice, opened)
    blob = text(view)
    assert code in blob
    assert "Action 1/" in blob or harness.shows(blob, "replay.action_label")
    assert _button(view, source="first").disabled
    assert _button(view, source="prev").disabled
    assert not _button(view, source="next").disabled

    jump = await harness.alice.click(view, source="jump")
    assert jump.modal
    invalid = await harness.alice.submit_modal(jump, **_modal_fields(jump.modal, "xyz"))
    assert "valid" in _blob(harness.alice, invalid).lower()
    view = _refresh(harness, view)
    assert "Action 1/" in text(view)

    jump = await harness.alice.click(view, source="jump")
    await harness.alice.submit_modal(jump, **_modal_fields(jump.modal, "0"))
    view = _refresh(harness, view)
    assert "Action 1/" in text(view)

    await harness.alice.click(view, source="last")
    view = _refresh(harness, view)
    last_blob = text(view)
    assert _button(view, source="next").disabled
    assert "Action " in last_blob

    hijack = await harness.bob.click(view, source="prev")
    _assert_shows(harness, _blob(harness.bob, hijack), "common.replay_owner_only")
    view = _refresh(harness, view)
    assert _button(view, source="next").disabled

    other = await harness.add_guild("Other Server", users=[harness.alice, harness.bob])
    away = await harness.alice.slash(
        "strife",
        subcommand="replay",
        match=code,
        channel=other.games_channel_id,
    )
    _assert_shows(harness, _blob(harness.alice, away), "common.match_not_found")

    chess_thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"color": "white"},
        channel=harness.games_channel_id,
    )
    await harness.wait_for(
        lambda: bool(harness.thread_messages(chess_thread.id)),
        message="chess board never posted",
    )
    await harness.alice.slash(
        "chess", subcommand="move", move="e4", channel=chess_thread.id
    )
    await harness.alice.slash("strife", subcommand="forfeit", channel=chess_thread.id)

    async def _chess_done() -> bool:
        row = await harness.match_row(thread_id=chess_thread.id)
        return row is not None and row["status"] != "live"

    await harness.wait_for(_chess_done, message="chess forfeit did not end")
    chess_row = await harness.match_row(thread_id=chess_thread.id)
    assert chess_row is not None
    chess_replay = await harness.alice.slash(
        "strife", subcommand="replay", match=chess_row["code"]
    )
    chess_view = _shown(harness.alice, chess_replay)
    _assert_shows(harness, text(chess_view), "replay.title")
    stored = harness.discord.messages[int(chess_view["id"])]
    if stored.attachment_filenames:
        assert any(
            name.lower().endswith(".png") for name in stored.attachment_filenames
        )
    await harness.alice.click(chess_view, source="next")
    chess_view = _refresh(harness, chess_view)
    assert "Action 2/" in text(chess_view) or "Move " in text(chess_view)
    await harness.alice.click(chess_view, source="first")
    chess_view = _refresh(harness, chess_view)
    assert _button(chess_view, source="prev").disabled

    stale_thread = await start_match(
        harness, "tictactoe", creator=harness.carol, joiners=[harness.dave]
    )
    await harness.carol.slash("strife", subcommand="forfeit", channel=stale_thread.id)

    async def _stale_done() -> bool:
        row = await harness.match_row(thread_id=stale_thread.id)
        return row is not None and row["status"] != "live"

    await harness.wait_for(_stale_done, message="stale-format forfeit never finished")
    stale_row = await harness.match_row(thread_id=stale_thread.id)
    assert stale_row is not None
    await harness.db.execute(
        "UPDATE matches SET log_format = 0 WHERE id = $1", stale_row["id"]
    )
    stale = await harness.carol.slash(
        "strife", subcommand="replay", match=stale_row["code"]
    )
    _assert_shows(harness, _blob(harness.carol, stale), "common.replay_old_format")


async def test_replay_abandoned_match_shows_abandoned_outcome(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    await harness.alice.slash("strife", subcommand="forfeit", channel=thread.id)

    async def _done() -> bool:
        row = await harness.match_row(thread_id=thread.id)
        return row is not None and row["status"] != "live"

    await harness.wait_for(_done, message="forfeit never finished")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    result = await harness.alice.slash("strife", subcommand="replay", match=row["code"])
    blob = text(_shown(harness.alice, result))
    assert row["code"] in blob
    assert "forfeit" in blob.lower()
    assert row["status"] == "abandoned"


# ---------------------------------------------------------------------------
# Game slash commands
# ---------------------------------------------------------------------------


async def test_chess_slash_wrong_thread_turn_invalid_and_success(
    harness: BotHarness,
) -> None:
    outside = await harness.alice.slash(
        "chess", subcommand="move", move="e4", channel=harness.games_channel_id
    )
    _assert_shows(harness, _blob(harness.alice, outside), "errors.no_game_in_channel")

    ttt = await start_match(
        harness, "tictactoe", creator=harness.carol, joiners=[harness.dave]
    )
    wrong = await harness.alice.slash(
        "chess", subcommand="move", move="e4", channel=ttt.id
    )
    _assert_shows(harness, _blob(harness.alice, wrong), "errors.wrong_game_command")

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
    spectator = await harness.carol.slash(
        "chess", subcommand="move", move="e4", channel=thread.id
    )
    _assert_shows(harness, _blob(harness.carol, spectator), "errors.not_a_player")
    waiting = await harness.bob.slash(
        "chess", subcommand="move", move="e5", channel=thread.id
    )
    _assert_shows(harness, _blob(harness.bob, waiting), "common.cannot_act")

    illegal = await harness.alice.slash(
        "chess", subcommand="move", move="zzzz", channel=thread.id
    )
    _assert_shows(harness, _blob(harness.alice, illegal), "game.move_submitted")
    await harness.wait_for(
        lambda: (
            "illegal"
            in "\n".join(text(m) for m in harness.thread_messages(thread.id)).lower()
            or "invalid"
            in "\n".join(text(m) for m in harness.thread_messages(thread.id)).lower()
        ),
        message="illegal chess move never surfaced on the board",
    )
    played = await harness.alice.slash(
        "chess", subcommand="move", move="e4", channel=thread.id
    )
    _assert_shows(harness, _blob(harness.alice, played), "game.move_submitted")

    async def _moved() -> bool:
        row = await harness.match_row(thread_id=thread.id)
        if row is None:
            return False
        return any(
            "e4" in str(m["source"]) or m["source"] == "move"
            for m in await harness.moves(row["id"])
        )

    await harness.wait_for(_moved, message="legal chess slash move was not stored")


async def test_slashy_plugin_registers_params_and_enforces_turn(boot) -> None:
    harness = await boot(
        plugins={"slashy": _write_slashy, "tome": _write_tome},
        games={"slashy": {"enabled": True}, "tome": {"enabled": True}},
    )
    boom = await harness.alice.autocomplete(
        "slashy", focused="hint", subcommand="pass", hint="boom"
    )
    empty_notice = await harness.alice.autocomplete(
        "slashy", focused="hint", subcommand="pass", hint="none"
    )
    hits = await harness.alice.autocomplete(
        "slashy", focused="hint", subcommand="pass", hint="al"
    )
    ints = await harness.alice.autocomplete(
        "slashy", focused="inum", subcommand="pass", inum="1"
    )
    assert boom and str(boom[0].get("value") or "").startswith("notice:")
    assert empty_notice and str(empty_notice[0].get("value") or "").startswith(
        "notice:"
    )
    assert any("alpha" in str(c.get("name") or c.get("value") or "") for c in hits)
    assert ints == []

    outside = await harness.alice.slash("slashy", subcommand="pass", n=1)
    _assert_shows(harness, _blob(harness.alice, outside), "errors.no_game_in_channel")

    thread = await start_match(
        harness, "slashy", creator=harness.alice, joiners=[harness.bob]
    )
    await harness.wait_for(
        lambda: any(
            b.source == "pass"
            for m in harness.thread_messages(thread.id)
            for b in buttons(m)
        ),
        message="slashy Pass never appeared",
    )
    not_turn = await harness.bob.slash(
        "slashy", subcommand="pass", n=1, channel=thread.id
    )
    _assert_shows(harness, _blob(harness.bob, not_turn), "common.cannot_act")
    illegal = await harness.alice.slash("slashy", subcommand="poke", channel=thread.id)
    _assert_shows(harness, _blob(harness.alice, illegal), "errors.invalid_action")
    ok = await harness.alice.slash(
        "slashy", subcommand="pass", n=1, hint="alpha", channel=thread.id
    )
    _assert_shows(harness, _blob(harness.alice, ok), "game.move_submitted")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    passes = [m for m in await harness.moves(row["id"]) if m["source"] == "pass"]
    assert passes


# ---------------------------------------------------------------------------
# /strife lobby, bot, settings, forfeit
# ---------------------------------------------------------------------------


async def test_strife_lobby_bot_settings_and_forfeit_slash_commands(
    harness: BotHarness,
) -> None:
    no_lobby = await harness.alice.slash("strife", subcommand="settings")
    _assert_shows(harness, _blob(harness.alice, no_lobby), "errors.not_in_lobby")
    no_forfeit = await harness.alice.slash("strife", subcommand="forfeit")
    _assert_shows(harness, _blob(harness.alice, no_forfeit), "errors.not_in_game")
    unknown_user = await harness.alice.slash(
        "strife", subcommand="lobby kick", user="not-a-user"
    )
    _assert_shows(harness, _blob(harness.alice, unknown_user), "errors.unknown_user")
    unknown_join = await harness.alice.slash(
        "strife", subcommand="lobby join", creator="not-a-user"
    )
    _assert_shows(harness, _blob(harness.alice, unknown_join), "errors.unknown_user")

    idle_kick = await harness.alice.autocomplete(
        "strife", focused="user", subcommand="lobby kick"
    )
    idle_bots = await harness.alice.autocomplete(
        "strife", focused="difficulty", subcommand="bot add"
    )
    idle_opts = await harness.alice.autocomplete(
        "strife", focused="key", subcommand="lobby option"
    )
    assert idle_kick and idle_bots and idle_opts

    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    lobby = find_message(
        harness.discord.messages_in(harness.games_channel_id),
        button_label="Join",
    )

    lobby_forfeit = await harness.alice.slash("strife", subcommand="forfeit")
    _assert_shows(harness, _blob(harness.alice, lobby_forfeit), "errors.not_in_game")

    settings = await harness.alice.slash("strife", subcommand="settings")
    settings_view = _shown(harness.alice, settings)
    assert any(b.source == "tab" for b in buttons(settings_view))

    add_bots = await harness.alice.slash(
        "strife", subcommand="bot add", difficulty="easy", number=1
    )
    _assert_shows(harness, _blob(harness.alice, add_bots), "lobby.bot_added", count=1)
    lobby = _refresh(harness, lobby)
    assert "Bot-" in text(lobby)

    names = await harness.alice.autocomplete(
        "strife", focused="name", subcommand="bot remove"
    )
    bot_name = str(names[0]["value"])
    assert "Bot-" in bot_name or "easy" in bot_name.lower()
    removed = await _slash(harness.alice, "strife", "bot", "remove", name=bot_name)
    _assert_shows(harness, _blob(harness.alice, removed), "lobby.bot_removed")
    assert bot_name in _blob(harness.alice, removed)
    lobby = _refresh(harness, lobby)
    assert "Bot-" not in text(lobby)

    diffs = await harness.alice.autocomplete(
        "strife", focused="difficulty", subcommand="bot add"
    )
    assert diffs

    await harness.bob.click(lobby, source="join")
    lobby = _refresh(harness, lobby)
    await harness.alice.slash("strife", subcommand="lobby ready")
    lobby = _refresh(harness, lobby)
    assert "(Ready)" in text(lobby) or "1/" in text(lobby)
    await harness.alice.slash("strife", subcommand="lobby clear-ready")
    lobby = _refresh(harness, lobby)
    await harness.bob.click(lobby, source="leave")
    lobby = _refresh(harness, lobby)

    joined = await harness.bob.slash(
        "strife", subcommand="lobby join", creator=str(harness.alice.id)
    )
    _assert_shows(harness, _blob(harness.bob, joined), "lobby.joined")
    lobby = _refresh(harness, lobby)
    assert harness.bob.mention in text(lobby) or harness.bob.name in text(lobby)
    await harness.bob.click(lobby, source="leave")
    lobby = _refresh(harness, lobby)

    await harness.alice.slash("strife", subcommand="lobby privacy", private=True)
    lobby = _refresh(harness, lobby)
    _assert_shows(harness, text(lobby), "lobby.private_indicator")
    await harness.alice.slash("strife", subcommand="lobby reset-privacy")
    await harness.alice.slash(
        "strife", subcommand="lobby option", key="first_move", value="random"
    )
    lobby = _refresh(harness, lobby)
    assert "Random" in text(lobby)
    await harness.alice.slash("strife", subcommand="lobby reset-rules")
    lobby = _refresh(harness, lobby)

    await harness.carol.click(_refresh(harness, lobby), source="join")
    kick_choices = await harness.alice.autocomplete(
        "strife", focused="user", subcommand="lobby kick", user="c"
    )
    assert any(str(harness.carol.id) in str(c.get("value") or "") for c in kick_choices)
    kicked = await harness.alice.slash(
        "strife", subcommand="lobby kick", user=str(harness.carol.id)
    )
    _assert_shows(
        harness,
        _blob(harness.alice, kicked),
        "lobby.player_kicked",
        name=harness.carol.name,
    )
    lobby = _refresh(harness, lobby)
    assert harness.carol.mention not in text(lobby)

    await harness.alice.slash(
        "strife", subcommand="lobby blacklist-add", user=harness.carol
    )
    blocked = await harness.carol.click(_refresh(harness, lobby), source="join")
    _assert_shows(harness, _blob(harness.carol, blocked), "errors.blacklisted")
    blocked_choices = await harness.alice.autocomplete(
        "strife", focused="user", subcommand="lobby blacklist-remove"
    )
    assert blocked_choices
    await harness.alice.slash(
        "strife", subcommand="lobby blacklist-remove", user=str(harness.carol.id)
    )

    await harness.alice.slash("strife", subcommand="lobby privacy", private=True)
    lobby = _refresh(harness, lobby)
    await harness.alice.slash(
        "strife", subcommand="lobby preapprove", user=harness.dave
    )
    await harness.dave.click(lobby, source="join")
    lobby = _refresh(harness, lobby)
    assert harness.dave.mention in text(lobby) or harness.dave.name in text(lobby)
    await harness.dave.slash("strife", subcommand="lobby leave")
    lobby = _refresh(harness, lobby)
    assert harness.dave.mention not in text(lobby)
    revoke_choices = await harness.alice.autocomplete(
        "strife", focused="user", subcommand="lobby revoke-approval"
    )
    assert revoke_choices
    await harness.alice.slash(
        "strife", subcommand="lobby revoke-approval", user=str(harness.dave.id)
    )

    await harness.eve.click(_refresh(harness, lobby), source="join")
    pending = await harness.alice.autocomplete(
        "strife", focused="user", subcommand="lobby approve"
    )
    assert pending
    await harness.alice.slash(
        "strife", subcommand="lobby approve", user=str(harness.eve.id)
    )
    lobby = _refresh(harness, lobby)
    assert harness.eve.mention in text(lobby) or harness.eve.name in text(lobby)

    creators = await harness.bob.autocomplete(
        "strife", focused="creator", subcommand="lobby join"
    )
    assert creators
    keys = await harness.alice.autocomplete(
        "strife", focused="key", subcommand="lobby option"
    )
    assert keys
    vals = await harness.alice.autocomplete(
        "strife",
        focused="value",
        subcommand="lobby option",
        key="first_move",
        value="c",
    )
    assert vals

    await harness.eve.slash("strife", subcommand="lobby leave")
    ended = await harness.alice.slash("strife", subcommand="lobby end")
    _assert_shows(harness, _blob(harness.alice, ended), "lobby.closed")
    assert harness.discord.get_message(int(lobby["id"])) is None

    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    in_game = await harness.alice.slash("strife", subcommand="lobby leave")
    _assert_shows(harness, _blob(harness.alice, in_game), "errors.in_game_use_forfeit")
    forfeited = await harness.alice.slash(
        "strife", subcommand="forfeit", channel=thread.id
    )
    _assert_shows(harness, _blob(harness.alice, forfeited), "match.forfeited")
    assert any(
        b.source == "catalog"
        for m in harness.alice.ephemerals()[-3:]
        for b in buttons(m)
    )
    again = await harness.alice.slash("strife", subcommand="forfeit", channel=thread.id)
    _assert_shows(harness, _blob(harness.alice, again), "errors.not_in_game")


async def test_int_range_modal_valid_invalid_and_out_of_range(
    harness: BotHarness,
) -> None:
    await harness.alice.slash("play", game="chess", channel=harness.games_channel_id)
    lobby = find_message(
        harness.discord.messages_in(harness.games_channel_id),
        button_label="Join",
    )
    view = await _open_settings_ephemeral(harness.alice, lobby)
    rules_label = harness.t("lobby.settings_tab_rules")
    rules = next(
        (
            b
            for b in buttons(view)
            if b.source == "tab" and (b.label or "") == rules_label
        ),
        None,
    )
    assert rules is not None and not rules.disabled
    clicked = await harness.alice.click(view, custom_id=rules.custom_id)
    view = _shown(harness.alice, clicked)
    assert any(b.source == "opt_modal" for b in buttons(view)), [
        b.source for b in buttons(view)
    ]
    opened = await harness.alice.click(view, source="opt_modal")
    assert opened.modal
    invalid = await harness.alice.submit_modal(
        opened, **_modal_fields(opened.modal, "nope")
    )
    _assert_shows(harness, _blob(harness.alice, invalid), "lobby.invalid_int_option")

    opened = await harness.alice.click(_refresh(harness, view), source="opt_modal")
    oob = await harness.alice.submit_modal(
        opened, **_modal_fields(opened.modal, "9999")
    )
    _assert_shows(harness, _blob(harness.alice, oob), "lobby.int_option_out_of_range")

    opened = await harness.alice.click(_refresh(harness, view), source="opt_modal")
    await harness.alice.submit_modal(opened, **_modal_fields(opened.modal, "5"))
    lobby = _refresh(harness, lobby)
    assert "5" in text(lobby)


# ---------------------------------------------------------------------------
# User-error presentation via real actions
# ---------------------------------------------------------------------------


async def test_user_error_codes_from_play_lobby_and_match_actions(
    harness: BotHarness,
) -> None:
    unknown = await harness.alice.slash("play", game="not-a-game")
    blob = _blob(harness.alice, unknown)
    _assert_shows(harness, blob, "errors.unknown_game")
    assert unknown.ephemeral
    assert any(
        b.source == "catalog"
        for m in harness.alice.ephemerals()[-2:]
        for b in buttons(m)
    )

    disabled = await harness.alice.slash("play", game="test")
    _assert_shows(harness, _blob(harness.alice, disabled), "errors.game_disabled")

    await harness.carol.slash("play", game="mafia")
    mafia = find_message(
        harness.discord.messages_in(harness.games_channel_id),
        button_label="Join",
    )
    await harness.bob.click(mafia, source="join")
    guest_ready = await harness.bob.slash("strife", subcommand="lobby ready")
    _assert_shows(harness, _blob(harness.bob, guest_ready), "errors.need_players")
    assert not any(
        b.source == "settings"
        for m in harness.bob.ephemerals()[-3:]
        for b in buttons(m)
    )
    await harness.carol.slash("strife", subcommand="lobby end")

    await harness.alice.slash("play", game="tictactoe")
    lobby = find_message(
        harness.discord.messages_in(harness.games_channel_id),
        button_label="Join",
    )
    busy = await harness.alice.slash("play", game="chess")
    _assert_shows(harness, _blob(harness.alice, busy), "errors.already_in_session")

    too_few = await harness.alice.slash("strife", subcommand="lobby ready")
    _assert_shows(harness, _blob(harness.alice, too_few), "errors.need_players")
    assert any(
        b.source == "settings"
        for m in harness.alice.ephemerals()[-3:]
        for b in buttons(m)
    )

    await harness.bob.click(lobby, source="join")
    unknown_opt = await harness.alice.slash(
        "strife", subcommand="lobby option", key="nope", value="1"
    )
    _assert_shows(harness, _blob(harness.alice, unknown_opt), "lobby.unknown_option")
    bad_val = await harness.alice.slash(
        "strife",
        subcommand="lobby option",
        key="first_move",
        value="purple",
    )
    _assert_shows(harness, _blob(harness.alice, bad_val), "lobby.invalid_option_value")

    creator_only = await harness.bob.slash(
        "strife", subcommand="lobby option", key="first_move", value="creator"
    )
    _assert_shows(harness, _blob(harness.bob, creator_only), "lobby.creator_only")

    await harness.bob.click(_refresh(harness, lobby), source="leave")
    await harness.alice.slash("strife", subcommand="lobby privacy", private=True)
    lobby = _refresh(harness, lobby)
    sent = await harness.carol.click(lobby, source="join")
    _assert_shows(
        harness,
        _blob(harness.carol, sent),
        "lobby.request_sent",
        creator=harness.alice.mention,
    )
    again = await harness.carol.click(_refresh(harness, lobby), source="join")
    _assert_shows(harness, _blob(harness.carol, again), "errors.request_pending")

    deny_users = await harness.alice.autocomplete(
        "strife", focused="user", subcommand="lobby deny"
    )
    assert deny_users
    await harness.alice.slash(
        "strife", subcommand="lobby deny", user=str(harness.carol.id)
    )
    denied = await harness.carol.click(_refresh(harness, lobby), source="join")
    _assert_shows(harness, _blob(harness.carol, denied), "errors.request_denied")

    thread_play = await start_match(
        harness, "tictactoe", creator=harness.dave, joiners=[harness.eve]
    )
    from_thread = await harness.carol.slash(
        "play", game="chess", channel=thread_play.id
    )
    _assert_shows(
        harness, _blob(harness.carol, from_thread), "errors.need_text_channel"
    )

    missing = await harness.alice.slash("strife", subcommand="replay", match="!!!!!!")
    _assert_shows(harness, _blob(harness.alice, missing), "common.match_not_found")
    assert any(
        b.source == "profile"
        for m in harness.alice.ephemerals()[-3:]
        for b in buttons(m)
    )

    board = _board_ttt(harness, thread_play.id)
    spec = await harness.alice.click(
        board, custom_id=tile_button(board, 0, 0).custom_id
    )
    _assert_shows(harness, _blob(harness.alice, spec), "errors.not_a_player")

    busy_game = await harness.dave.slash("play", game="chess")
    _assert_shows(harness, _blob(harness.dave, busy_game), "errors.already_in_session")
    assert any(
        b.source == "forfeit"
        for m in harness.dave.ephemerals()[-3:]
        for b in buttons(m)
    )


# ---------------------------------------------------------------------------
# Rematch edge cases
# ---------------------------------------------------------------------------


async def test_rematch_with_bot_launches_lobby_including_bot(
    harness: BotHarness,
) -> None:
    thread = await start_match(harness, "tictactoe", creator=harness.alice, bots=1)
    await play_until_finished(
        harness,
        thread_id=thread.id,
        humans=[harness.alice],
        rng=random.Random(0),
        budget_seconds=20,
        max_steps=80,
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    assert row["status"] in {"completed", "abandoned"}
    rematch = await _wait_live_rematch(harness)
    before = {int(m["id"]) for m in _ready_lobbies(harness)}
    await harness.alice.click(rematch, source="vote")
    await harness.wait_for(
        lambda: any(int(m["id"]) not in before for m in _ready_lobbies(harness)),
        message="bot rematch never posted a lobby",
    )
    new_lobby = next(m for m in _ready_lobbies(harness) if int(m["id"]) not in before)
    blob = text(new_lobby)
    assert "Bot-" in blob
    assert harness.alice.mention in blob or harness.alice.name in blob


async def test_rematch_ineligible_busy_left_guild_expiry_and_restart(
    harness: BotHarness, monkeypatch
) -> None:
    match = await _play_ttt(harness)
    rematch = await _wait_live_rematch(harness)
    spectator = await harness.eve.click(rematch, source="vote")
    _assert_shows(harness, _blob(harness.eve, spectator), "errors.rematch_not_eligible")

    await harness.bob.click(_refresh(harness, rematch), source="vote")
    rematch = _refresh(harness, rematch)
    label = _button(rematch, source="vote").label or ""
    assert "1/" in label

    seen = {int(rematch["id"])}
    _leave_guild(harness, harness.bob.id)
    left = await harness.alice.click(rematch, source="vote")
    _assert_shows(harness, _blob(harness.alice, left), "errors.rematch_unavailable")

    match2 = await _play_ttt(harness, creator=harness.alice, joiner=harness.carol)
    rematch = await _wait_live_rematch(harness, exclude_ids=seen)
    seen.add(int(rematch["id"]))
    await harness.carol.click(rematch, source="vote")
    await harness.alice.slash("play", game="connect_four")
    find_message(
        harness.discord.messages_in(harness.games_channel_id),
        button_label="Join",
    )
    rematch = _refresh(harness, rematch)
    self_busy = await harness.alice.click(rematch, source="vote")
    _assert_shows(harness, _blob(harness.alice, self_busy), "errors.already_in_session")
    busy = await harness.carol.click(_refresh(harness, rematch), source="vote")
    _assert_shows(
        harness,
        _blob(harness.carol, busy),
        "errors.rematch_member_busy",
        player=harness.alice.mention,
    )
    await harness.alice.slash("strife", subcommand="lobby end")

    match3 = await _play_ttt(harness, creator=harness.dave, joiner=harness.eve)
    rematch = await _wait_live_rematch(harness, exclude_ids=seen)
    seen.add(int(rematch["id"]))
    # Fake the rematch clock: production hardcodes a 120s window
    # (strife/lifecycle/rematch.py). Pause expire_stale so the vote path
    # observes the elapsed window instead of racing the lifecycle tick.
    import strife.lifecycle.rematch as remod

    async def _hold_stale(_self=None) -> None:
        return None

    original_expire = harness.bot.lifecycle.rematch.expire_stale
    monkeypatch.setattr(harness.bot.lifecycle.rematch, "expire_stale", _hold_stale)
    real_mono = remod.time.monotonic
    monkeypatch.setattr(remod.time, "monotonic", lambda: real_mono() + 1000)
    expired = await harness.dave.click(_refresh(harness, rematch), source="vote")
    _assert_shows(harness, _blob(harness.dave, expired), "errors.rematch_expired")

    monkeypatch.setattr(remod.time, "monotonic", real_mono)
    monkeypatch.setattr(harness.bot.lifecycle.rematch, "expire_stale", original_expire)

    match4 = await _play_ttt(harness, creator=harness.alice, joiner=harness.carol)
    rematch = await _wait_live_rematch(harness, exclude_ids=seen)
    rematch_id = int(rematch["id"])
    seen.add(rematch_id)
    monkeypatch.setattr(remod.time, "monotonic", lambda: real_mono() + 1000)
    await harness.wait_for(
        lambda: (
            (msg := harness.discord.get_message(rematch_id)) is not None
            and _button(msg, source="vote").disabled
        ),
        message="lifecycle tick never disabled the expired rematch",
    )

    monkeypatch.setattr(remod.time, "monotonic", real_mono)

    match5 = await _play_ttt(harness, creator=harness.alice, joiner=harness.carol)
    rematch = await _wait_live_rematch(harness, exclude_ids=seen)
    rematch_id = int(rematch["id"])
    await harness.restart()
    restarted = harness.discord.get_message(rematch_id)
    assert restarted is not None
    vote = next(b for b in buttons(restarted) if b.source == "vote")
    assert vote.disabled
    assert harness.t("match.rematch_restarting") in (vote.label or "")

    # Silence unused match vars for linters that flag "assigned but unused".
    assert match["status"] == "completed"
    assert match2["status"] == "completed"
    assert match3["status"] == "completed"
    assert match4["status"] == "completed"
    assert match5["status"] == "completed"
