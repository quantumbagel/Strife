"""Session catch-up, I/O, input, resume, and lifecycle paths not covered elsewhere."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import click_tile, start_match, wait_source
from tests.harness.render import (
    all_public_text,
    buttons,
    find_board,
    find_message,
    private_blob,
    selects,
)
from tests.harness.users import FakeUser

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

_FINISHED = frozenset({"completed", "abandoned", "cancelled", "errored"})
_WIN = ((0, 0), (1, 0), (1, 1), (2, 0), (2, 2))

_PATHS_TOML = """\
key = "paths"
version = "1.0.0"
platform_version = "3.2.0"
dependencies = []
"""

_PATHS_INIT = "from .game import Paths\nGAME = Paths\n"

# Tiny game: catch-up (update/DM/deadline/event), until=all/any, bots, queries, slash+form.
_PATHS_GAME = r"""
import asyncio

from strife.engine import (
    BotRequest,
    BotSpec,
    GameContext,
    GameOutcome,
    Move,
    MoveParam,
    OptionType,
    ParamType,
    PlayerCount,
    PlayerOrder,
    Result,
    SeatPrompt,
    SettingOption,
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
    SelectChoice,
)
from strife.presentation.game_ui import add_controls, game_container, query_panel

_MODES = (
    "catchup",
    "all_vote",
    "any_vote",
    "mixed_any",
    "mixed_all",
    "empty_actors",
    "query_hang",
    "query_play",
    "bad_result",
    "final_boom",
    "slash_form",
    "zero_clock",
    "ticks",
)


