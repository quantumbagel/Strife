"""Plugin-author workflow: scaffold, run_game/MockContext, replay, and bot entrypoint."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import logging
import os
import random
import signal
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from strife.engine import (
    BotRequest,
    BotSpec,
    Game,
    GameContext,
    GameOutcome,
    Move,
    Player,
    PlayerCount,
    Result,
    SeatPrompt,
    TimeoutConsequence,
    game_metadata_from,
    run_replay,
    system_replay_info,
)
from strife.engine.log import LogEntryKind
from strife.engine.log_cursor import (
    LogCursor,
    LogEnded,
    ReplayDivergence,
    args_equal,
    is_match_ending,
    log_ends_match,
)
from strife.engine.match_log import MatchLog
from strife.engine.replay import ReplayContext, freeze_view
from strife.engine.testing import MockContext, ScriptExhausted
from strife.presentation.components import (
    ActionRow,
    Button,
    LayoutView,
    Select,
    SelectChoice,
    TextDisplay,
)
from strife.settings import Settings, get_settings
from tests.harness.bot import REPO_ROOT, BotHarness
from tests.harness.driver import start_match
from tests.harness.fake_discord import InteractionResult
from tests.harness.render import buttons, find_message, text, tile_button
from tests.harness.users import FakeUser

pytestmark = pytest.mark.e2e

_SCRIPTS = REPO_ROOT / "scripts"


def _load_cli(name: str) -> Any:
    path = _SCRIPTS / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"strife_cli_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _emoji():
    from strife.config.emoji import load_emoji_config
    from strife.presentation.emoji import EmojiResolver

    return EmojiResolver(load_emoji_config(REPO_ROOT / "config" / "emoji.yaml"))


def _humans(n: int = 2, *, bots: tuple[int, ...] = ()) -> list[Player]:
    players = [
        Player(seat=i, user_id=1000 + i, display_name=f"Player {i + 1}")
        for i in range(n)
    ]
    for seat in bots:
        players[seat].is_bot = True
        players[seat].bot_difficulty = "easy"
    return players


def _outcome() -> GameOutcome:
    return GameOutcome(
        results={0: Result.WIN, 1: Result.LOSS},
        summary={"winner": 0},
        description="studio over",
        player_descriptions={0: "Won", 1: "Lost"},
    )


def _button_view(*sources: str) -> LayoutView:
    view = LayoutView()
    row = ActionRow()
    for source in sources:
        row.add_button(Button(source=source, label=source))
    view.add_action_row(row)
    return view


def _form_view() -> LayoutView:
    view = _button_view("submit")
    row = ActionRow()
    row.add_select(
        Select(
            source="color",
            form=True,
            choices=[
                SelectChoice(label="Red", value="red", default=True),
                SelectChoice(label="Blue", value="blue"),
            ],
        )
    )
    view.add_action_row(row)
    return view


def _ctx(
    game: Game,
    *,
    script: list | None = None,
    interactive: bool = False,
    verbose: bool = False,
) -> MockContext:
    return MockContext(
        game,
        emoji=_emoji(),
        script=script,
        interactive=interactive,
        verbose=verbose,
    )


@game_metadata_from(
    key="studio",
    name="Studio",
    summary="Author sandbox for MockContext.",
    description="Sequential, simultaneous, form, bot, and event paths.",
    player_count=PlayerCount(fixed=2),
    bots=(BotSpec("easy", "Legal source"),),
)
class StudioGame(Game):
    """In-repo stand-in for a plugin author's local game (docs/game-development.md)."""

    def __init__(self, players, settings, rng):
        super().__init__(players, settings, rng)
        self.alive = {p.seat for p in players}
        self.mode = str(settings.get("mode") or "full")
        self.bot_fails = bool(settings.get("bot_fails"))
        self.bot_invalid = bool(settings.get("bot_invalid"))
        self.bot_slow = bool(settings.get("bot_slow"))
        self.skip_replay_frames = bool(settings.get("skip_replay_frames"))
        self.same_final = bool(settings.get("same_final"))
        self.hide_label = bool(settings.get("hide_label"))
        self.no_final = bool(settings.get("no_final"))
        self.event_args: dict[str, Any] = dict(settings.get("event_args") or {"n": 1})
        self.last_view: LayoutView | None = None

    def remove_player(self, seat: int) -> None:
        self.alive.discard(seat)

    def replay_label(self) -> str | None:
        if self.hide_label:
            return None
        return "Studio"

    def render_replay(self, ctx: GameContext, live_view: LayoutView | None):
        if self.skip_replay_frames:
            return None
        return live_view

    async def final_view(self, ctx: GameContext, outcome: GameOutcome):
        if self.same_final and self.last_view is not None:
            return self.last_view
        if self.no_final:
            return None
        view = LayoutView()
        view.children.append(TextDisplay(markdown_content="final"))
        return view

    async def bot_move(self, request: BotRequest) -> Move:
        if self.bot_slow:
            await asyncio.sleep(60)
        if self.bot_fails:
            raise RuntimeError("studio bot failed")
        if self.bot_invalid:
            return Move(actor_seat=request.seat, source="not-allowed", args={})
        source = next(iter(request.sources or {"go"}))
        return Move(actor_seat=request.seat, source=source, args={})

    def _note(self, view: LayoutView) -> LayoutView:
        self.last_view = view
        return view

    async def play(self, ctx: GameContext) -> GameOutcome:
        if self.mode == "instant":
            return _outcome()
        if self.mode == "query":
            await ctx.respond_query(_button_view("peek"))
            return _outcome()
        if self.mode == "empty_all":
            got = await ctx.request_inputs(_button_view("x"), actors=set(), until="all")
            assert got == {}
            return _outcome()
        if self.mode == "event_only":
            await ctx.record_event("checkpoint", dict(self.event_args))
            return _outcome()
        if self.mode == "single":
            view = self._note(_button_view("go", "pass"))
            await ctx.request_input(
                view,
                actor=0,
                sources={"go", "pass"},
                description="single",
                timeout_seconds=5,
                conceal_actors=True,
            )
            return _outcome()
        if self.mode == "twice":
            view = self._note(_button_view("go"))
            await ctx.request_input(view, actor=0, sources={"go"})
            await ctx.request_input(view, actor=0, sources={"go"})
            return _outcome()
        if self.mode == "any":
            view = self._note(_button_view("act"))
            await ctx.request_inputs(
                view,
                actors={0, 1},
                sources={"act"},
                until="any",
                description="race",
                per_seat={
                    0: SeatPrompt(description="p0", sources={"act"}),
                    1: SeatPrompt(description="p1", sources={"act"}),
                },
                timeout_consequence=TimeoutConsequence.SKIP,
            )
            return _outcome()
        if self.mode == "all":
            view = self._note(_button_view("vote"))
            await ctx.request_inputs(
                view,
                actors={0, 1},
                sources={"vote"},
                until="all",
                description="ballot",
            )
            return _outcome()
        if self.mode == "form":
            await ctx.request_input(
                self._note(_form_view()), actor=0, sources={"submit"}
            )
            return _outcome()

        view = self._note(_button_view("go"))
        await ctx.request_input(view, actor=0, sources={"go"}, description="open")
        any_view = self._note(_button_view("act"))
        await ctx.request_inputs(any_view, actors={0, 1}, sources={"act"}, until="any")
        all_view = self._note(_button_view("vote"))
        await ctx.request_inputs(all_view, actors={0, 1}, sources={"vote"}, until="all")
        await ctx.send_private(0, _button_view("secret"))
        await ctx.record_event("checkpoint", {"n": 1})
        await ctx.respond_query(_button_view("peek"))
        return _outcome()


