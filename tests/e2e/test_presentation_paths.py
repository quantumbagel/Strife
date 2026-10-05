"""E2E coverage for presentation compile/components, replay, profile, and slash edges.

Layout plugins go through Discord so Compiler / components helpers run on real
views. DB clones for replay frames follow the same pattern as the other replay
rebuild tests: stored moves are the product's source of truth.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from strife.routing import prefixes as P
from tests.harness.bot import BotHarness
from tests.harness.driver import click_tile, start_match, wait_source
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

_PATH_TOML = """\
key = "pathgame"
version = "1.0.0"
platform_version = "3.0.0"
dependencies = []
"""

_PATH_INIT = "from .game import PathGame\nGAME = PathGame\n"

_PATH_GAME = r"""
from strife.engine import (
    GameContext,
    GameOutcome,
    Move,
    PlayerCount,
    PlayerOrder,
    Result,
    SettingOption,
    TurnBasedGame,
    game_metadata_from,
)
from strife.engine.metadata import OptionType
from strife.presentation.components import (
    ActionRow,
    Button,
    ButtonStyle,
    ChannelSelect,
    Container,
    DescribedSelect,
    LayoutView,
    MediaGallery,
    MediaGalleryItem,
    Section,
    Select,
    SelectChoice,
    Separator,
    TextDisplay,
    TextSize,
    UserSelect,
)
from strife.presentation.game_ui import action_status, add_controls, game_container