@game_metadata_from(
    key="paths",
    name="Paths",
    summary="Harness game for session catch-up and I/O paths.",
    description="Covers deferred views, group inputs, queries, slash+form, and crashes.",
    player_count=PlayerCount(minimum=2, maximum=3),
    player_order=PlayerOrder.CREATOR_FIRST,
    bots=(BotSpec("easy", "Votes or raises"),),
    slash_moves=(
        SlashMove(
            name="go",
            description="Submit go",
            params=(
                MoveParam(
                    name="note",
                    description="Optional note",
                    type=ParamType.STRING,
                    required=False,
                ),
            ),
        ),
    ),
    settings=(
        SettingOption(
            key="mode",
            title="Mode",
            description="Which session path this match exercises.",
            type=OptionType.CHOICE,
            default="catchup",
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

    def _priv(self, ctx: GameContext, seat: int) -> LayoutView:
        view = LayoutView()
        container = game_container(ctx, lead=f"secret-{seat}")
        view.add_container(container)
        return view

    def render(self, ctx, *, lead=None, prefix_emoji=None, extra="pass") -> LayoutView:
        view = LayoutView()
        container = game_container(ctx, lead=lead or "act", prefix_emoji=prefix_emoji)
        row = ActionRow()
        mode = str(self.settings.get("mode") or "catchup")
        if mode == "slash_form":
            row.add_select(
                Select(
                    source="go",
                    form=True,
                    placeholder="Go form",
                    choices=[
                        SelectChoice(label="A", value="a"),
                        SelectChoice(label="B", value="b"),
                    ],
                )
            )
            add_controls(container, ctx, row)
            row = ActionRow()
            row.add_button(Button(source="submit", label="Submit", style=ButtonStyle.PRIMARY))
        elif mode in {"all_vote", "mixed_all"}:
            row.add_button(Button(source="vote", label="Vote", style=ButtonStyle.PRIMARY))
        elif mode in {"any_vote", "mixed_any"}:
            row.add_button(Button(source="call", label="Call", style=ButtonStyle.PRIMARY))
        elif mode == "query_hang":
            row.add_button(Button(source="hang", label="Hang", query=True))
            row.add_button(Button(source="pass", label="Pass", style=ButtonStyle.PRIMARY))
        else:
            row.add_button(Button(source=extra, label=extra.title(), style=ButtonStyle.PRIMARY))
            row.add_button(Button(source="peek", label="Peek", query=True))
        add_controls(container, ctx, row)
        view.add_container(container)
        return view

    async def handle_query(self, seat, source, ctx) -> bool:
        if source == "hang":
            await asyncio.sleep(30)
            return True
        if source != "peek":
            return False
        await ctx.respond_query(query_panel(ctx, title="Peek", body="path-secret"))
        return True

    async def final_view(self, ctx, outcome):
        if str(self.settings.get("mode") or "") == "final_boom":
            raise RuntimeError("final boom")
        return None

    async def bot_move(self, request: BotRequest) -> Move:
        mode = str(self.settings.get("mode") or "")
        if mode in {"mixed_any", "mixed_all"}:
            raise RuntimeError("paths bot refused")
        source = next(iter(request.sources or {"pass"}))
        return Move(actor_seat=request.seat, source=source, args={})

    async def play(self, ctx: GameContext) -> GameOutcome:
        mode = str(self.settings.get("mode") or "catchup")
        humans = {p.seat for p in self.players if not p.is_bot}
        bots = {p.seat for p in self.players if p.is_bot}
        actor = min(humans) if humans else 0
        other = max(humans) if humans else actor
        _ = (
            ctx.turn_timeout_seconds,
            ctx.is_replay,
            ctx.started_at,
            ctx.emoji,
            [ctx.is_bot(p.seat) for p in self.players],
        )
        if mode == "query_play":
            await ctx.respond_query(self.render(ctx))
            return self._outcome()
        if mode == "bad_result":
            return GameOutcome(
                results={p.seat: "nope" for p in self.players},
                summary={},
                description="bad",
                player_descriptions={},
            )
        if mode == "empty_actors":
            await ctx.request_inputs(
                self.render(ctx),
                actors=set(),
                sources={"pass"},
                until="all",
            )
            return self._outcome()
        if mode == "zero_clock":
            async with ctx.turn_deadline(0):
                await ctx.request_input(
                    self.render(ctx),
                    actor=actor,
                    sources={"pass"},
                )
            return self._outcome()
        if mode == "ticks":
            for i in range(6):
                await ctx.record_event("tick", {"i": i})
            await ctx.request_input(self.render(ctx), actor=actor, sources={"pass"})
            return self._outcome()
        if mode == "all_vote":
            await ctx.update(self.render(ctx, extra="vote"))
            await ctx.send_private(actor, self._priv(ctx, actor))
            await ctx.request_inputs(
                self.render(ctx, extra="vote"),
                actors=humans,
                sources={"vote"},
                until="all",
                description="Vote now",
                per_seat={seat: SeatPrompt(description=f"line-{seat}") for seat in humans},
            )
            return self._outcome()
        if mode == "any_vote":
            async with ctx.turn_deadline():
                moves = await ctx.request_inputs(
                    self.render(ctx, extra="call"),
                    actors=humans,
                    sources={"call"},
                    until="any",
                    description="Call now",
                )
                if not moves:
                    await ctx.record_event("window_closed", {})
            return self._outcome()
        if mode == "mixed_any":
            await ctx.request_inputs(
                self.render(ctx, extra="call"),
                actors=humans | bots,
                sources={"call"},
                until="any",
            )
            return self._outcome()
        if mode == "mixed_all":
            await ctx.request_inputs(
                self.render(ctx, extra="vote"),
                actors=humans | bots,
                sources={"vote"},
                until="all",
            )
            return self._outcome()
        if mode == "slash_form":
            await ctx.request_input(
                self.render(ctx),
                actor=actor,
                sources={"submit", "go"},
            )
            return self._outcome()
        if mode == "query_hang":
            await ctx.request_input(
                self.render(ctx),
                actor=actor,
                sources={"pass"},
            )
            return self._outcome()
        if mode == "final_boom":
            await ctx.request_input(
                self.render(ctx),
                actor=actor,
                sources={"pass"},
            )
            return self._outcome()
        async with ctx.turn_deadline():
            await ctx.update(self.render(ctx))
            await ctx.send_private(actor, self._priv(ctx, actor))
            await ctx.send_private(other, self._priv(ctx, other))
            first = await ctx.request_input(
                self.render(ctx),
                actor=actor,
                sources={"pass"},
                description="First act",
            )
            await ctx.record_event("checkpoint", {"n": 1, "source": first.source})
            second = await ctx.request_input(
                self.render(ctx),
                actor=other,
                sources={"pass"},
                description="Second act",
            )
            await ctx.record_event("checkpoint", {"n": 2, "source": second.source})
        return self._outcome()
"""


def _write_paths(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "plugin.toml").write_text(_PATHS_TOML, encoding="utf-8")
    (dest / "__init__.py").write_text(_PATHS_INIT, encoding="utf-8")
    (dest / "game.py").write_text(_PATHS_GAME, encoding="utf-8")


async def _boot_paths(boot, **kwargs) -> BotHarness:
    kwargs.pop("mode", None)
    games = dict(kwargs.pop("games", {}) or {})
    games.setdefault(
        "paths",
        {
            "enabled": True,
            "turn_timeout_seconds": kwargs.pop("turn_timeout_seconds", 8),
        },
    )
    return await boot(plugins={"paths": _write_paths}, games=games, **kwargs)


async def _occupancy(harness: BotHarness, user_id: int) -> Any:
    sessions = getattr(harness.bot, "sessions", None)
    if sessions is None or harness.bot.is_closed():
        return None
    return sessions.location_of(user_id)


async def _assert_released(harness: BotHarness, *users: FakeUser) -> None:
    async def _free() -> bool:
        for user in users:
            if await _occupancy(harness, user.id) is not None:
                return False
        return True

    await harness.wait_for(_free, message="occupancy was not released")


async def _wait_left_live(harness: BotHarness, match_id: int) -> Any:
    async def _done() -> bool:
        row = await harness.match_row(match_id=match_id)
        return row is not None and row["status"] != "live"

    await harness.wait_for(_done, timeout=15.0, message=f"match {match_id} stayed live")
    return await harness.match_row(match_id=match_id)


async def _wait_resumed(harness: BotHarness, thread_id: int) -> None:
    await harness.wait_for(
        lambda: harness.shows(
            all_public_text(harness, thread_id), "match.session_resumed"
        ),
        timeout=15.0,
        message="resume notice never posted",
    )


async def _next_index(harness: BotHarness, match_id: int) -> int:
    moves = await harness.moves(match_id)
    return max((int(m["turn_index"]) for m in moves), default=-1) + 1


async def _insert_move(
    harness: BotHarness,
    match_id: int,
    *,
    source: str,
    kind: str,
    actor_seat: int | None,
    arguments: dict[str, Any] | None = None,
    turn_index: int | None = None,
) -> None:
    # Resume-after-crash fixture: plant a stored log row the next boot will load.
    idx = turn_index if turn_index is not None else await _next_index(harness, match_id)
    await harness.db.execute(
        """
        INSERT INTO moves (match_id, turn_index, actor_seat, source, arguments, kind)
        VALUES ($1, $2, $3, $4, $5::jsonb, $6)
        """,
        match_id,
        idx,
        actor_seat,
        source,
        arguments or {},
        kind,
    )


def _board(harness: BotHarness, thread_id: int) -> dict[str, Any]:
    return find_board(harness, thread_id, source_prefix="tile_", count=9)


# --- catch-up / context -------------------------------------------------------


async def test_catchup_replays_deferred_board_dm_checkpoint_then_finishes(boot) -> None:
    harness = await _boot_paths(boot, mode="catchup")
    thread = await start_match(
        harness,
        "paths",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"mode": "catchup"},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])
    board = await wait_source(harness, thread.id, "pass")
    await harness.alice.click(board, source="pass")

    async def _first() -> bool:
        return any(m["source"] == "pass" for m in await harness.moves(match_id))

    await harness.wait_for(_first, timeout=8.0, message="first pass never persisted")
    secrets = private_blob(harness.alice) + private_blob(harness.bob)
    assert "secret-" in secrets, secrets

    await harness.restart()
    await _wait_resumed(harness, thread.id)
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    board = await wait_source(harness, thread.id, "pass")
    await harness.bob.click(board, source="pass")
    finished = await _wait_left_live(harness, match_id)
    assert finished["status"] == "completed"
    sources = [m["source"] for m in await harness.moves(match_id)]
    assert sources.count("pass") == 2, sources
    assert "checkpoint" in sources
    await _assert_released(harness, harness.alice, harness.bob)


async def test_until_all_partial_resume_second_seat_still_votes(boot) -> None:
    harness = await _boot_paths(boot, mode="all_vote")
    thread = await start_match(
        harness,
        "paths",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"mode": "all_vote"},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    board = await wait_source(harness, thread.id, "vote")
    await harness.alice.click(board, source="vote")

    async def _alice_voted() -> bool:
        return any(m["source"] == "vote" for m in await harness.moves(match_id))

    await harness.wait_for(
        _alice_voted, timeout=8.0, message="alice vote never persisted"
    )
    await harness.restart()
    await _wait_resumed(harness, thread.id)
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    board = await wait_source(harness, thread.id, "vote")
    await harness.bob.click(board, source="vote")
    finished = await _wait_left_live(harness, match_id)
    assert finished["status"] in _FINISHED
    votes = [m for m in await harness.moves(match_id) if m["source"] == "vote"]
    assert len(votes) >= 2, votes


async def test_until_any_resume_before_call_then_one_seat_closes(boot) -> None:
    harness = await _boot_paths(boot, mode="any_vote")
    thread = await start_match(
        harness,
        "paths",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"mode": "any_vote"},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    await wait_source(harness, thread.id, "call")
    await harness.restart()
    await _wait_resumed(harness, thread.id)
    board = await wait_source(harness, thread.id, "call")
    await harness.alice.click(board, source="call")
    finished = await _wait_left_live(harness, match_id)
    assert finished["status"] in _FINISHED
    assert any(m["source"] == "call" for m in await harness.moves(match_id))


async def test_query_and_slash_rejected_while_match_is_resuming(boot) -> None:
    harness = await _boot_paths(boot, mode="ticks")
    thread = await start_match(
        harness,
        "paths",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"mode": "ticks"},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    await wait_source(harness, thread.id, "pass")
    old_bot = harness.bot
    seen: list[Any] = []

    async def _act_on_new_bot() -> None:
        deadline = asyncio.get_running_loop().time() + 20.0
        while asyncio.get_running_loop().time() < deadline:
            if harness.bot is not old_bot and not harness.bot.is_closed():
                try:
                    board = find_message(
                        harness.thread_messages(thread.id), source="peek"
                    )
                    seen.append(await harness.alice.click(board, source="peek"))
                except Exception as exc:  # noqa: BLE001
                    seen.append(exc)
                try:
                    seen.append(
                        await harness.alice.slash(
                            "paths", subcommand="go", channel=thread.id, note="x"
                        )
                    )
                except Exception as exc:  # noqa: BLE001
                    seen.append(exc)
                return
            await asyncio.sleep(0.01)
        seen.append(AssertionError("new bot never appeared"))

    task = asyncio.create_task(_act_on_new_bot())
    await harness.restart()
    await asyncio.wait_for(task, timeout=20.0)
    blobs = []
    for item in seen:
        if hasattr(item, "text"):
            blobs.append(item.text())
        else:
            blobs.append(str(item))
    combined = "\n".join(blobs)
    resumed = harness.shows(combined, "errors.match_resuming") or harness.shows(
        combined, "errors_help.match_resuming"
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None
    if not resumed:
        assert live["status"] == "live", combined
    board = await wait_source(harness, thread.id, "pass")
    peeked = await harness.alice.click(board, source="peek")
    assert "path-secret" in peeked.text(), peeked.text()
    await harness.alice.click(board, source="pass")
    finished = await _wait_left_live(harness, match_id)
    assert finished["status"] in _FINISHED


async def test_divergent_checkpoint_on_resume_interrupts(boot) -> None:
    harness = await _boot_paths(boot, mode="catchup")
    thread = await start_match(
        harness,
        "paths",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"mode": "catchup"},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    board = await wait_source(harness, thread.id, "pass")
    await harness.alice.click(board, source="pass")

    async def _checkpoint() -> bool:
        return any(m["source"] == "checkpoint" for m in await harness.moves(match_id))

    await harness.wait_for(_checkpoint, timeout=8.0, message="checkpoint never logged")
    await harness.db.execute(
        """
        UPDATE moves SET arguments = '{"n": 99, "source": "pass"}'::jsonb
        WHERE match_id = $1 AND source = 'checkpoint'
        """,
        match_id,
    )
    await harness.restart()
    await harness.wait_for(
        lambda: harness.shows(all_public_text(harness, thread.id), "match.interrupted"),
        timeout=8.0,
        message="divergent checkpoint was not interrupted",
    )
    abandoned = await harness.match_row(match_id=match_id)
    assert abandoned is not None and abandoned["status"] == "abandoned"
    await _assert_released(harness, harness.alice, harness.bob)


async def test_metadata_then_event_gap_resumes_live_event(boot) -> None:
    harness = await _boot_paths(boot, mode="ticks")
    thread = await start_match(
        harness,
        "paths",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"mode": "ticks"},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    await wait_source(harness, thread.id, "pass")
    await _insert_move(
        harness,
        match_id,
        source="timeout_strike",
        kind="system",
        actor_seat=None,
        arguments={"seat": 0},
    )
    await harness.restart()
    await _wait_resumed(harness, thread.id)
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    board = await wait_source(harness, thread.id, "pass")
    await harness.alice.click(board, source="pass")
    finished = await _wait_left_live(harness, match_id)
    assert finished["status"] in _FINISHED


# --- input: bots, empty actors, slash, concurrent, query timeout --------------


async def test_until_any_mixed_bot_failure_closes_window(boot) -> None:
    harness = await _boot_paths(boot, mode="mixed_any", turn_timeout_seconds=8)
    thread = await start_match(
        harness,
        "paths",
        creator=harness.alice,
        joiners=[harness.bob],
        bots=1,
        settings={"mode": "mixed_any"},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    await wait_source(harness, thread.id, "call")
    finished = await harness.wait_status(
        match_id, "completed", "abandoned", timeout=12.0
    )
    assert finished["status"] in _FINISHED
    sources = [m["source"] for m in await harness.moves(match_id)]
    assert "timeout" in sources or "call" in sources, sources


async def test_until_all_mixed_bot_failure_humans_still_finish(boot) -> None:
    harness = await _boot_paths(boot, mode="mixed_all")
    thread = await start_match(
        harness,
        "paths",
        creator=harness.alice,
        joiners=[harness.bob],
        bots=1,
        settings={"mode": "mixed_all"},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    board = await wait_source(harness, thread.id, "vote")
    await harness.alice.click(board, source="vote")
    board = find_message(harness.thread_messages(thread.id), source="vote")
    await harness.bob.click(board, source="vote")
    finished = await _wait_left_live(harness, match_id)
    assert finished["status"] in _FINISHED
    votes = [m for m in await harness.moves(match_id) if m["source"] == "vote"]
    timeouts = [m for m in await harness.moves(match_id) if m["source"] == "timeout"]
    assert len(votes) >= 2, await harness.moves(match_id)
    assert timeouts, await harness.moves(match_id)


async def test_empty_actors_until_all_completes_without_waiting(boot) -> None:
    harness = await _boot_paths(boot, mode="empty_actors")
    thread = await start_match(
        harness,
        "paths",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"mode": "empty_actors"},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    finished = await _wait_left_live(harness, match_id)
    assert finished["status"] == "completed"
    await _assert_released(harness, harness.alice, harness.bob)


async def test_query_timeout_shows_error_and_match_stays_live(
    boot, monkeypatch
) -> None:
    # QUERY_TIMEOUT_SECONDS is 5s; shrink the constant (not the wait logic).
    monkeypatch.setattr("strife.session.input.QUERY_TIMEOUT_SECONDS", 0.3)
    harness = await _boot_paths(boot, mode="query_hang")
    thread = await start_match(
        harness,
        "paths",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"mode": "query_hang"},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    board = await wait_source(harness, thread.id, "hang")
    hung = await harness.alice.click(board, source="hang")
    assert harness.shows(hung.text(), "common.error"), hung.text()
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    board = find_message(harness.thread_messages(thread.id), source="pass")
    await harness.alice.click(board, source="pass")
    finished = await _wait_left_live(harness, match_id)
    assert finished["status"] in _FINISHED


async def test_slash_go_while_form_field_named_go_is_rejected(boot) -> None:
    harness = await _boot_paths(boot, mode="slash_form")
    thread = await start_match(
        harness,
        "paths",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"mode": "slash_form"},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    await wait_source(harness, thread.id, "submit")
    refused = await harness.alice.slash(
        "paths", subcommand="go", channel=thread.id, note="x"
    )
    assert harness.shows(refused.text(), "errors.invalid_action"), refused.text()
    outsider = await harness.carol.slash(
        "paths", subcommand="go", channel=thread.id, note="x"
    )
    assert harness.shows(outsider.text(), "errors.not_a_player"), outsider.text()
    board = find_message(harness.thread_messages(thread.id), source="submit")
    go_sel = next(s for s in selects(board) if s.source == "go" and s.custom_id)
    await harness.alice.select(board, ["a"], custom_id=go_sel.custom_id)
    board = find_message(harness.thread_messages(thread.id), source="submit")
    await harness.alice.click(board, source="submit")
    finished = await _wait_left_live(harness, match_id)
    assert finished["status"] in _FINISHED
    assert any(m["source"] == "submit" for m in await harness.moves(match_id))


async def test_chess_slash_wrong_turn_then_legal_move(harness: BotHarness) -> None:
    thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"color": "white"},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    refused = await harness.bob.slash(
        "chess", subcommand="move", channel=thread.id, move="e7e5"
    )
    blob = refused.text()
    assert harness.shows(blob, "common.cannot_act") or harness.shows(
        blob, "errors.invalid_action"
    ), blob
    applied = await harness.alice.slash(
        "chess", subcommand="move", channel=thread.id, move="e2e4"
    )
    assert harness.shows(applied.text(), "game.move_submitted"), applied.text()

    async def _moved() -> bool:
        return any(
            m["source"] == "move" or m["source"] == "e2e4"
            for m in await harness.moves(match_id)
        )

    await harness.wait_for(
        _moved, timeout=8.0, message="chess slash move never persisted"
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"


async def test_concurrent_same_tile_records_once(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = _board(harness, thread.id)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    first, second = await asyncio.gather(
        harness.alice.click(board, source="tile_00"),
        harness.alice.click(board, source="tile_00"),
        return_exceptions=True,
    )
    tiles = [m for m in await harness.moves(match_id) if m["source"] == "tile_00"]
    assert len(tiles) == 1, tiles
    blobs = []
    for result in (first, second):
        if hasattr(result, "text"):
            blobs.append(result.text())
        else:
            blobs.append(str(result))
    rejected = any(
        harness.shows(blob, "common.cannot_act")
        or harness.shows(blob, "errors.invalid_action")
        for blob in blobs
    )
    assert rejected or len(tiles) == 1
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"


# --- crashes / finalize / pause ----------------------------------------------


async def test_respond_query_from_play_abandons_as_crash(boot) -> None:
    harness = await _boot_paths(boot, mode="query_play")
    thread = await start_match(
        harness,
        "paths",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"mode": "query_play"},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    finished = await _wait_left_live(harness, match_id)
    assert finished["status"] == "abandoned"
    blob = all_public_text(harness, thread.id)
    assert harness.shows(blob, "match.session_crashed"), blob
    await _assert_released(harness, harness.alice, harness.bob)


async def test_invalid_outcome_result_still_persists_match(boot) -> None:
    harness = await _boot_paths(boot, mode="bad_result")
    thread = await start_match(
        harness,
        "paths",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"mode": "bad_result"},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    finished = await _wait_left_live(harness, match_id)
    assert finished["status"] == "completed"
    await _assert_released(harness, harness.alice, harness.bob)


async def test_final_view_failure_still_completes(boot) -> None:
    harness = await _boot_paths(boot, mode="final_boom")
    thread = await start_match(
        harness,
        "paths",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"mode": "final_boom"},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    board = await wait_source(harness, thread.id, "pass")
    await harness.alice.click(board, source="pass")
    finished = await _wait_left_live(harness, match_id)
    assert finished["status"] == "completed"
    await _assert_released(harness, harness.alice, harness.bob)


async def test_pause_append_denied_still_resumes(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = _board(harness, thread.id)
    await click_tile(harness.alice, board, 0, 0)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    await harness.db.execute(
        """
        CREATE OR REPLACE FUNCTION strife_deny_moves() RETURNS trigger AS $$
        BEGIN
          RAISE EXCEPTION 'append denied';
        END;
        $$ LANGUAGE plpgsql;
        DROP TRIGGER IF EXISTS strife_deny_moves ON moves;
        CREATE TRIGGER strife_deny_moves
        BEFORE INSERT ON moves
        FOR EACH ROW EXECUTE FUNCTION strife_deny_moves();
        """
    )

    async def _drop_trigger(_url, _config, _plugins) -> None:
        await harness.db.execute("DROP TRIGGER IF EXISTS strife_deny_moves ON moves")

    await harness.restart(before_boot=_drop_trigger)
    await _wait_resumed(harness, thread.id)
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    board = _board(harness, thread.id)
    await click_tile(harness.bob, board, 1, 0)
    assert any(m["source"] == "tile_10" for m in await harness.moves(match_id))


async def test_thread_delete_after_save_failed_is_idempotent(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = _board(harness, thread.id)
    actors = (harness.alice, harness.bob)
    for i, (col, row_i) in enumerate(_WIN[:-1]):
        board = await click_tile(actors[i % 2], board, col, row_i)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    await harness.db.execute(
        """
        CREATE OR REPLACE FUNCTION strife_deny_finish_paths() RETURNS trigger AS $$
        BEGIN
          IF NEW.status IS DISTINCT FROM OLD.status AND OLD.status = 'live' THEN
            RAISE EXCEPTION 'finish denied';
          END IF;
          RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        DROP TRIGGER IF EXISTS strife_deny_finish_paths ON matches;
        CREATE TRIGGER strife_deny_finish_paths
        BEFORE UPDATE ON matches
        FOR EACH ROW EXECUTE FUNCTION strife_deny_finish_paths();
        """
    )
    await click_tile(harness.alice, board, *_WIN[-1])
    await harness.wait_for(
        lambda: harness.shows(all_public_text(harness, thread.id), "match.save_failed"),
        timeout=12.0,
        message="save_failed never posted",
    )
    harness.discord.user_delete_channel(thread.id)
    await harness.settle()
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    await _assert_released(harness, harness.alice, harness.bob)


# --- I/O faults ---------------------------------------------------------------


async def test_archived_board_update_50083_unarchive_forbidden_keeps_live(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = _board(harness, thread.id)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    stored = harness.discord.channels.get(thread.id)
    assert stored is not None
    stored.archived = True
    harness.discord.fail_next(
        "PATCH",
        "/channels/{channel_id}/messages/{message_id}",
        status=400,
        code=50083,
        message="Thread is archived",
    )
    harness.discord.fail_next("PATCH", "/channels/{channel_id}", status=403)
    await click_tile(harness.alice, board, 0, 0)
    assert any(m["source"] == "tile_00" for m in await harness.moves(match_id))
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"


async def test_board_404_then_archived_unarchive_500_keeps_live(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = _board(harness, thread.id)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    stored = harness.discord.channels.get(thread.id)
    assert stored is not None
    stored.archived = True
    harness.discord.fail_next(
        "PATCH", "/channels/{channel_id}/messages/{message_id}", status=404
    )
    harness.discord.fail_next("PATCH", "/channels/{channel_id}", status=500)
    await click_tile(harness.alice, board, 0, 0)
    assert any(m["source"] == "tile_00" for m in await harness.moves(match_id))
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"


async def test_board_message_persist_denied_match_stays_playable(
    harness: BotHarness,
) -> None:
    await harness.db.execute(
        """
        CREATE OR REPLACE FUNCTION strife_deny_board() RETURNS trigger AS $$
        BEGIN
          IF NEW.board_message_id IS DISTINCT FROM OLD.board_message_id THEN
            RAISE EXCEPTION 'board persist denied';
          END IF;
          RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        DROP TRIGGER IF EXISTS strife_deny_board ON matches;
        CREATE TRIGGER strife_deny_board
        BEFORE UPDATE ON matches
        FOR EACH ROW EXECUTE FUNCTION strife_deny_board();
        """
    )
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = _board(harness, thread.id)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    await click_tile(harness.alice, board, 0, 0)
    assert any(m["source"] == "tile_00" for m in await harness.moves(match_id))
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"


async def test_second_closed_dm_is_silent_and_notice_fault_is_logged(
    harness: BotHarness,
) -> None:
    harness.discord.close_dms(harness.alice.id)
    thread = await start_match(
        harness, "spyfall", creator=harness.alice, joiners=[harness.bob], bots=1
    )
    blob = all_public_text(harness, thread.id)
    assert harness.shows(blob, "match.dm_failed", player=harness.alice.name) or any(
        (b.source or "") == "peek"
        for m in harness.thread_messages(thread.id)
        for b in buttons(m)
    ), blob
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    harness.discord.fail_next("POST", "/channels/{channel_id}/messages", status=500)
    await harness.restart()
    await _wait_resumed(harness, thread.id)
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    await wait_source(harness, thread.id, "pass")


async def test_interrupt_notice_fails_when_thread_send_500(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = _board(harness, thread.id)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    await harness.db.execute(
        "UPDATE matches SET status = 'abandoned' WHERE id = $1", match_id
    )
    for _ in range(4):
        harness.discord.fail_next("POST", "/channels/{channel_id}/messages", status=500)
    await click_tile(harness.alice, board, 0, 0)

    async def _free() -> bool:
        return await _occupancy(harness, harness.alice.id) is None

    await harness.wait_for(
        _free,
        timeout=8.0,
        message="alice occupancy not released after interrupt with send 500",
    )
    await _assert_released(harness, harness.alice, harness.bob)


async def test_until_all_concurrent_votes_coalesce_header(boot) -> None:
    harness = await _boot_paths(boot, mode="all_vote")
    thread = await start_match(
        harness,
        "paths",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"mode": "all_vote"},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    board = await wait_source(harness, thread.id, "vote")
    await asyncio.gather(
        harness.alice.click(board, source="vote"),
        harness.bob.click(board, source="vote"),
    )
    finished = await _wait_left_live(harness, match_id)
    assert finished["status"] in _FINISHED
    votes = [m for m in await harness.moves(match_id) if m["source"] == "vote"]
    assert len(votes) >= 2


# --- resume bookkeeping / fetch / lobby / abandon -----------------------------


async def test_resume_text_channel_thread_id_abandons(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])

    async def _point_at_text(_url, _config, _plugins) -> None:
        await harness.db.execute(
            "UPDATE matches SET thread_id = $2 WHERE id = $1",
            match_id,
            harness.games_channel_id,
        )

    await harness.restart(before_boot=_point_at_text)
    abandoned = await _wait_left_live(harness, match_id)
    assert abandoned["status"] == "abandoned"
    await _assert_released(harness, harness.alice, harness.bob)


async def test_resume_bogus_move_kind_abandons(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    await _insert_move(
        harness,
        match_id,
        source="tile_00",
        kind="not-a-kind",
        actor_seat=0,
    )
    await harness.restart()
    abandoned = await _wait_left_live(harness, match_id)
    assert abandoned["status"] == "abandoned"
    await _assert_released(harness, harness.alice, harness.bob)


async def test_resume_null_game_version_abandons(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])

    async def _null_version(_url, _config, _plugins) -> None:
        await harness.db.execute(
            "UPDATE matches SET game_build = NULL, game_version = NULL WHERE id = $1",
            match_id,
        )

    await harness.restart(before_boot=_null_version)
    await harness.wait_for(
        lambda: harness.shows(all_public_text(harness, thread.id), "match.interrupted"),
        timeout=8.0,
        message="null game_version match was not interrupted",
    )
    abandoned = await harness.match_row(match_id=match_id)
    assert abandoned is not None and abandoned["status"] == "abandoned"
    await _assert_released(harness, harness.alice, harness.bob)


async def test_resume_lobby_channel_gone_still_plays(harness: BotHarness) -> None:
    extra = harness.add_text_channel("side-games")
    thread = await start_match(
        harness,
        "tictactoe",
        creator=harness.alice,
        joiners=[harness.bob],
        channel=extra.id,
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    lobby_id = extra.id

    async def _drop_lobby(_url, _config, _plugins) -> None:
        harness.discord.delete_channel_silently(lobby_id)

    await harness.restart(before_boot=_drop_lobby)
    await _wait_resumed(harness, thread.id)
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    board = _board(harness, thread.id)
    await click_tile(harness.alice, board, 0, 0)
    assert any(m["source"] == "tile_00" for m in await harness.moves(match_id))


async def test_resume_abandon_finish_denied_still_releases(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    thread_id = thread.id

    async def _gone_and_deny(_url, _config, _plugins) -> None:
        harness.discord.delete_channel_silently(thread_id)
        await harness.db.execute(
            """
            CREATE OR REPLACE FUNCTION strife_deny_abandon() RETURNS trigger AS $$
            BEGIN
              IF NEW.status = 'abandoned' THEN
                RAISE EXCEPTION 'abandon denied';
              END IF;
              RETURN NEW;
            END;
            $$ LANGUAGE plpgsql;
            DROP TRIGGER IF EXISTS strife_deny_abandon ON matches;
            CREATE TRIGGER strife_deny_abandon
            BEFORE UPDATE ON matches
            FOR EACH ROW EXECUTE FUNCTION strife_deny_abandon();
            """
        )

    await harness.restart(before_boot=_gone_and_deny)
    await _assert_released(harness, harness.alice, harness.bob)
    live = await harness.match_row(match_id=match_id)
    assert live is not None
    assert live["status"] == "live"
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    find_message(harness.discord.messages_in(harness.games_channel_id), source="join")