def _studio(mode: str = "full", **settings: Any) -> StudioGame:
    bots = tuple(settings.pop("bots", ()))
    merged = {"mode": mode, **settings}
    return StudioGame(_humans(2, bots=bots), merged, random.Random(1))


def _move(
    seat: int | None,
    source: str,
    args: dict | None = None,
    *,
    kind: LogEntryKind = LogEntryKind.GAME,
    turn_index: int = 0,
    created_at: datetime | None = None,
) -> Move:
    return Move(
        actor_seat=seat,
        source=source,
        args=dict(args or {}),
        kind=kind,
        turn_index=turn_index,
        created_at=created_at,
    )


def _slash_blob(user: FakeUser, result: InteractionResult) -> str:
    payloads = [p for p in (result.message, *result.followups) if p]
    payloads.extend(user.ephemerals())
    return "\n".join(text(p) for p in payloads if p)


def _rewrite_scaffold_init(game_dir: Path) -> None:
    cls = None
    for line in (game_dir / "__init__.py").read_text(encoding="utf-8").splitlines():
        if line.startswith("GAME = "):
            cls = line.split("=", 1)[1].strip()
    assert cls, "scaffold __init__.py missing GAME export"
    (game_dir / "__init__.py").write_text(
        f"from .game import {cls}\n\nGAME = {cls}\n__all__ = ['{cls}', 'GAME']\n",
        encoding="utf-8",
    )


def _run_scaffold(
    monkeypatch,
    tmp_path: Path,
    *argv: str,
    yaml_text: str | None = "games:\n",
):
    scaffold = _load_cli("scaffold_game")
    games_dir = tmp_path / "strife" / "games"
    games_dir.mkdir(parents=True, exist_ok=True)
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    yaml_path = config_dir / "games.yaml"
    if yaml_text is None:
        if yaml_path.exists():
            yaml_path.unlink()
    else:
        yaml_path.write_text(yaml_text, encoding="utf-8")
    monkeypatch.setattr(scaffold, "ROOT", tmp_path)
    monkeypatch.setattr(scaffold, "GAMES_DIR", games_dir)
    monkeypatch.setattr(scaffold, "GAMES_YAML", yaml_path)
    monkeypatch.setattr(sys, "argv", ["scaffold_game.py", *argv])
    stdout = io.StringIO()
    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    code = scaffold.main()
    return code, games_dir, yaml_path, stdout.getvalue(), stderr.getvalue()