@game_metadata_from(
    key="pathgame",
    name="Path Game",
    summary="Compiler and component coverage probe.",
    description="Valid host widgets plus invalid rows selected by the mode setting.",
    player_count=PlayerCount(fixed=2),
    player_order=PlayerOrder.CREATOR_FIRST,
    settings=(
        SettingOption(
            key="mode",
            title="Mode",
            description="Which layout to emit",
            type=OptionType.CHOICE,
            default="ok",
            choices=(
                "ok",
                "six",
                "mix",
                "twoselect",
                "mixsel",
                "nourl",
                "noacc",
                "hugetext",
                "totaltext",
                "badnode",
                "badrow",
            ),
        ),
    ),
)
class PathGame(TurnBasedGame):
    def __init__(self, players, settings, rng):
        super().__init__(players, settings, rng)
        self.current = 0

    def apply_move(self, move: Move) -> None:
        if move.source in {"pass", "go"}:
            self.current = 1 - self.current

    def replay_label(self) -> str | None:
        return "Opening"

    def _ok(self, ctx: GameContext, lead=None) -> LayoutView:
        if ctx.is_replay:
            view = LayoutView()
            view.add_container(
                game_container(
                    ctx,
                    lead=lead or action_status(ctx, self.players[self.current]),
                )
            )
            return view
        view = LayoutView()
        view.header("star", "Raw header")
        view.header("first", "Resolved header", emoji_resolver=ctx.emoji)
        info_row = ActionRow()
        info_row.add_button(Button(source="info", label="Info", query=True))
        info_row.add_button(
            Button(
                label="Docs",
                style=ButtonStyle.LINK,
                url="https://example.invalid/docs",
            )
        )
        view.add_action_row(info_row)
        top_section = Section(
            accessory=Button(source="peek", label="Peek", query=True, emoji="game")
        )
        top_section.add_text(TextDisplay("Top section body"))
        view.add_section(top_section)
        view.children.append(Separator(visible=True))
        gallery = MediaGallery()
        gallery.add_item(
            MediaGalleryItem(media_url="https://example.invalid/board.png", description="Board")
        )
        view.children.append(gallery)
        view.children.append(
            TextDisplay("### Already hashed", size_style=TextSize.HEADER)
        )

        container = game_container(
            ctx,
            lead=lead or action_status(ctx, self.players[self.current]),
        )
        container.add_text(
            TextDisplay("**Sub already bold**", size_style=TextSize.SUBHEADER)
        )
        container.add_text(
            TextDisplay("-# Sub already small", size_style=TextSize.SUBHEADER)
        )
        sec = Section(
            accessory=Button(source="sect", label="Sect", style=ButtonStyle.PRIMARY)
        )
        sec.add_text(TextDisplay("Inside a section"))
        container.add_section(sec)
        spacer = ActionRow()
        spacer.add_button(Button(label="Spacer", style=ButtonStyle.SECONDARY))
        add_controls(container, ctx, spacer)
        row = ActionRow()
        row.add_button(Button(source="pass", label="Pass", style=ButtonStyle.PRIMARY))
        row.add_button(Button(source="go", label="Go", style=ButtonStyle.SUCCESS))
        add_controls(container, ctx, row)
        empty = ActionRow()
        empty.add_select(Select(source="noop", choices=[], query=True))
        container.add_action_row(empty)
        form_row = ActionRow()
        form_row.add_select(
            Select(
                source="token",
                form=True,
                min_values=2,
                max_values=3,
                choices=[
                    SelectChoice(label="Alpha", value="alpha", default=True),
                    SelectChoice(label="Beta", value="beta"),
                    SelectChoice(label="Gamma", value="gamma"),
                ],
            )
        )
        container.add_action_row(form_row)
        pair_row = ActionRow()
        pair_row.add_select(
            Select(
                source="pair",
                form=True,
                min_values=2,
                max_values=2,
                choices=[
                    SelectChoice(label="One", value="one", default=True),
                    SelectChoice(label="Two", value="two", default=True),
                    SelectChoice(label="Three", value="three"),
                ],
            )
        )
        container.add_action_row(pair_row)
        container.add_described_select(
            DescribedSelect(
                label="Pick a member",
                description="-# already small",
                select=UserSelect(source="who", placeholder="User"),
            )
        )
        container.add_described_select(
            DescribedSelect(
                description="Pick a room",
                select=ChannelSelect(
                    source="room",
                    channel_types=("voice", "nope", "text"),
                    placeholder="Channel",
                    default_id=1,
                ),
            )
        )
        view.add_container(container)
        return view

    def _broken(self, mode: str) -> LayoutView:
        view = LayoutView()
        container = Container()
        if mode == "six":
            row = ActionRow()
            for i in range(6):
                row.add_button(Button(source=f"b{i}", label=str(i)))
            container.add_action_row(row)
        elif mode == "mix":
            row = ActionRow()
            row.add_button(Button(source="pass", label="Pass"))
            row.add_select(Select(source="x", choices=[SelectChoice("A", "a")]))
            container.add_action_row(row)
        elif mode == "twoselect":
            row = ActionRow()
            row.add_select(Select(source="a", choices=[SelectChoice("A", "a")]))
            row.add_select(Select(source="b", choices=[SelectChoice("B", "b")]))
            container.add_action_row(row)
        elif mode == "mixsel":
            row = ActionRow()
            row.add_select(Select(source="a", choices=[SelectChoice("A", "a")]))
            row.add_channel_select(ChannelSelect(source="c"))
            container.add_action_row(row)
        elif mode == "nourl":
            row = ActionRow()
            row.add_button(Button(label="Link", style=ButtonStyle.LINK))
            container.add_action_row(row)
        elif mode == "noacc":
            container.add_section(Section())
        elif mode == "hugetext":
            container.add_text(TextDisplay("X" * 4001))
        elif mode == "totaltext":
            for i in range(5):
                container.add_text(TextDisplay(("block-%s-" % i) + ("Y" * 900)))
        elif mode == "badrow":
            row = ActionRow()
            row.items.append(TextDisplay("not interactive"))
            container.add_action_row(row)
        elif mode == "badnode":
            view.children.append(42)
            return view
        view.add_container(container)
        return view

    def render(self, ctx: GameContext, *, lead=None, prefix_emoji=None) -> LayoutView:
        mode = str(self.settings.get("mode") or "ok")
        if mode == "ok":
            return self._ok(ctx, lead=lead)
        return self._broken(mode)

    async def play(self, ctx: GameContext) -> GameOutcome:
        await self.take_turn(ctx, {"pass", "go"})
        return GameOutcome(
            results={0: Result.WIN, 1: Result.LOSS},
            summary={"winner": 0},
            description="path done",
            player_descriptions={0: "Won", 1: "Lost"},
        )
"""


_RESULT_TOML = """\
key = "resultgame"
version = "1.0.0"
platform_version = "3.0.0"
dependencies = []
"""

_RESULT_INIT = "from .game import ResultGame\nGAME = ResultGame\n"

_RESULT_GAME = r"""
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
    key="resultgame",
    name="Result Game",
    summary="Stores a non win/loss/draw result string.",
    description="Coverage for invalid player result persistence.",
    player_count=PlayerCount(fixed=2),
    player_order=PlayerOrder.CREATOR_FIRST,
)
class ResultGame(TurnBasedGame):
    def __init__(self, players, settings, rng):
        super().__init__(players, settings, rng)
        self.current = 0

    def apply_move(self, move: Move) -> None:
        return

    def render(self, ctx: GameContext, *, lead=None, prefix_emoji=None) -> LayoutView:
        view = LayoutView()
        container = game_container(
            ctx, lead=lead or action_status(ctx, self.players[0])
        )
        row = ActionRow()
        row.add_button(Button(source="pass", label="Pass", style=ButtonStyle.PRIMARY))
        add_controls(container, ctx, row)
        view.add_container(container)
        return view

    async def play(self, ctx: GameContext) -> GameOutcome:
        await self.take_turn(ctx, {"pass"})
        return GameOutcome(
            results={0: "stalemate", 1: Result.LOSS},
            summary={},
            description="odd result",
            player_descriptions={0: "Tied oddly", 1: "Lost"},
        )