class _AlwaysBotPlayer(Player):
    """Marks every CLI seat as a bot so run_game.py can finish without stdin.

    scripts/run_game.py only exposes --bot-seat for one player; authors still
    often want a full bot-vs-bot smoke run.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("is_bot", True)
        kwargs.setdefault("bot_difficulty", "easy")
        super().__init__(*args, **kwargs)
        self.is_bot = True
        if not self.bot_difficulty:
            self.bot_difficulty = "easy"


def _invoke_run_game(
    monkeypatch,
    argv: list[str],
    *,
    all_bots: bool = False,
    stdin: Iterator[str] | None = None,
) -> tuple[int, str]:
    run_game = _load_cli("run_game")
    cwd = os.getcwd()
    buf = io.StringIO()
    monkeypatch.setattr(sys, "argv", ["run_game.py", *argv])
    monkeypatch.setattr(sys, "stdout", buf)
    if all_bots:
        monkeypatch.setattr(run_game, "Player", _AlwaysBotPlayer)
    if stdin is not None:
        queued = iter(stdin)

        def _input(prompt: str = "") -> str:
            try:
                return next(queued)
            except StopIteration as exc:
                raise EOFError(prompt) from exc

        monkeypatch.setattr("builtins.input", _input)
    try:
        code = run_game.main()
    finally:
        os.chdir(cwd)
    return code, buf.getvalue()


def _ttt_script(seed: int = 1) -> list[str]:
    first = random.Random(seed).randint(0, 1)
    second = 1 - first
    tiles = ("tile_00", "tile_10", "tile_11", "tile_20", "tile_22")
    seats = (first, second, first, second, first)
    return [f"{seat}:{src}:{{}}" for seat, src in zip(seats, tiles, strict=True)]


def _c4_script(seed: int = 1) -> list[str]:
    first = random.Random(seed).randint(0, 1)
    other = 1 - first
    moves: list[str] = []
    for i in range(4):
        moves.append(f"{first}:col_0:{{}}")
        if i < 3:
            moves.append(f"{other}:col_1:{{}}")
    return moves


_TEST_GAME_SCRIPT = (
    "0:btn_next_1:{}",
    '0:vote_input:{"value":"agree"}',
    "0:btn_confirm_secret:{}",
    "0:btn_finish:{}",
)

_CHESS_FOOLS_MATE = (
    "0:f2f3:{}",
    "1:e7e5:{}",
    "0:g2g4:{}",
    "1:d8h4:{}",
)

_SCRIPTED_BUILTINS: dict[str, tuple[str, ...]] = {
    "tictactoe": tuple(_ttt_script(1)),
    "connect_four": tuple(_c4_script(1)),
    "test": _TEST_GAME_SCRIPT,
    "chess": _CHESS_FOOLS_MATE,
}


def _builtin_keys() -> list[str]:
    from strife.engine.registry import GameRegistry

    cwd = os.getcwd()
    try:
        os.chdir(REPO_ROOT)
        registry = GameRegistry()
        registry.discover()
        return sorted(meta.key for meta in registry.all())
    finally:
        os.chdir(cwd)


# --- scaffold_game.py -------------------------------------------------------


def test_scaffold_game_writes_package_and_games_yaml(
    monkeypatch, tmp_path: Path
) -> None:
    code, games_dir, yaml_path, out, err = _run_scaffold(
        monkeypatch, tmp_path, "dev_pass", "Dev Pass", yaml_text="games:"
    )
    assert code == 0, err
    dest = games_dir / "dev_pass"
    assert (dest / "game.py").is_file()
    assert (dest / "plugin.toml").is_file()
    assert (dest / "changelog.toml").is_file()
    assert "GAME = " in (dest / "__init__.py").read_text(encoding="utf-8")
    yaml_body = yaml_path.read_text(encoding="utf-8")
    assert "dev_pass:" in yaml_body
    assert "enabled: true" in yaml_body
    assert "Created" in out
    assert "run_game.py dev_pass" in out


def test_scaffold_game_error_exits(monkeypatch, tmp_path: Path) -> None:
    code, _, _, out, _ = _run_scaffold(monkeypatch, tmp_path)
    assert code == 1
    assert "usage:" in out.lower() or "scaffold" in out.lower()

    code, _, _, _, err = _run_scaffold(monkeypatch, tmp_path, "123bad")
    assert code == 1
    assert "Invalid game key" in err

    code, _, _, _, err = _run_scaffold(monkeypatch, tmp_path, "play")
    assert code == 1
    assert "reserved" in err

    code, games_dir, _, _, err = _run_scaffold(monkeypatch, tmp_path, "once_more")
    assert code == 0
    code, _, _, _, err = _run_scaffold(monkeypatch, tmp_path, "once_more")
    assert code == 1
    assert "already exists" in err
    assert (games_dir / "once_more").is_dir()


def test_scaffold_game_yaml_already_listed_and_missing(
    monkeypatch, tmp_path: Path
) -> None:
    code, _, yaml_path, out, err = _run_scaffold(
        monkeypatch,
        tmp_path,
        "listed",
        yaml_text="games:\n  listed:\n    enabled: false\n",
    )
    assert code == 0, err
    body = yaml_path.read_text(encoding="utf-8")
    assert body.count("listed:") == 1
    assert "Added listed" not in out

    code, _, yaml_path, _, err = _run_scaffold(
        monkeypatch, tmp_path / "no_yaml", "fresh", yaml_text=None
    )
    assert code == 0, err
    assert not yaml_path.exists()


# --- run_game.py ------------------------------------------------------------


def test_run_game_scripted_tictactoe_and_replay(monkeypatch) -> None:
    argv = ["tictactoe", "--seed", "1", "--replay"]
    for item in _ttt_script(1):
        argv.extend(["--move", item])
    code, out = _invoke_run_game(monkeypatch, argv)
    assert code == 0
    assert "Tic-Tac-Toe" in out
    assert "Game Over" in out
    assert "Replay" in out
    assert "frame" in out.lower()


def test_run_game_parse_errors_and_unknown_key(monkeypatch) -> None:
    with pytest.raises(ValueError, match="Invalid move format"):
        _invoke_run_game(monkeypatch, ["tictactoe", "--move", "not-a-move"])
    with pytest.raises(KeyError, match="not registered"):
        _invoke_run_game(monkeypatch, ["no_such_game"])
    run_game = _load_cli("run_game")
    parsed = run_game._parse_scripted(
        ["None:foo:{}", "none:bar:", 'null:baz:{"a":1}', ":qux:{}"]
    )
    assert parsed == [
        (None, "foo", {}),
        (None, "bar", {}),
        (None, "baz", {"a": 1}),
        (None, "qux", {}),
    ]


@pytest.mark.parametrize("key", _builtin_keys())
def test_run_game_each_builtin_with_replay(monkeypatch, key: str) -> None:
    argv = [key, "--seed", "1", "--replay", "--bot-difficulty", "easy"]
    script = _SCRIPTED_BUILTINS.get(key)
    all_bots = script is None
    if script is not None:
        for item in script:
            argv.extend(["--move", item])
    else:
        argv.extend(["--bot-seat", "0"])
    code, out = _invoke_run_game(monkeypatch, argv, all_bots=all_bots)
    assert code == 0, out[-2000:]
    assert "Game Over" in out
    assert "Replay" in out
    assert "frame" in out.lower()
    assert "Results:" in out


def test_run_game_interactive_quit(monkeypatch) -> None:
    with pytest.raises(SystemExit) as exited:
        _invoke_run_game(
            monkeypatch,
            ["tictactoe", "--seed", "1"],
            stdin=iter(["quit"]),
        )
    assert exited.value.code == 0


# --- MockContext (author API) -----------------------------------------------


async def test_mock_context_full_script_and_verbose(capsys) -> None:
    game = _studio("full")
    ctx = _ctx(
        game,
        script=[
            (0, "go", {}),
            (1, "act", {}),
            (0, "vote", {}),
            (1, "vote", {}),
            (None, "checkpoint", {"n": 1}),
        ],
        verbose=True,
    )
    assert ctx.started_at is None
    assert ctx.is_replay is False
    assert ctx.turn_timeout_seconds is None
    assert ctx.is_bot(0) is False
    async with ctx.turn_deadline(1.0):
        outcome = await game.play(ctx)
    assert outcome.summary["winner"] == 0
    assert any(m.source == "go" for m in ctx.recorded)
    assert any(m.source == "checkpoint" for m in ctx.recorded)
    assert ctx.updates
    assert ctx.private
    assert ctx.queries
    printed = capsys.readouterr().out
    assert "[update #" in printed
    assert "[private -> seat 0]" in printed
    assert "[query]" in printed
    assert "[input]" in printed
    assert "[event]" in printed


async def test_mock_context_script_exhausted_and_invalid() -> None:
    game = _studio("single")
    ctx = _ctx(game, script=[], interactive=False)
    with pytest.raises(ScriptExhausted, match="No scripted input for seat 0"):
        await game.play(ctx)

    game = _studio("single")
    ctx = _ctx(game, script=[(0, "nope", {})])
    with pytest.raises(ValueError, match="not in allowed sources"):
        await game.play(ctx)

    game = _studio("any")
    ctx = _ctx(game, script=[])
    with pytest.raises(ScriptExhausted, match="until='any'"):
        await game.play(ctx)

    game = _studio("all")
    ctx = _ctx(game, script=[(0, "vote", {})])
    with pytest.raises(ScriptExhausted, match="remaining human seats"):
        await game.play(ctx)

    game = _studio("any")
    ctx = _ctx(game, script=[(2, "act", {})])
    with pytest.raises(ValueError, match="expected one of"):
        await game.play(ctx)

    game = _studio("single")
    ctx = _ctx(game, script=[(1, "go", {})])
    with pytest.raises(ScriptExhausted, match="No scripted input for seat 0"):
        await game.play(ctx)


async def test_mock_context_form_validation_and_defaults() -> None:
    game = _studio("form")
    ctx = _ctx(game, script=[(0, "submit", {"color": "green"})])
    with pytest.raises(Exception, match="Invalid form value"):
        await game.play(ctx)

    game = _studio("form")
    ctx = _ctx(game, script=[(0, "submit", {})])
    outcome = await game.play(ctx)
    assert outcome.results[0] is Result.WIN
    recorded = next(m for m in ctx.recorded if m.source == "submit")
    assert recorded.args.get("color") == "red"


async def test_mock_context_interactive_paths(monkeypatch, capsys) -> None:
    queued = iter(["nope", "quit"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(queued))
    game = _studio("single")
    ctx = _ctx(game, interactive=True)
    with pytest.raises(SystemExit) as exited:
        await game.play(ctx)
    assert exited.value.code == 0
    printed = capsys.readouterr().out
    assert "Allowed sources" in printed
    assert "Invalid source" in printed

    queued = iter(["go", "", "0", "act", "", "1", "vote", "", "0", "vote", ""])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(queued))
    game = _studio("full")
    ctx = _ctx(game, interactive=True)
    outcome = await game.play(ctx)
    assert outcome.results[0] is Result.WIN

    queued = iter(["x", "9", "0", "act", ""])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(queued))
    game = _studio("any")
    ctx = _ctx(game, interactive=True)
    await game.play(ctx)
    assert ctx.recorded[0].actor_seat == 0

    queued = iter(["bad", "submit", '{"color":"green"}', "submit", '{"color":"blue"}'])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(queued))
    game = _studio("form")
    ctx = _ctx(game, interactive=True)
    await game.play(ctx)
    assert next(m for m in ctx.recorded if m.source == "submit").args["color"] == "blue"
    printed = capsys.readouterr().out
    assert "Form fields" in printed
    assert "Invalid form args" in printed


async def test_mock_context_bots_timeouts_and_cancel() -> None:
    game = _studio("single", bots=(0,), bot_fails=True)
    ctx = _ctx(game, script=[])
    await game.play(ctx)
    timeout = ctx.recorded[-1]
    assert timeout.source == "timeout"
    assert timeout.kind is LogEntryKind.SYSTEM
    assert timeout.actor_seat == 0

    game = _studio("any", bots=(0, 1), bot_fails=True)
    ctx = _ctx(game, script=[], verbose=True)
    result = await game.play(ctx)
    assert result.results[0] is Result.WIN
    logged = [m for m in ctx.recorded if m.source == "timeout"]
    assert logged
    assert logged[0].args.get("until") == "any"

    game = _studio("any", bots=(0, 1), bot_invalid=True)
    ctx = _ctx(game, script=[])
    await game.play(ctx)
    assert any(m.source == "timeout" for m in ctx.recorded)

    game = _studio("any", bots=(0, 1))
    ctx = _ctx(game, script=[])
    await game.play(ctx)
    assert any(m.source == "act" for m in ctx.recorded)

    game = _studio("all", bots=(1,))
    ctx = _ctx(game, script=[(0, "vote", {})])
    await game.play(ctx)
    seats = {m.actor_seat for m in ctx.recorded if m.source == "vote"}
    assert seats == {0, 1}

    game = _studio("single", bots=(0,), bot_slow=True)
    ctx = _ctx(game, script=[])
    task = asyncio.create_task(game.play(ctx))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_mock_context_live_host_system_rows(capsys) -> None:
    game = _studio("single")
    ctx = _ctx(
        game,
        script=[
            (None, "timeout_strike", {"seat": 0, "count": 1}),
            (1, "bot_takeover", {"seat": 1, "reason": "timeout"}, LogEntryKind.SYSTEM),
            (0, "go", {}),
        ],
        verbose=True,
    )
    await game.play(ctx)
    sources = [m.source for m in ctx.recorded]
    assert "timeout_strike" in sources
    assert "bot_takeover" in sources
    assert "go" in sources
    assert game.players[1].is_bot is True
    printed = capsys.readouterr().out
    assert "[system]" in printed

    removed = _studio("single")
    ctx = _ctx(
        removed,
        script=[(0, "forfeit", {"removed": True}, LogEntryKind.SYSTEM)],
        verbose=True,
    )
    await removed.play(ctx)
    assert ctx.recorded[0].source == "forfeit"
    assert 0 not in removed.alive

    game = _studio("single")
    ctx = _ctx(game, script=[(None, "game_end", {"reason": "host"})])
    with pytest.raises(LogEnded) as ended:
        await game.play(ctx)
    assert ended.value.match_ended is True
    assert ctx.recorded[-1].source == "game_end"

    game = _studio("single")
    ctx = _ctx(
        game,
        script=[(1, "forfeit", {}, LogEntryKind.SYSTEM), (0, "go", {})],
    )
    with pytest.raises(LogEnded) as ended:
        await game.play(ctx)
    assert ended.value.match_ended is True

    game = _studio("single")
    ctx = _ctx(game, script=[(0, "forfeit", {}, LogEntryKind.SYSTEM)])
    outcome = await game.play(ctx)
    assert outcome.results[0] is Result.WIN
    assert ctx.recorded[0].source == "forfeit"

    game = _studio("any")
    ctx = _ctx(
        game,
        script=[(None, "timeout", {"until": "any", "reason": "timeout"})],
    )
    await game.play(ctx)
    assert ctx.recorded[0].source == "timeout"
    assert ctx.recorded[0].args["until"] == "any"


async def test_mock_context_record_event_and_auto_pass() -> None:
    game = _studio("event_only")
    ctx = _ctx(game, script=[(None, "checkpoint", {"n": 1})])
    await game.play(ctx)
    assert ctx.recorded[-1].source == "checkpoint"

    game = _studio("event_only")
    ctx = _ctx(game, script=[(None, "checkpoint", {"n": 99})])
    with pytest.raises(ReplayDivergence, match="record_event"):
        await game.play(ctx)

    game = _studio("event_only")
    ctx = _ctx(game, script=[])
    await game.play(ctx)
    assert any(m.source == "checkpoint" for m in ctx.recorded)

    game = _studio("single")
    ctx = _ctx(game, script=[(0, "go", {})])
    with pytest.raises(ValueError, match="AUTO_PASS"):
        await ctx.request_input(
            _button_view("go"),
            actor=0,
            sources={"go"},
            timeout_consequence=TimeoutConsequence.AUTO_PASS,
        )

    game = _studio("empty_all")
    ctx = _ctx(game, script=[])
    outcome = await game.play(ctx)
    assert outcome.results[0] is Result.WIN


# --- replay / log_cursor / match_log ----------------------------------------


async def test_run_replay_frames_and_system_banners() -> None:
    game = _studio("twice", same_final=True)
    ctx = _ctx(game, script=[(0, "go", {}), (0, "go", {})])
    started = datetime(2024, 1, 2, tzinfo=UTC)
    await game.play(ctx)
    replay_game = _studio("twice", same_final=True)
    frames = await run_replay(
        replay_game, ctx.recorded, emoji=_emoji(), started_at=started
    )
    assert frames
    assert any(frame.turn_label == "Final" for frame in frames)

    players = _humans()
    takeover = system_replay_info(
        players,
        _move(
            None,
            "bot_takeover",
            {"seat": 1, "reason": "timeout"},
            kind=LogEntryKind.SYSTEM,
        ),
    )
    assert takeover is not None
    assert takeover["type"] == "bot_takeover"
    assert takeover["is_bot"] is True
    assert takeover["user_id"] == players[1].user_id

    assert (
        system_replay_info(
            players,
            _move(None, "bot_takeover", {"seat": 9}, kind=LogEntryKind.SYSTEM),
        )
        is None
    )
    assert (
        system_replay_info(
            players,
            _move(None, "bot_takeover", {}, kind=LogEntryKind.SYSTEM),
        )
        is None
    )
    removal = system_replay_info(
        players,
        _move(0, "forfeit", {"reason": "forfeit"}, kind=LogEntryKind.SYSTEM),
    )
    assert removal is not None
    assert removal["type"] == "removal"
    assert (
        system_replay_info(
            players,
            _move(None, "forfeit", {}, kind=LogEntryKind.SYSTEM),
        )
        is None
    )
    assert (
        system_replay_info(
            players,
            _move(9, "forfeit", {}, kind=LogEntryKind.SYSTEM),
        )
        is None
    )
    assert (
        system_replay_info(
            players,
            _move(1, "forfeit", {"seat": 1}, kind=LogEntryKind.SYSTEM),
        )
        is not None
    )
    assert system_replay_info(players, _move(0, "tile_00", {})) is None
    assert (
        system_replay_info(
            players,
            _move(0, "timeout_strike", {"count": 1}, kind=LogEntryKind.SYSTEM),
        )
        is None
    )
    assert (
        system_replay_info(
            players,
            _move(None, "game_end", {}, kind=LogEntryKind.SYSTEM),
        )
        is None
    )

    frozen = freeze_view(_button_view("go"))
    assert all(getattr(item, "disabled", False) for item in frozen.children[0].items)


async def test_run_replay_divergences_and_leftovers() -> None:
    empty = _studio("single")
    with pytest.raises(ReplayDivergence, match="log ends before the match"):
        await run_replay(empty, [], emoji=_emoji(), started_at=None)

    leftover_game = _studio("instant")
    with pytest.raises(ReplayDivergence, match="unconsumed game"):
        await run_replay(
            leftover_game,
            [_move(0, "extra", {}, turn_index=0)],
            emoji=_emoji(),
            started_at=None,
        )

    leftover_system = _studio("instant")
    frames = await run_replay(
        leftover_system,
        [_move(None, "timeout", {}, kind=LogEntryKind.SYSTEM, turn_index=0)],
        emoji=_emoji(),
        started_at=None,
    )
    assert any(frame.turn_label == "Final" for frame in frames)

    ended = _studio("single")
    frames = await run_replay(
        ended,
        [
            _move(None, "game_end", {}, kind=LogEntryKind.SYSTEM, turn_index=0),
            _move(None, "timeout", {}, kind=LogEntryKind.SYSTEM, turn_index=1),
        ],
        emoji=_emoji(),
        started_at=None,
    )
    assert log_ends_match([_move(None, "game_end", {}, kind=LogEntryKind.SYSTEM)])

    skipped = _studio("single", skip_replay_frames=True)
    ctx = _ctx(skipped, script=[(0, "go", {})])
    await skipped.play(ctx)
    frames = await run_replay(
        _studio("single", skip_replay_frames=True),
        ctx.recorded,
        emoji=_emoji(),
        started_at=None,
    )
    assert frames == []

    unlabeled = _studio("single", hide_label=True)
    ctx = _ctx(unlabeled, script=[(0, "go", {})])
    await unlabeled.play(ctx)
    replay_game = _studio("single", hide_label=True)
    frames = await run_replay(
        replay_game, ctx.recorded, emoji=_emoji(), started_at=None
    )
    assert frames
    assert frames[0].turn_label == "Start"

    query_game = _studio("query")
    with pytest.raises(RuntimeError, match="respond_query"):
        await run_replay(query_game, [], emoji=_emoji(), started_at=None)

    instant = _studio("instant")
    frames = await run_replay(instant, [], emoji=_emoji(), started_at=None)
    assert any(frame.turn_label == "Final" for frame in frames)

    blank = _studio("instant", no_final=True)
    frames = await run_replay(blank, [], emoji=_emoji(), started_at=None)
    assert frames == []


async def test_replay_context_properties_and_takeover_banner() -> None:
    game = _studio("single")
    started = datetime(2024, 6, 1, tzinfo=UTC)
    moves = [
        _move(
            None,
            "bot_takeover",
            {"seat": 1, "reason": "timeout"},
            kind=LogEntryKind.SYSTEM,
            turn_index=0,
        ),
        _move(0, "go", {}, turn_index=1, created_at=started),
    ]
    frames: list = []
    ctx = ReplayContext(game, moves, emoji=_emoji(), started_at=started, frames=frames)
    assert ctx.is_replay is True
    assert ctx.started_at == started
    assert ctx.turn_timeout_seconds is None
    assert ctx.is_bot(0) is False
    async with ctx.turn_deadline():
        pass
    await ctx.send_private(0, _button_view("x"))
    move = await ctx.request_input(_button_view("go"), actor=0, sources={"go"})
    assert move.source == "go"
    await ctx.update(_button_view("next"))
    assert frames
    bannered = [frame for frame in frames if frame.takeover_info]
    assert bannered
    assert bannered[0].takeover_info["type"] == "bot_takeover"

    any_game = _studio("any")
    timeout_row = _move(
        None,
        "timeout",
        {"until": "any"},
        kind=LogEntryKind.SYSTEM,
        turn_index=0,
    )
    any_ctx = ReplayContext(
        any_game, [timeout_row], emoji=_emoji(), started_at=None, frames=[]
    )
    got = await any_ctx.request_inputs(
        _button_view("act"), actors={0, 1}, sources={"act"}, until="any"
    )
    assert got == {}

    all_game = _studio("all")
    all_moves = [
        _move(0, "vote", {}, turn_index=0),
        _move(1, "vote", {}, turn_index=1),
    ]
    all_ctx = ReplayContext(
        all_game, all_moves, emoji=_emoji(), started_at=None, frames=[]
    )
    got = await all_ctx.request_inputs(
        _button_view("vote"), actors={0, 1}, sources={"vote"}, until="all"
    )
    assert set(got) == {0, 1}


async def test_log_cursor_branches_and_args_equal() -> None:
    assert log_ends_match([]) is False
    assert is_match_ending(_move(0, "tile_00", {})) is False
    assert (
        is_match_ending(
            _move(0, "forfeit", {"removed": True}, kind=LogEntryKind.SYSTEM)
        )
        is False
    )
    assert is_match_ending(_move(0, "forfeit", {}, kind=LogEntryKind.SYSTEM)) is True
    assert args_equal({"b": 1, "a": 2}, {"a": 2, "b": 1}) is True
    assert args_equal({"x": object()}, {"x": 1}) is False
    cycle: list = []
    cycle.append(cycle)
    assert args_equal({"x": cycle}, {"x": 1}) is False

    game = _studio("all")
    cursor = LogCursor([], game)
    assert cursor.total == 0
    assert cursor.at_end()
    assert cursor.peek() is None
    assert cursor.position == 0
    with pytest.raises(LogEnded) as ended:
        cursor.consume()
    assert ended.value.match_ended is False

    with pytest.raises(ReplayDivergence, match="at log index"):
        cursor.diverge("boom")

    rows = [
        _move(0, "vote", {}, turn_index=0),
        _move(1, "vote", {}, turn_index=1),
    ]
    cursor = LogCursor(rows, game)
    assert cursor.matches_input(rows[0], 0) is True
    assert cursor.matches_input(_move(0, "timeout", {}, kind=LogEntryKind.SYSTEM), 0)
    assert (
        cursor.matches_input(
            _move(None, "timeout_strike", {}, kind=LogEntryKind.SYSTEM), 0
        )
        is False
    )
    assert cursor.apply_metadata(_move(0, "vote", {}), {0}) is False

    cursor = LogCursor(
        [_move(2, "vote", {}, turn_index=0)],
        game,
        on_metadata=lambda m: None,
    )
    with pytest.raises(ReplayDivergence, match="expected input for seat"):
        cursor.take_input(0)

    cursor = LogCursor(
        [_move(2, "act", {}, turn_index=0)],
        game,
    )
    with pytest.raises(ReplayDivergence, match="until=any"):
        cursor.take_inputs_any({0, 1})

    cursor = LogCursor(
        [_move(2, "vote", {}, turn_index=0)],
        game,
    )
    with pytest.raises(ReplayDivergence, match="expected input for one of"):
        cursor.take_inputs_all({0, 1})

    cursor = LogCursor(
        [_move(0, "vote", {}, turn_index=0)],
        game,
    )
    with pytest.raises(LogEnded):
        cursor.take_inputs_all({0, 1})

    cursor = LogCursor([], game)
    with pytest.raises(LogEnded):
        cursor.take_inputs_any({0, 1})

    cursor = LogCursor(
        [_move(None, "checkpoint", {"n": 1}, turn_index=0)],
        game,
    )
    cursor.take_event("checkpoint", {"n": 1})

    cursor = LogCursor(
        [_move(None, "checkpoint", {"n": 1}, turn_index=0)],
        game,
    )
    with pytest.raises(ReplayDivergence, match="args mismatch"):
        cursor.take_event("checkpoint", {"n": 2})

    cursor = LogCursor(
        [_move(0, "checkpoint", {"n": 1}, turn_index=0)],
        game,
    )
    with pytest.raises(ReplayDivergence, match="expected record_event"):
        cursor.take_event("checkpoint", {"n": 1})

    cursor = LogCursor([], game)
    with pytest.raises(LogEnded):
        cursor.take_event("checkpoint", {"n": 1})

    cursor = LogCursor(
        [
            _move(
                None,
                "bot_takeover",
                {"seat": 1},
                kind=LogEntryKind.SYSTEM,
                turn_index=0,
            ),
            _move(0, "vote", {}, turn_index=1),
        ],
        game,
    )
    got = cursor.take_input(0)
    assert got.source == "vote"
    assert game.players[1].is_bot is True

    cursor = LogCursor(
        [_move(1, "forfeit", {}, kind=LogEntryKind.SYSTEM, turn_index=0)],
        game,
    )
    with pytest.raises(LogEnded) as ended:
        cursor.take_input(0)
    assert ended.value.match_ended is True

    cursor = LogCursor(
        [_move(0, "forfeit", {}, kind=LogEntryKind.SYSTEM, turn_index=0)],
        _studio("single"),
    )
    answered = cursor.take_input(0)
    assert answered.source == "forfeit"

    strike_game = _studio("single")
    strike_frames: list = []
    strike_ctx = ReplayContext(
        strike_game,
        [
            _move(
                0,
                "timeout_strike",
                {"count": 1},
                kind=LogEntryKind.SYSTEM,
                turn_index=0,
            ),
            _move(0, "go", {}, turn_index=1),
        ],
        emoji=_emoji(),
        started_at=None,
        frames=strike_frames,
    )
    await strike_ctx.request_input(_button_view("go"), actor=0, sources={"go"})
    assert strike_frames
    assert all(frame.takeover_info is None for frame in strike_frames)

    cursor = LogCursor(
        [_move(None, "checkpoint", {"n": 1}, turn_index=0)],
        game,
    )
    with pytest.raises(ReplayDivergence, match="args mismatch"):
        cursor.take_event("checkpoint", {"n": object()})


async def test_match_log_record_event_system_and_preload() -> None:
    seen: list[Move] = []
    log = MatchLog(on_append=seen.append)
    log.preload([])
    assert log.entries == []
    stamped = datetime(2024, 2, 3, tzinfo=UTC)
    first = log.record(_move(0, "go", {}, created_at=stamped))
    assert first.created_at == stamped
    assert first.turn_index == 0
    timeout = log.record(_move(0, "timeout", {}))
    assert timeout.kind is LogEntryKind.SYSTEM
    ev = log.event("checkpoint", {"n": 1})
    assert ev.kind is LogEntryKind.GAME
    sys_row = log.system("game_end", {"reason": "host"})
    assert sys_row.kind is LogEntryKind.SYSTEM
    assert [m.source for m in seen] == ["go", "timeout", "checkpoint", "game_end"]

    with pytest.raises(ValueError, match="reserved"):
        log.event("timeout", {})
    with pytest.raises(TypeError, match="JSON-serializable"):
        log.event("checkpoint", {"bad": object()})

    log.preload([])
    assert log.entries == []
    existing = [_move(0, "go", {}, turn_index=4), _move(1, "act", {}, turn_index=7)]
    log.preload(existing)
    nxt = log.record(_move(0, "later", {}))
    assert nxt.turn_index == 8
    assert seen[-1].source == "later"


# --- Discord: scaffolded plugin + live host log rows ------------------------


async def test_scaffolded_game_loads_and_plays_through_discord(
    boot, monkeypatch, tmp_path: Path
) -> None:
    code, games_dir, _, out, err = _run_scaffold(
        monkeypatch, tmp_path, "dev_pass", "Dev Pass"
    )
    assert code == 0, err or out
    dest = games_dir / "dev_pass"
    _rewrite_scaffold_init(dest)
    harness = await boot(
        plugins={"dev_pass": dest},
        games={"dev_pass": {"enabled": True}},
    )
    thread = await start_match(
        harness, "dev_pass", creator=harness.alice, joiners=[harness.bob]
    )
    await harness.wait_for(
        lambda: any(
            b.source == "pass" and not b.disabled
            for m in harness.thread_messages(thread.id)
            for b in buttons(m)
        ),
        message="scaffolded Pass control never appeared",
    )
    for user in (harness.alice, harness.bob):
        board = find_message(harness.thread_messages(thread.id), button_label="Pass")
        try:
            await user.click(board, source="pass")
        except AssertionError:
            continue
        live = await harness.match_row(thread_id=thread.id)
        if live is not None and live["status"] != "live":
            break

    async def _done() -> bool:
        live = await harness.match_row(thread_id=thread.id)
        return live is not None and live["status"] != "live"

    await harness.wait_for(
        _done, timeout=8.0, message="scaffolded match never finished"
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    assert row["status"] == "completed"
    assert row["game_key"] == "dev_pass"
    replay = await harness.alice.slash(
        "strife", subcommand="replay", match=row["code"], channel=thread.id
    )
    blob = _slash_blob(harness.alice, replay)
    assert row["code"] in blob
    assert harness.shows(blob, "replay.action_label") or harness.shows(
        blob, "replay.title", code=row["code"]
    )


async def test_live_host_game_end_timeout_replay(boot) -> None:
    harness = await boot(
        defaults={
            "turn_timeout_seconds": 1,
            "turn_warning_seconds": 1,
            "turn_timeout_consequence": "game_ends",
        },
        games={
            "tictactoe": {
                "turn_timeout_seconds": 1,
                "turn_timeout_consequence": "game_ends",
                "settings_overrides": {"first_move": "creator"},
            }
        },
    )
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )

    async def _done() -> bool:
        live = await harness.match_row(thread_id=thread.id)
        return live is not None and live["status"] != "live"

    await harness.wait_for(
        _done, timeout=8.0, message="game_ends timeout never finished"
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    assert row["status"] == "abandoned"
    sources = [m["source"] for m in await harness.moves(row["id"])]
    assert "game_end" in sources
    replay = await harness.alice.slash(
        "strife", subcommand="replay", match=row["code"], channel=thread.id
    )
    blob = _slash_blob(harness.alice, replay)
    assert row["code"] in blob
    assert harness.shows(blob, "replay.title", code=row["code"]) or harness.shows(
        blob, "replay.action_label"
    )


async def test_live_host_forfeit_and_bot_takeover_replay(boot) -> None:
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
        moves = await harness.moves(row["id"])
        return any(m["source"] == "bot_takeover" for m in moves)

    await harness.wait_for(_taken, timeout=8.0, message="bot takeover never logged")
    result = await harness.bob.slash("strife", subcommand="forfeit", channel=thread.id)
    assert harness.t("match.forfeited") in _slash_blob(harness.bob, result)

    async def _done() -> bool:
        live = await harness.match_row(match_id=row["id"])
        return live is not None and live["status"] != "live"

    await harness.wait_for(
        _done, timeout=8.0, message="forfeit after takeover never ended"
    )
    finished = await harness.match_row(match_id=row["id"])
    assert finished is not None
    sources = [m["source"] for m in await harness.moves(row["id"])]
    assert "bot_takeover" in sources
    assert "forfeit" in sources or "game_end" in sources
    replay = await harness.alice.slash(
        "strife",
        subcommand="replay",
        match=finished["code"],
        channel=harness.games_channel_id,
    )
    blob = _slash_blob(harness.alice, replay)
    assert finished["code"] in blob
    assert harness.shows(blob, "replay.notice_bot_takeover") or "bot" in blob.lower()


async def test_live_window_timeout_then_replay(boot) -> None:
    harness = await boot(
        defaults={
            "turn_timeout_seconds": 1,
            "turn_warning_seconds": 1,
        },
        games={"spyfall": {"turn_timeout_seconds": 1}},
    )
    thread = await start_match(
        harness,
        "spyfall",
        creator=harness.alice,
        joiners=[harness.bob, harness.carol],
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None

    async def _window() -> bool:
        moves = await harness.moves(row["id"])
        return any(
            m["source"] == "timeout" and (m["arguments"] or {}).get("until") == "any"
            for m in moves
        )

    await harness.wait_for(
        _window, timeout=8.0, message="until=any window timeout never logged"
    )
    result = await harness.alice.slash(
        "strife", subcommand="forfeit", channel=thread.id
    )
    assert harness.t("match.forfeited") in _slash_blob(harness.alice, result)

    async def _done() -> bool:
        live = await harness.match_row(match_id=row["id"])
        return live is not None and live["status"] != "live"

    await harness.wait_for(
        _done, timeout=8.0, message="spyfall never finished after forfeit"
    )
    finished = await harness.match_row(match_id=row["id"])
    assert finished is not None
    replay = await harness.alice.slash(
        "strife", subcommand="replay", match=finished["code"]
    )
    blob = _slash_blob(harness.alice, replay)
    assert finished["code"] in blob


async def test_restart_preloads_empty_then_nonempty_match_log(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    assert row["status"] == "live"
    tile_moves = [
        m
        for m in await harness.moves(row["id"])
        if str(m["source"]).startswith("tile_")
    ]
    assert tile_moves == []
    await harness.restart()
    await harness.settle()

    def _board() -> dict[str, Any] | None:
        for message in reversed(harness.thread_messages(thread.id)):
            tiles = [
                b for b in buttons(message) if (b.source or "").startswith("tile_")
            ]
            if len(tiles) == 9:
                return message
        return None

    await harness.wait_for(
        lambda: (
            _board() is not None
            and any(
                (b.source or "").startswith("tile_") and not b.disabled
                for b in buttons(_board() or {})
            )
        ),
        timeout=12.0,
        message="board missing after empty-log resume",
    )
    board = _board()
    assert board is not None
    tile = tile_button(board, 0, 0)
    await harness.alice.click(board, custom_id=tile.custom_id)

    async def _has_tile() -> bool:
        return any(
            str(m["source"]).startswith("tile_") for m in await harness.moves(row["id"])
        )

    await harness.wait_for(_has_tile, message="tile move never persisted")
    await harness.restart()
    live = await harness.match_row(match_id=row["id"])
    assert live is not None
    assert live["status"] == "live"
    persisted = [
        m
        for m in await harness.moves(row["id"])
        if str(m["source"]).startswith("tile_")
    ]
    assert persisted
    await harness.wait_for(
        lambda: (
            _board() is not None
            and any(
                (b.source or "").startswith("tile_") and not b.disabled
                for b in buttons(_board() or {})
            )
        ),
        message="board not clickable after nonempty-log resume",
    )
    board = _board()
    assert board is not None
    next_tile = tile_button(board, 1, 0)
    await harness.bob.click(board, custom_id=next_tile.custom_id)
    live = await harness.match_row(match_id=row["id"])
    assert live is not None and live["status"] == "live"
    sources = [m["source"] for m in await harness.moves(row["id"])]
    assert "tile_00" in sources
    assert "tile_10" in sources


# --- strife/__main__.py -----------------------------------------------------


def _restore_logging() -> None:
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(logging.WARNING)


def test_main_wires_settings_logging_and_start(monkeypatch) -> None:
    import strife.__main__ as strife_main

    get_settings.cache_clear()
    monkeypatch.setenv("STRIFE_DISCORD_TOKEN", "test-token")
    monkeypatch.setenv(
        "STRIFE_DATABASE_URL", "postgresql://unused:unused@127.0.0.1:1/unused"
    )
    monkeypatch.setenv("STRIFE_LOG_LEVEL", "WARNING")
    monkeypatch.setenv("STRIFE_SYNC_ON_START", "false")
    monkeypatch.setenv("STRIFE_SYNC_PLUGIN_DEPS", "false")
    get_settings.cache_clear()

    started: list[str] = []
    closes: list[str] = []
    signals_seen: list[int] = []

    async def _start(self, token: str, **kwargs: Any) -> None:
        started.append(token)
        loop = asyncio.get_running_loop()
        registered = getattr(loop, "_signal_handlers", {})
        signals_seen.extend(int(sig) for sig in registered)
        handle = registered[signal.SIGINT]
        handle._callback(*handle._args)
        handle._callback(*handle._args)

    async def _close(self) -> None:
        closes.append("close")

    monkeypatch.setattr("strife.bot.StrifeBot.start", _start)
    monkeypatch.setattr("strife.bot.StrifeBot.close", _close)
    try:
        strife_main.main()
    finally:
        get_settings.cache_clear()
        _restore_logging()
    assert started == ["test-token"]
    assert closes
    assert logging.getLogger().level == logging.WARNING
    assert int(signal.SIGINT) in signals_seen
    assert int(signal.SIGTERM) in signals_seen


def test_main_missing_token_exits(monkeypatch) -> None:
    import strife.__main__ as strife_main

    get_settings.cache_clear()

    def _missing() -> Settings:
        return Settings(_env_file=None)

    monkeypatch.setattr(strife_main, "get_settings", _missing)
    with pytest.raises(ValidationError) as err:
        strife_main.main()
    assert "discord_token" in str(err.value).lower()
    get_settings.cache_clear()
    _restore_logging()