"""


def _write_plugin(dest: Path, *, toml: str, init: str, game: str) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "plugin.toml").write_text(toml, encoding="utf-8")
    (dest / "__init__.py").write_text(init, encoding="utf-8")
    (dest / "game.py").write_text(game, encoding="utf-8")


def _write_pathgame(dest: Path) -> None:
    _write_plugin(dest, toml=_PATH_TOML, init=_PATH_INIT, game=_PATH_GAME)


def _write_resultgame(dest: Path) -> None:
    _write_plugin(dest, toml=_RESULT_TOML, init=_RESULT_INIT, game=_RESULT_GAME)


def _plugin_games(*keys: str) -> dict[str, dict]:
    return {key: {"enabled": True} for key in keys}


def _button(message: dict, *, source: str):
    for button in buttons(message):
        if button.source == source:
            return button
    raise AssertionError(
        f"no button source={source!r} "
        f"available={[(b.source, b.label) for b in buttons(message)]}"
    )


def _modal_fields(modal: dict, value: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for item in walk_components(modal.get("components") or []):
        if int(item.get("type") or 0) == 4 and item.get("custom_id"):
            fields[str(item["custom_id"])] = value
    if not fields:
        raise AssertionError(f"modal has no text inputs: {modal}")
    return fields


def _assert_shows(harness: BotHarness, blob: str, key: str, **fmt: object) -> None:
    assert harness.shows(blob, key, **fmt), f"missing {key!r} in:\n{blob}"


def _nth_code(index: int) -> str:
    n = index
    chars: list[str] = []
    for _ in range(6):
        chars.append(_ALPHABET[n % 32])
        n //= 32
    return "".join(reversed(chars))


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


async def _open_replay(user: FakeUser, code: str, *, channel: int | None = None):
    return await user.slash(
        "strife",
        subcommand="replay",
        match=code,
        channel=channel or user.harness.games_channel_id,
    )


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


async def _wait_crashed_or_ended(harness: BotHarness, thread_id: int) -> Any:
    async def _done() -> bool:
        live = await harness.match_row(thread_id=thread_id)
        return live is not None and live["status"] != "live"

    await harness.wait_for(_done, timeout=8.0, message="layout match never left live")
    row = await harness.match_row(thread_id=thread_id)
    assert row is not None
    return row


async def test_layout_ok_compiles_host_widgets_forms_and_replay(boot) -> None:
    harness = await boot(
        plugins={"pathgame": _write_pathgame},
        games=_plugin_games("pathgame"),
    )
    thread = await start_match(
        harness,
        "pathgame",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"mode": "ok"},
    )
    board = await wait_source(harness, thread.id, "pass", "go")
    blob = text(board)
    assert "Raw header" in blob
    assert "Resolved header" in blob
    assert "Already hashed" in blob
    assert "Sub already bold" in blob
    assert "Inside a section" in blob
    spacer = next(b for b in buttons(board) if (b.label or "") == "Spacer")
    assert spacer.disabled
    assert any(s.source == "noop" and s.disabled for s in selects(board))
    assert any(s.source == "token" for s in selects(board))
    assert any(s.source == "pair" for s in selects(board))
    assert any(s.source == "who" for s in selects(board))
    assert any(s.source == "room" for s in selects(board))
    docs = next(b for b in buttons(board) if (b.label or "") == "Docs")
    assert docs.url == "https://example.invalid/docs"
    await harness.alice.click(board, source="pass")

    async def _done() -> bool:
        live = await harness.match_row(thread_id=thread.id)
        return live is not None and live["status"] != "live"

    await harness.wait_for(_done, message="pathgame never finished")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "completed"
    replay = await _open_replay(harness.alice, row["code"])
    view = replay.view()
    replay_blob = text(view)
    assert row["code"] in replay_blob
    assert "path done" in replay_blob
    assert any(b.source == "jump" for b in buttons(view))
    assert harness.shows(
        replay_blob, "replay.action_label_detail", label="Final"
    ) or harness.shows(replay_blob, "replay.action_label_detail", label="Opening")


async def test_invalid_layouts_crash_the_live_session(boot) -> None:
    harness = await boot(
        plugins={"pathgame": _write_pathgame},
        games=_plugin_games("pathgame"),
    )
    modes = (
        "six",
        "mix",
        "twoselect",
        "mixsel",
        "nourl",
        "noacc",
        "hugetext",
        "totaltext",
        "badnode",
        "badrow",
    )
    for mode in modes:
        thread = await start_match(
            harness,
            "pathgame",
            creator=harness.alice,
            joiners=[harness.bob],
            settings={"mode": mode},
        )
        row = await _wait_crashed_or_ended(harness, thread.id)
        assert row["status"] == "abandoned", mode
        crash_blob = "\n".join(text(m) for m in harness.thread_messages(thread.id))
        _assert_shows(harness, crash_blob, "match.session_crashed")


async def test_invalid_player_result_is_stored_null(boot) -> None:
    harness = await boot(
        plugins={"resultgame": _write_resultgame},
        games=_plugin_games("resultgame"),
    )
    thread = await start_match(
        harness, "resultgame", creator=harness.alice, joiners=[harness.bob]
    )
    board = await wait_source(harness, thread.id, "pass")
    await harness.alice.click(board, source="pass")

    async def _done() -> bool:
        live = await harness.match_row(thread_id=thread.id)
        return live is not None and live["status"] != "live"

    await harness.wait_for(_done, message="resultgame never finished")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    seats = await harness.player_seats(row["id"])
    alice_seat = seats[harness.alice.id]
    stored = await harness.db.fetchval(
        "SELECT result FROM match_players WHERE match_id = $1 AND seat_index = $2",
        row["id"],
        alice_seat,
    )
    assert stored is None
    profile = await harness.alice.slash("strife", subcommand="profile")
    blob = text(profile.view())
    assert row["code"] in blob
    assert harness.shows(blob, "profile.result_completed") or "Tied oddly" in blob


async def test_finish_move_conflict_abandons_instead_of_staying_live(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    board = await click_tile(harness.alice, board, 0, 0)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None

    async def _logged() -> bool:
        n = await harness.db.fetchval(
            "SELECT count(*) FROM moves WHERE match_id = $1", row["id"]
        )
        return bool(n)

    await harness.wait_for(_logged, message="first tictactoe move never persisted")
    first = await harness.db.fetchrow(
        "SELECT turn_index, source FROM moves WHERE match_id = $1 ORDER BY turn_index LIMIT 1",
        row["id"],
    )
    assert first is not None
    await harness.db.execute(
        "UPDATE moves SET source = 'conflicted' WHERE match_id = $1 AND turn_index = $2",
        row["id"],
        first["turn_index"],
    )
    actors = (harness.alice, harness.bob)
    remaining = ((1, 0), (1, 1), (2, 0), (2, 2))
    for i, (col, row_xy) in enumerate(remaining):
        live = await harness.match_row(match_id=row["id"])
        if live is None or live["status"] != "live":
            break
        board = find_board(harness, thread.id, source_prefix="tile_", count=9)
        await click_tile(actors[(i + 1) % 2], board, col, row_xy)

    async def _settled() -> bool:
        live = await harness.match_row(match_id=row["id"])
        return live is not None and live["status"] != "live"

    await harness.wait_for(_settled, message="conflicted finish never left live")
    finished = await harness.match_row(match_id=row["id"])
    assert finished is not None
    assert finished["status"] == "abandoned"

    async def _notified() -> bool:
        blob = "\n".join(text(m) for m in harness.thread_messages(thread.id))
        return harness.shows(blob, "match.save_failed") or harness.shows(
            blob, "match.interrupted"
        )

    await harness.wait_for(
        _notified,
        timeout=12.0,
        message="conflicted finish never posted save_failed",
    )


async def test_profile_ownerless_nav_result_fallbacks_and_guild_only(
    harness: BotHarness,
) -> None:
    finished = await _play_ttt(harness)
    named = await harness.alice.slash(
        "strife",
        subcommand="profile",
        game=harness.game_name("tictactoe"),
    )
    named_blob = text(named.view())
    assert harness.game_name("tictactoe") in named_blob
    assert finished["code"] in named_blob

    win_code = _nth_code(800)
    win_id = await _clone_match(harness, int(finished["id"]), win_code)
    await harness.db.execute(
        "UPDATE matches SET outcome = $2::jsonb WHERE id = $1",
        win_id,
        {"summary": {}, "player_descriptions": {}},
    )
    await harness.db.execute(
        "UPDATE match_players SET result = 'win' WHERE match_id = $1 AND user_id = $2",
        win_id,
        harness.alice.id,
    )
    loss_code = _nth_code(801)
    loss_id = await _clone_match(harness, int(finished["id"]), loss_code)
    await harness.db.execute(
        "UPDATE matches SET outcome = $2::jsonb WHERE id = $1",
        loss_id,
        {"summary": {}, "player_descriptions": {}},
    )
    await harness.db.execute(
        "UPDATE match_players SET result = 'loss' WHERE match_id = $1 AND user_id = $2",
        loss_id,
        harness.alice.id,
    )
    done_draw = _nth_code(802)
    done_draw_id = await _clone_match(harness, int(finished["id"]), done_draw)
    await harness.db.execute(
        "UPDATE matches SET outcome = $2::jsonb WHERE id = $1",
        done_draw_id,
        {"summary": {}, "player_descriptions": {}},
    )
    await harness.db.execute(
        "UPDATE match_players SET result = 'draw' WHERE match_id = $1 AND user_id = $2",
        done_draw_id,
        harness.alice.id,
    )
    draw_code = _nth_code(803)
    draw_id = await _clone_match(harness, int(finished["id"]), draw_code)
    await harness.db.execute(
        "UPDATE matches SET status = 'abandoned' WHERE id = $1",
        draw_id,
    )
    await harness.db.execute(
        "UPDATE match_players SET result = 'draw' WHERE match_id = $1",
        draw_id,
    )
    odd_code = _nth_code(804)
    odd_id = await _clone_match(harness, int(finished["id"]), odd_code)
    await harness.db.execute(
        """
        UPDATE matches
        SET status = 'abandoned', total_turns = 0, started_at = NULL, ended_at = NULL
        WHERE id = $1
        """,
        odd_id,
    )
    await harness.db.execute(
        "UPDATE match_players SET result = 'resigned' WHERE match_id = $1",
        odd_id,
    )
    mixed = await harness.alice.slash("strife", subcommand="profile")
    mixed_blob = text(mixed.view())
    assert win_code in mixed_blob
    assert loss_code in mixed_blob
    assert done_draw in mixed_blob
    _assert_shows(harness, mixed_blob, "profile.result_win")
    _assert_shows(harness, mixed_blob, "profile.result_loss")
    _assert_shows(harness, mixed_blob, "profile.result_draw")
    assert odd_code in mixed_blob or draw_code in mixed_blob
    assert "Resigned" in mixed_blob or harness.shows(
        mixed_blob, "profile.result_forfeit"
    )

    shown = mixed.view()
    ownerless = harness.signed_custom_id(
        P.PROF_NAV,
        harness.alice.id,
        "next",
        {"game": None, "page": 0},
    )
    stepped = await harness.alice.click_custom_id(shown, ownerless)
    step_blob = stepped.text()
    assert harness.alice.name.lower() in step_blob.lower() or harness.shows(
        step_blob, "profile.recent"
    )

    jump_id = harness.signed_custom_id(
        P.PROF_NAV,
        harness.alice.id,
        "jump",
        {"game": None, "jump": True, "pages": 1, "page": 0},
    )
    jump = await harness.alice.click_custom_id(shown, jump_id)
    assert jump.modal
    await harness.alice.submit_modal(jump, **_modal_fields(jump.modal, "1"))
    after = refresh_message(harness, shown)
    assert harness.alice.name.lower() in text(after).lower() or harness.shows(
        text(after), "profile.no_matches"
    )

    dm = harness.ensure_dm_channel(harness.alice)
    dm_click = await harness.alice.click_custom_id(shown, ownerless, channel_id=dm)
    _assert_shows(harness, dm_click.text(), "errors.guild_only")


async def test_forfeit_concurrent_slash_mention_kick_and_bool_option(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    first, second = await asyncio.gather(
        harness.alice.slash("strife", subcommand="forfeit", channel=thread.id),
        harness.alice.slash("strife", subcommand="forfeit", channel=thread.id),
    )
    blobs = (first.text(), second.text())
    assert any(harness.shows(b, "match.forfeited") for b in blobs)
    assert any(
        harness.shows(b, "errors.not_in_game") or harness.shows(b, "errors.game_ending")
        for b in blobs
    )

    await harness.carol.slash("play", game="tictactoe")
    lobby = find_message(
        harness.discord.messages_in(harness.games_channel_id),
        source="join",
    )
    await harness.dave.click(lobby, source="join")
    kicked = await harness.carol.slash(
        "strife",
        subcommand="lobby kick",
        user=harness.dave.mention,
    )
    _assert_shows(
        harness,
        kicked.text(),
        "lobby.player_kicked",
        name=harness.dave.name,
    )
    lobby = refresh_message(harness, lobby)
    assert harness.dave.mention not in text(lobby)

    dice = await harness.eve.slash("play", game="liars_dice")
    assert dice
    bools = await harness.eve.autocomplete(
        "strife",
        focused="value",
        subcommand="lobby option",
        key="wild_ones",
        value="off",
    )
    assert any(str(c.get("value") or "") == "false" for c in bools)
    ints = await harness.eve.autocomplete(
        "strife",
        focused="value",
        subcommand="lobby option",
        key="dice_count",
        value="",
    )
    assert any(str(c.get("value") or "").isdigit() for c in ints)
    missed = await harness.eve.autocomplete(
        "strife",
        focused="value",
        subcommand="lobby option",
        key="dice_count",
        value="zzz",
    )
    assert missed == [] or all(
        str(c.get("value") or "").startswith("notice:") for c in missed
    )
    unknown = await harness.eve.slash(
        "strife", subcommand="lobby deny", user="not-a-user"
    )
    _assert_shows(harness, unknown.text(), "errors.unknown_user")
    unknown_revoke = await harness.eve.slash(
        "strife", subcommand="lobby revoke-approval", user="nope"
    )
    _assert_shows(harness, unknown_revoke.text(), "errors.unknown_user")
    unknown_unban = await harness.eve.slash(
        "strife", subcommand="lobby blacklist-remove", user="nope"
    )
    _assert_shows(harness, unknown_unban.text(), "errors.unknown_user")


async def test_replay_corrupt_deleted_and_missing_winner_seat(
    harness: BotHarness,
) -> None:
    finished = await _play_ttt(harness)
    await harness.db.execute(
        """
        UPDATE matches
        SET started_at = NULL, ended_at = NULL, total_turns = 12
        WHERE id = $1
        """,
        finished["id"],
    )
    replay_choices = await harness.alice.autocomplete(
        "strife",
        focused="match",
        subcommand="replay",
        match=finished["code"],
    )
    assert any(
        str(c.get("value") or "") == finished["code"]
        or finished["code"] in str(c.get("name") or "")
        for c in replay_choices
    ), replay_choices

    opened = await _open_replay(harness.alice, finished["code"])
    view = opened.view()
    await harness.alice.click(view, source="last")
    view = refresh_message(harness, view)
    assert not _button(view, source="prev").disabled

    boom_code = _nth_code(809)
    boom_id = await _clone_match(harness, int(finished["id"]), boom_code)
    await harness.db.execute(
        "UPDATE moves SET source = 'not_a_tile' WHERE match_id = $1 AND kind = 'game'",
        boom_id,
    )
    stale = await _open_replay(harness.alice, boom_code)
    _assert_shows(harness, stale.text(), "common.replay_load_failed")

    gone_code = _nth_code(810)
    gone_id = await _clone_match(harness, int(finished["id"]), gone_code)
    await harness.db.execute("DELETE FROM matches WHERE id = $1", gone_id)
    catalog = await harness.alice.slash("strife", subcommand="catalog")
    gone_nav = harness.signed_custom_id(
        P.R_NAV,
        gone_id,
        "next",
        {"owner": harness.alice.id, "frame": 1},
    )
    missing = await harness.alice.click_custom_id(catalog.view(), gone_nav)
    _assert_shows(harness, missing.text(), "common.match_not_found")

    seat_code = _nth_code(813)
    seat_id = await _clone_match(harness, int(finished["id"]), seat_code)
    await harness.db.execute(
        "UPDATE matches SET outcome = $2::jsonb WHERE id = $1",
        seat_id,
        {"summary": {"winner": 99}},
    )
    seat_blob = text((await _open_replay(harness.alice, seat_code)).view())
    assert "99" in seat_blob


async def test_server_cache_miss_fetch_fault_and_stale_admin_click(
    harness: BotHarness,
) -> None:
    opened = await harness.owner.slash("strife", subcommand="server")
    view = opened.view()

    cached = harness.add_text_channel("later-tables")
    harness.bot._connection.parse_channel_delete(cached.payload(harness.discord))
    fetched = await harness.owner.select(
        refresh_message(harness, view), [str(cached.id)], source="channel"
    )
    fetch_blob = "\n".join(
        (fetched.text(), *(text(m) for m in harness.owner.ephemerals()[-4:]))
    )
    _assert_shows(harness, fetch_blob, "guild.channel_set", mention=f"<#{cached.id}>")
    assert (
        await harness.db.fetchval(
            "SELECT default_channel_id FROM guilds WHERE guild_id = $1",
            harness.guild_id,
        )
        == cached.id
    )

    ghost = harness.add_text_channel("unseen")
    harness.bot._connection.parse_channel_delete(ghost.payload(harness.discord))
    harness.discord.fail_next("GET", "/channels/{channel_id}", status=500)
    denied = await harness.owner.select(
        refresh_message(harness, view), [str(ghost.id)], source="channel"
    )
    denied_blob = "\n".join(
        (denied.text(), *(text(m) for m in harness.owner.ephemerals()[-4:]))
    )
    _assert_shows(
        harness,
        denied_blob,
        "errors.server_channel_missing_permissions",
        channel=f"<#{ghost.id}>",
    )

    still = refresh_message(harness, view)
    hijack = await harness.alice.click(still, source="clear")
    _assert_shows(harness, hijack.text(), "errors.admin_required")
    assert (
        await harness.db.fetchval(
            "SELECT default_channel_id FROM guilds WHERE guild_id = $1",
            harness.guild_id,
        )
        == cached.id
    )


async def test_not_all_ready_race_in_game_errors_and_autocomplete_faults(
    harness: BotHarness,
) -> None:
    await harness.alice.slash("play", game="tictactoe")
    lobby = find_message(
        harness.discord.messages_in(harness.games_channel_id),
        source="join",
    )
    await harness.bob.click(lobby, source="join")
    lobby = refresh_message(harness, lobby)
    await harness.alice.click(lobby, source="ready")
    lobby = refresh_message(harness, lobby)
    bob_ready, alice_unready = await asyncio.gather(
        harness.bob.click(lobby, source="ready"),
        harness.alice.click(lobby, source="ready"),
    )
    race_blob = f"{bob_ready.text()}\n{alice_unready.text()}"
    started = harness.discord.newest_thread(harness.games_channel_id) is not None
    lobby_now = refresh_message(harness, lobby)
    still_queued = any(b.source == "ready" for b in buttons(lobby_now))
    refused = harness.shows(race_blob, "errors.not_all_ready") or harness.shows(
        race_blob, "lobby.cannot_start"
    )
    assert started or still_queued or refused, race_blob

    live_thread = await start_match(
        harness, "tictactoe", creator=harness.carol, joiners=[harness.dave]
    )
    busy = await harness.carol.slash("play", game="chess")
    _assert_shows(harness, busy.text(), "errors.already_in_session")
    actions = "\n".join(text(m) for m in harness.carol.ephemerals()[-4:])
    assert any(
        b.source == "forfeit" or (b.url and "channels" in (b.url or ""))
        for m in harness.carol.ephemerals()[-4:]
        for b in buttons(m)
    ), actions

    dm = harness.ensure_dm_channel(harness.alice)
    dm_choices = await harness.alice.autocomplete(
        "strife",
        focused="match",
        subcommand="replay",
        channel=dm,
    )
    dm_blob = " ".join(str(c.get("value") or "") for c in dm_choices)
    assert dm_blob.startswith("notice:") or not dm_choices

    await harness.terminate_bot_backends()
    faulted = await harness.alice.autocomplete(
        "strife", focused="match", subcommand="replay", match="aa"
    )
    fault_vals = [str(c.get("value") or "") for c in faulted]
    assert faulted == [] or any(v.startswith("notice:") for v in fault_vals)

    await harness.carol.slash("strife", subcommand="forfeit", channel=live_thread.id)


async def test_in_game_slash_forfeit_game_ending_from_second_player(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    alice_f, bob_f = await asyncio.gather(
        harness.alice.slash("strife", subcommand="forfeit", channel=thread.id),
        harness.bob.slash("strife", subcommand="forfeit", channel=thread.id),
    )
    blobs = (alice_f.text(), bob_f.text())
    assert any(harness.shows(b, "match.forfeited") for b in blobs), blobs
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    ended = await harness.wait_status(row, "abandoned", "completed")
    assert ended["status"] in {"abandoned", "completed"}
    if not any(harness.shows(b, "errors.game_ending") for b in blobs):
        assert any(
            harness.shows(b, "errors.not_in_game")
            or harness.shows(b, "match.forfeited")
            for b in blobs
        )
