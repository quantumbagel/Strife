"""End-to-end coverage of game bots: lobby seating, play, takeover, and invalid moves."""

from __future__ import annotations

import asyncio
import random
from pathlib import Path
from typing import Any

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import (
    apply_lobby_settings,
    click_tile,
    open_settings,
    open_settings_tab,
    play_until_finished,
    start_match,
)
from tests.harness.render import (
    all_public_text,
    buttons,
    describe,
    find_board,
    find_lobby,
    find_message,
    private_blob,
    refresh_message,
    selects,
    tile_button,
)
from tests.harness.users import FakeUser

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

_FINISHED_RESULTS = frozenset({"win", "loss", "draw"})


def _slow_games(game_key: str) -> dict[str, dict] | None:
    """Longer until=any / chess clocks so bots can act before AFK abandon."""
    if game_key == "spyfall":
        return {"spyfall": {"turn_timeout_seconds": 45}}
    if game_key == "chess":
        return {"chess": {"turn_timeout_seconds": 45}}
    return None


# Min-table: 1 human + enough bots to start. Settings keep games short.
_MIN_TABLE: dict[str, dict[str, Any]] = {
    "tictactoe": {"bots": 1, "settings": None, "budget": 18, "steps": 40},
    "connect_four": {"bots": 1, "settings": None, "budget": 22, "steps": 50},
    "chess": {
        "bots": 1,
        "settings": {"color": "black"},
        "budget": 240,
        "steps": 600,
    },
    "coup": {"bots": 1, "settings": None, "budget": 45, "steps": 250},
    "liars_dice": {
        "bots": 1,
        "settings": {"dice_count": 2},
        "budget": 22,
        "steps": 80,
    },
    "spyfall": {"bots": 2, "settings": None, "budget": 150, "steps": 80},
    "mafia": {
        "bots": 5,
        "settings": {
            "mafia_count": 1,
            "enable_doctor": True,
            "enable_detective": True,
        },
        "budget": 32,
        "steps": 80,
    },
}

_MAX_TABLE: dict[str, dict[str, Any]] = {
    "liars_dice": {"bots": 5, "settings": {"dice_count": 2}, "budget": 32},
    "spyfall": {"bots": 7, "settings": None, "budget": 150},
    "coup": {"bots": 5, "settings": None, "budget": 50},
    "mafia": {"bots": 11, "settings": {"mafia_count": 1}, "budget": 40},
}

_FAULTY_TOML = """\
key = "faulty"
version = "1.0.0"
platform_version = "3.0.0"
dependencies = []
"""

_FAULTY_INIT = "from .game import Faulty\nGAME = Faulty\n"

_FAULTY_GAME = r"""
from strife.engine import (
    BotRequest,
    BotSpec,
    GameContext,
    GameOutcome,
    Move,
    PlayerCount,
    PlayerOrder,
    Result,
    TurnBasedGame,
    game_metadata_from,
)
from strife.engine.log import LogEntryKind
from strife.presentation.components import (
    ActionRow,
    Button,
    ButtonStyle,
    DescribedSelect,
    LayoutView,
    Select,
    SelectChoice,
)
from strife.presentation.game_ui import action_status, add_controls, game_container


@game_metadata_from(
    key="faulty",
    name="Faulty Bots",
    summary="Plugin whose bots can return illegal moves.",
    description="Used by e2e tests to exercise bot-move validation.",
    player_count=PlayerCount(fixed=2),
    player_order=PlayerOrder.CREATOR_FIRST,
    bots=(
        BotSpec("ok", "Legal go"),
        BotSpec("bad_source", "Disallowed source"),
        BotSpec("wrong_seat", "Wrong actor seat"),
        BotSpec("system_src", "Reserved system source"),
        BotSpec("nongame", "Non-game kind"),
        BotSpec("bad_form", "Illegal form choice"),
        BotSpec("bad_multi", "Multi form too short"),
        BotSpec("bad_shape", "Single form given a list"),
        BotSpec("crash", "Raises"),
    ),
)
class Faulty(TurnBasedGame):
    def __init__(self, players, settings, rng):
        super().__init__(players, settings, rng)
        self.current = 0
        self.turns = 0

    def apply_move(self, move: Move) -> None:
        if move.source == "go":
            self.advance()
            self.turns += 1

    def on_timeout(self, move: Move) -> None:
        self.advance()
        self.turns += 1

    def render(self, ctx: GameContext, *, lead=None, prefix_emoji=None) -> LayoutView:
        view = LayoutView()
        container = game_container(
            ctx,
            lead=lead or action_status(ctx, self.players[self.current]),
            prefix_emoji=prefix_emoji,
        )
        row = ActionRow()
        row.add_button(Button(source="go", label="Go", style=ButtonStyle.PRIMARY))
        add_controls(container, ctx, row)
        container.add_described_select(
            DescribedSelect(
                description="Attach a color to the next go.",
                select=Select(
                    source="color",
                    placeholder="Color",
                    form=True,
                    choices=[
                        SelectChoice(label="Red", value="red"),
                        SelectChoice(label="Blue", value="blue", default=True),
                    ],
                ),
            )
        )
        container.add_described_select(
            DescribedSelect(
                description="Pick two tags.",
                select=Select(
                    source="picks",
                    placeholder="Tags",
                    form=True,
                    min_values=2,
                    max_values=2,
                    choices=[
                        SelectChoice(label="A", value="a", default=True),
                        SelectChoice(label="B", value="b", default=True),
                        SelectChoice(label="C", value="c"),
                    ],
                ),
            )
        )
        view.add_container(container)
        return view

    async def play(self, ctx: GameContext) -> GameOutcome:
        while self.turns < len(self.players):
            await self.take_turn(ctx, {"go"})
        return GameOutcome(
            results={p.seat: Result.WIN for p in self.players},
            summary={"turns": self.turns},
            description="faulty finished",
            player_descriptions={p.seat: "Done" for p in self.players},
        )

    async def bot_move(self, request: BotRequest) -> Move:
        seat = request.seat
        mode = request.difficulty
        if mode == "crash":
            raise RuntimeError("deliberate bot crash")
        if mode == "wrong_seat":
            return Move(actor_seat=seat + 1, source="go", args={})
        if mode == "nongame":
            return Move(
                actor_seat=seat, source="go", args={}, kind=LogEntryKind.SYSTEM
            )
        if mode == "system_src":
            return Move(actor_seat=seat, source="timeout", args={})
        if mode == "bad_source":
            return Move(actor_seat=seat, source="nope", args={})
        if mode == "bad_form":
            return Move(actor_seat=seat, source="go", args={"color": "green"})
        if mode == "bad_multi":
            return Move(actor_seat=seat, source="go", args={"picks": ["a"]})
        if mode == "bad_shape":
            return Move(
                actor_seat=seat, source="go", args={"color": ["red", "blue"]}
            )
        return Move(actor_seat=seat, source="go", args={})
"""


def _write_faulty(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "plugin.toml").write_text(_FAULTY_TOML, encoding="utf-8")
    (dest / "__init__.py").write_text(_FAULTY_INIT, encoding="utf-8")
    (dest / "game.py").write_text(_FAULTY_GAME, encoding="utf-8")


async def _add_bots_via_ui(
    creator: FakeUser, lobby: dict[str, Any], difficulty: str, count: int
) -> dict[str, Any]:
    view = await open_settings(creator, lobby)
    view = await open_settings_tab(creator, view, "general")
    for _ in range(count):
        view = creator.harness.discord.get_message(int(view["id"])) or view
        bot_select = next(
            (
                sel
                for sel in selects(view)
                if sel.source == "bot_add" and not sel.disabled
            ),
            None,
        )
        if bot_select is None:
            raise AssertionError(
                f"no bot_add select for difficulty {difficulty!r}:\n{describe(view)}"
            )
        values = {value for _label, value in bot_select.options}
        if difficulty not in values:
            raise AssertionError(
                f"difficulty {difficulty!r} not in bot_add options {sorted(values)}"
            )
        await creator.select(view, [difficulty], source="bot_add")
    return refresh_message(creator.harness, lobby)


async def _add_bots_via_slash(creator: FakeUser, difficulty: str, count: int) -> None:
    remaining = int(count)
    while remaining > 0:
        chunk = min(5, remaining)
        result = await creator.slash(
            "strife",
            "bot add",
            difficulty=difficulty,
            number=chunk,
        )
        blob = result.text()
        assert creator.harness.shows(blob, "lobby.bot_added", count=chunk), blob
        remaining -= chunk


async def _start_bot_match(
    harness: BotHarness,
    game_key: str,
    *,
    difficulty: str,
    n_bots: int,
    settings: dict[str, Any] | None = None,
    via: str = "ui",
) -> Any:
    """Open /play, seat bots at *difficulty* through the lobby, ready, return the thread."""
    channel_id = harness.games_channel_id
    before_threads = {
        ch.id
        for ch in harness.discord.channels.values()
        if ch.parent_id == channel_id and ch.type in (10, 11, 12)
    }
    await harness.alice.slash("play", game=game_key, channel=channel_id)
    await harness.wait_for(
        lambda: any(
            b.source == "join"
            for m in harness.discord.messages_in(channel_id)
            for b in buttons(m)
        ),
        timeout=8.0,
        message=f"new lobby for {game_key} was not posted",
    )
    lobby = find_lobby(harness, source="join", channel_id=channel_id)
    if via == "slash":
        await _add_bots_via_slash(harness.alice, difficulty, n_bots)
        lobby = refresh_message(harness, lobby)
    else:
        lobby = await _add_bots_via_ui(harness.alice, lobby, difficulty, n_bots)
    if settings:
        lobby = await apply_lobby_settings(harness.alice, lobby, settings)
    lobby = refresh_message(harness, lobby)
    await harness.alice.click(lobby, source="ready")
    await harness.wait_for(
        lambda: any(
            ch.id not in before_threads
            and ch.parent_id == channel_id
            and ch.type in (10, 11, 12)
            for ch in harness.discord.channels.values()
        ),
        timeout=12.0,
        message=f"game thread was not created for {game_key} bots={n_bots}",
    )
    thread = harness.discord.newest_thread(channel_id)
    if thread is None:
        raise AssertionError(f"no game thread after starting {game_key}")
    return thread


def _find_enabled_button(
    harness: BotHarness, thread_id: int, source: str
) -> tuple[dict[str, Any], Any] | None:
    for message in reversed(harness.thread_messages(thread_id)):
        for button in buttons(message):
            if button.source == source and not button.disabled and button.custom_id:
                return message, button
    return None


def _find_select(message: dict[str, Any], source: str):
    return next(
        (
            sel
            for sel in selects(message)
            if sel.source == source and not sel.disabled and sel.options
        ),
        None,
    )


async def _player_rows(harness: BotHarness, match_id: int) -> list[Any]:
    return await harness.db.fetch(
        "SELECT user_id, seat_index, is_bot, bot_difficulty, result, display_name "
        "FROM match_players WHERE match_id = $1 ORDER BY seat_index",
        match_id,
    )


def _find_enabled_select(
    harness: BotHarness, thread_id: int, source: str
) -> tuple[dict[str, Any], Any] | None:
    for message in reversed(harness.thread_messages(thread_id)):
        sel = _find_select(message, source)
        if sel is not None:
            return message, sel
    return None


async def _play_spyfall_with_bots(
    harness: BotHarness, thread_id: int, *, budget_seconds: float
) -> int:
    """Drive spyfall vs bots: spy guesses, villagers accuse, everyone votes guilty."""
    row = await harness.match_row(thread_id=thread_id)
    if row is None:
        raise AssertionError("no spyfall match row")
    match_id = int(row["id"])
    human = harness.alice

    def _role_ready() -> bool:
        blob = private_blob(human).lower()
        return "you are the spy" in blob or "secret location" in blob

    await harness.wait_for(
        _role_ready, timeout=8.0, message="spyfall role DM never arrived"
    )
    is_spy = "you are the spy" in private_blob(human).lower()
    session = (
        harness.bot.sessions.get_game(int(thread_id)) if harness.bot.sessions else None
    )
    game = getattr(session, "game", None)
    rng = getattr(game, "bot_rng", None)
    if rng is not None:
        # Villager bots otherwise vote guilty only 60% — unanimous fail loops forever.
        rng.random = lambda: 0.0
    accused = False
    guessed = False
    deadline = asyncio.get_running_loop().time() + budget_seconds
    while asyncio.get_running_loop().time() < deadline:
        live = await harness.match_row(match_id=match_id)
        if live is None or live["status"] != "live":
            return match_id
        vote = _find_enabled_button(harness, thread_id, "vote_guilty")
        if vote is not None:
            try:
                await human.click(vote[0], source="vote_guilty")
            except AssertionError:
                pass
            await harness.settle()
            continue
        if is_spy and not guessed:
            loc = _find_enabled_select(harness, thread_id, "location")
            if loc is not None:
                message, sel = loc
                try:
                    await human.select(message, [sel.options[0][1]], source="location")
                except AssertionError:
                    pass
            guess = _find_enabled_button(harness, thread_id, "guess_location")
            if guess is not None:
                try:
                    await human.click(guess[0], source="guess_location")
                    guessed = True
                except AssertionError:
                    pass
                await harness.settle()
                continue
        if not is_spy and not accused:
            target = _find_enabled_select(harness, thread_id, "target")
            if target is not None:
                message, sel = target
                others = [
                    value
                    for label, value in sel.options
                    if human.name not in label and value
                ]
                pick = others[0] if others else sel.options[0][1]
                try:
                    await human.select(message, [pick], source="target")
                except AssertionError:
                    pass
            acc = _find_enabled_button(harness, thread_id, "accuse")
            if acc is not None:
                try:
                    await human.click(acc[0], source="accuse")
                    accused = True
                except AssertionError:
                    pass
                await harness.settle()
                continue
        await harness.settle()
        await asyncio.sleep(0.25)
    raise AssertionError(
        f"spyfall vs bots still live after {budget_seconds:.0f}s\n"
        + "\n---\n".join(describe(m) for m in harness.thread_messages(thread_id))
    )


async def _play_api_test(harness: BotHarness, thread_id: int) -> int:
    """Drive API Test phases by source: next, vote, confirm secret, finish."""
    row = await harness.match_row(thread_id=thread_id)
    assert row is not None
    match_id = int(row["id"])

    async def _done() -> bool:
        live = await harness.match_row(match_id=match_id)
        return live is not None and live["status"] != "live"

    for _ in range(20):
        if await _done():
            return match_id
        nxt = _find_enabled_button(harness, thread_id, "btn_next_1")
        if nxt is not None:
            try:
                await harness.alice.click(nxt[0], source="btn_next_1")
            except AssertionError:
                pass
            await harness.settle()
            continue
        vote = _find_enabled_select(harness, thread_id, "vote_input")
        if vote is not None:
            message, sel = vote
            choice = next((v for _l, v in sel.options), None)
            if choice is not None:
                try:
                    await harness.alice.select(message, [choice], source="vote_input")
                except AssertionError:
                    pass
            await harness.settle()
            continue
        finish = _find_enabled_button(harness, thread_id, "btn_finish")
        if finish is not None:
            try:
                await harness.alice.click(finish[0], source="btn_finish")
            except AssertionError:
                pass
            await harness.settle()
            continue
        confirm = _find_enabled_button(harness, thread_id, "btn_confirm_secret")
        if confirm is not None:
            try:
                await harness.alice.click(confirm[0], source="btn_confirm_secret")
            except AssertionError:
                pass
            try:
                await harness.wait_for(
                    lambda: (
                        _find_enabled_button(harness, thread_id, "btn_finish")
                        is not None
                    ),
                    timeout=12.0,
                    message="API Test never left the private-secret phase",
                )
            except AssertionError:
                if await _done():
                    return match_id
                await harness.settle()
            continue
        await harness.settle()
    if await _done():
        return match_id
    raise AssertionError(
        "API Test still live after phase clicks\n"
        + "\n---\n".join(describe(m) for m in harness.thread_messages(thread_id))
    )


async def _assert_replay(harness: BotHarness, code: str) -> None:
    result = await harness.alice.slash(
        "strife", subcommand="replay", match=code, channel=harness.games_channel_id
    )
    blob = result.text()
    assert code in blob, blob or "(empty replay response)"


async def _assert_bot_match_finished(
    harness: BotHarness,
    match_id: int,
    *,
    difficulty: str,
    n_bots: int,
) -> Any:
    row = await harness.match_row(match_id=match_id)
    assert row is not None
    assert row["status"] == "completed", row["status"]
    players = await _player_rows(harness, match_id)
    bots = [p for p in players if p["is_bot"]]
    humans = [p for p in players if not p["is_bot"]]
    assert len(bots) == n_bots, players
    assert len(humans) == 1
    assert humans[0]["user_id"] == harness.alice.id
    for bot in bots:
        assert bot["user_id"] is None
        assert bot["bot_difficulty"] == difficulty
        assert (bot["display_name"] or "").startswith(f"Bot-{difficulty}-")
    for player in players:
        assert player["result"] in _FINISHED_RESULTS, player
    await _assert_replay(harness, row["code"])
    return row


def _declared_difficulties(harness: BotHarness, game_key: str) -> tuple[str, ...]:
    registry = harness.bot.game_registry
    assert registry is not None
    return tuple(spec.difficulty for spec in registry.metadata(game_key).bots)


def _c4_board(harness: BotHarness, thread_id: int) -> dict[str, Any]:
    return find_board(harness, thread_id, source_prefix="col_")


@pytest.mark.timeout(420)
@pytest.mark.parametrize("game_key", list(_MIN_TABLE))
async def test_one_human_plus_bots_each_declared_difficulty(
    boot, game_key: str
) -> None:
    harness = await boot(games=_slow_games(game_key))
    spec = _MIN_TABLE[game_key]
    difficulties = _declared_difficulties(harness, game_key)
    assert difficulties, f"{game_key} declares no bot difficulties"
    for difficulty in difficulties:
        thread = await _start_bot_match(
            harness,
            game_key,
            difficulty=difficulty,
            n_bots=int(spec["bots"]),
            settings=spec["settings"],
        )
        row = await harness.match_row(thread_id=thread.id)
        assert row is not None and row["status"] == "live"
        if game_key == "spyfall":
            match_id = await _play_spyfall_with_bots(
                harness,
                thread.id,
                budget_seconds=float(spec["budget"]),
            )
        else:
            match_id = await play_until_finished(
                harness,
                thread_id=thread.id,
                humans=[harness.alice],
                rng=random.Random(f"{game_key}:{difficulty}"),
                budget_seconds=float(spec["budget"]),
                max_steps=int(spec["steps"]),
            )
        finished = await _assert_bot_match_finished(
            harness,
            match_id,
            difficulty=difficulty,
            n_bots=int(spec["bots"]),
        )
        moves = await harness.moves(match_id)
        if game_key == "chess":
            bot_seats = {
                int(p["seat_index"])
                for p in await _player_rows(harness, match_id)
                if p["is_bot"]
            }
            bot_plies = [
                m
                for m in moves
                if m["actor_seat"] in bot_seats
                and m["kind"] == "game"
                and m["source"] not in {"forfeit", "timeout"}
            ]
            assert bot_plies, "chess bot never produced a game move"
        else:
            game_moves = [m for m in moves if m["kind"] == "game"]
            assert game_moves, f"{game_key} finished with no game moves"
        assert finished["game_key"] == game_key


@pytest.mark.timeout(240)
@pytest.mark.parametrize("game_key", list(_MAX_TABLE))
async def test_bot_heavy_max_table_finishes(boot, game_key: str) -> None:
    spec = _MAX_TABLE[game_key]
    harness = await boot(games=_slow_games(game_key))
    difficulties = _declared_difficulties(harness, game_key)
    difficulty = difficulties[0]
    n_bots = int(spec["bots"])
    registry = harness.bot.game_registry
    assert registry is not None
    maximum = registry.metadata(game_key).player_count.max_players
    assert maximum == n_bots + 1, (game_key, maximum, n_bots)
    thread = await _start_bot_match(
        harness,
        game_key,
        difficulty=difficulty,
        n_bots=n_bots,
        settings=spec["settings"],
        via="slash",
    )
    if game_key == "spyfall":
        match_id = await _play_spyfall_with_bots(
            harness,
            thread.id,
            budget_seconds=float(spec["budget"]),
        )
    else:
        match_id = await play_until_finished(
            harness,
            thread_id=thread.id,
            humans=[harness.alice],
            rng=random.Random(f"max:{game_key}"),
            budget_seconds=float(spec["budget"]),
            max_steps=280,
        )
    await _assert_bot_match_finished(
        harness,
        match_id,
        difficulty=difficulty,
        n_bots=n_bots,
    )
    game_moves = [m for m in await harness.moves(match_id) if m["kind"] == "game"]
    assert game_moves, f"{game_key} max table finished with no game moves"


@pytest.mark.timeout(90)
async def test_api_test_game_bots_play_all_phases(boot) -> None:
    harness = await boot(games={"test": {"enabled": True}})
    difficulties = _declared_difficulties(harness, "test")
    assert difficulties == ("easy",)
    thread = await _start_bot_match(
        harness, "test", difficulty="easy", n_bots=3, via="ui"
    )
    match_id = await _play_api_test(harness, thread.id)
    row = await _assert_bot_match_finished(
        harness, match_id, difficulty="easy", n_bots=3
    )
    outcome = row["outcome"] or {}
    summary = outcome.get("summary") if isinstance(outcome, dict) else None
    if summary is None:
        summary = {}
    assert summary.get("verified") is True, outcome
    blob = all_public_text(harness, thread.id)
    assert "verified" in blob.lower()
    replay = await harness.alice.slash(
        "strife",
        subcommand="replay",
        match=row["code"],
        channel=harness.games_channel_id,
    )
    replay_blob = replay.text()
    assert row["code"] in replay_blob
    secrets = summary.get("secrets") or {}
    if secrets:
        view = replay.view()
        blob = replay_blob
        for _ in range(16):
            lowered = blob.lower()
            if any(str(word).lower() in lowered for word in secrets.values()):
                break
            nxt = next(
                (
                    b
                    for b in buttons(view)
                    if b.source == "next" and not b.disabled and b.custom_id
                ),
                None,
            )
            if nxt is None:
                raise AssertionError(blob)
            stepped = await harness.alice.click(view, source="next")
            view = stepped.view()
            blob = stepped.text()
        else:
            raise AssertionError(blob)

    forfeited = await _start_bot_match(
        harness, "test", difficulty="easy", n_bots=1, via="slash"
    )
    forfeit_row = await harness.match_row(thread_id=forfeited.id)
    assert forfeit_row is not None and forfeit_row["status"] == "live"
    forfeit_id = int(forfeit_row["id"])
    await harness.alice.slash("strife", subcommand="forfeit", channel=forfeited.id)

    async def _forfeit_done() -> bool:
        live = await harness.match_row(match_id=forfeit_id)
        return live is not None and live["status"] != "live"

    await harness.wait_for(
        _forfeit_done, timeout=10.0, message="API Test forfeit never ended the match"
    )
    ended = await harness.match_row(match_id=forfeit_id)
    assert ended is not None
    assert ended["status"] == "abandoned", ended["status"]


@pytest.mark.timeout(90)
async def test_slash_bot_add_seats_chosen_difficulty(harness: BotHarness) -> None:
    thread = await _start_bot_match(
        harness, "tictactoe", difficulty="hard", n_bots=1, via="slash"
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    players = await _player_rows(harness, row["id"])
    bots = [p for p in players if p["is_bot"]]
    assert len(bots) == 1
    assert bots[0]["bot_difficulty"] == "hard"
    match_id = await play_until_finished(
        harness,
        thread_id=thread.id,
        humans=[harness.alice],
        rng=random.Random("slash-hard"),
        budget_seconds=30,
        max_steps=40,
    )
    await _assert_bot_match_finished(harness, match_id, difficulty="hard", n_bots=1)


@pytest.mark.timeout(90)
async def test_timeout_bot_takeover_plays_to_end(boot) -> None:
    turn_timeout = 3
    harness = await boot(
        defaults={
            "turn_timeout_seconds": turn_timeout,
            "turn_warning_seconds": 1,
        },
        games={"tictactoe": {"turn_timeout_seconds": turn_timeout}},
    )
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    alice_seat = seats[harness.alice.id]

    async def _taken_over() -> bool:
        moves = await harness.moves(match_id)
        return any(m["source"] == "bot_takeover" for m in moves)

    await harness.wait_for(
        _taken_over,
        timeout=turn_timeout + 8.0,
        message="alice was never replaced by a bot",
    )
    header = all_public_text(harness, thread.id)
    assert harness.shows(header, "lobby.timeout_consequence_bot_takeover"), header
    await play_until_finished(
        harness,
        thread_id=thread.id,
        humans=[harness.bob],
        rng=random.Random(1),
        budget_seconds=30,
        max_steps=80,
    )
    finished = await harness.match_row(match_id=match_id)
    assert finished is not None
    assert finished["status"] == "completed", finished["status"]
    players = {
        int(p["user_id"]): p
        for p in await _player_rows(harness, match_id)
        if p["user_id"]
    }
    assert players[harness.alice.id]["is_bot"] is False
    takeover_tiles = [
        m
        for m in await harness.moves(match_id)
        if str(m["source"]).startswith("tile_") and m["actor_seat"] == alice_seat
    ]
    assert takeover_tiles, "taken-over seat never placed a tile"
    await _assert_replay(harness, finished["code"])


@pytest.mark.timeout(90)
async def test_tictactoe_medium_takes_center_then_blocks(harness: BotHarness) -> None:
    thread = await _start_bot_match(harness, "tictactoe", difficulty="medium", n_bots=1)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    board = await click_tile(harness.alice, board, 0, 0)

    async def _bot_replied(source: str) -> bool:
        moves = await harness.moves(match_id)
        return any(m["source"] == source and m["kind"] == "game" for m in moves)

    await harness.wait_for(
        lambda: _bot_replied("tile_11"),
        timeout=8.0,
        message="medium bot did not take the open center",
    )
    board = harness.discord.get_message(int(board["id"])) or find_board(
        harness, thread.id, source_prefix="tile_", count=9
    )
    center = tile_button(board, 1, 1)
    assert center.disabled
    board = await click_tile(harness.alice, board, 1, 0)
    await harness.wait_for(
        lambda: _bot_replied("tile_20"),
        timeout=8.0,
        message="medium bot did not block the open top-row threat",
    )
    sources = [
        m["source"] for m in await harness.moves(match_id) if m["kind"] == "game"
    ]
    assert "tile_11" in sources
    assert "tile_20" in sources


@pytest.mark.timeout(90)
async def test_connect_four_medium_prefers_center(harness: BotHarness) -> None:
    thread = await _start_bot_match(
        harness, "connect_four", difficulty="medium", n_bots=1
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    bot_seat = next(
        int(p["seat_index"])
        for p in await _player_rows(harness, match_id)
        if p["is_bot"]
    )
    await harness.settle()
    opening = [
        m
        for m in await harness.moves(match_id)
        if m["kind"] == "game" and str(m["source"]).startswith("col_")
    ]
    if not opening:
        board = _c4_board(harness, thread.id)
        await harness.alice.click(board, source="col_0")

    async def _bot_moved() -> bool:
        rows = await harness.moves(match_id)
        return any(
            m["kind"] == "game"
            and m["actor_seat"] == bot_seat
            and str(m["source"]).startswith("col_")
            for m in rows
        )

    await harness.wait_for(
        _bot_moved,
        timeout=8.0,
        message="medium connect-four bot never dropped a disc",
    )
    bot_first = next(
        m
        for m in await harness.moves(match_id)
        if m["kind"] == "game" and m["actor_seat"] == bot_seat
    )
    assert bot_first["source"] == "col_3", bot_first["source"]


@pytest.mark.timeout(90)
async def test_misbehaving_plugin_bot_becomes_timeout_not_illegal_move(boot) -> None:
    harness = await boot(
        plugins={"faulty": _write_faulty},
        games={"faulty": {"enabled": True}},
    )
    cases = (
        ("ok", False),
        ("bad_source", True),
        ("wrong_seat", True),
        ("system_src", True),
        ("nongame", True),
        ("bad_form", True),
        ("bad_multi", True),
        ("bad_shape", True),
        ("crash", True),
    )
    for difficulty, expect_timeout in cases:
        thread = await _start_bot_match(
            harness, "faulty", difficulty=difficulty, n_bots=1
        )
        row = await harness.match_row(thread_id=thread.id)
        assert row is not None
        match_id = int(row["id"])
        board = find_message(harness.thread_messages(thread.id), source="go")
        await harness.alice.click(board, source="go")

        async def _done(*, mid: int = match_id) -> bool:
            live = await harness.match_row(match_id=mid)
            return live is not None and live["status"] != "live"

        await harness.wait_for(
            _done,
            timeout=10.0,
            message=f"faulty/{difficulty} never finished after the human go",
        )
        finished = await harness.match_row(match_id=match_id)
        assert finished is not None
        assert finished["status"] == "completed", (difficulty, finished["status"])
        moves = await harness.moves(match_id)
        bot_seat = next(
            int(p["seat_index"])
            for p in await _player_rows(harness, match_id)
            if p["is_bot"]
        )
        bot_game = [
            m for m in moves if m["actor_seat"] == bot_seat and m["kind"] == "game"
        ]
        bot_timeouts = [
            m for m in moves if m["actor_seat"] == bot_seat and m["source"] == "timeout"
        ]
        illegal = [m for m in bot_game if m["source"] in {"nope", "timeout"}]
        assert illegal == [], (difficulty, illegal)
        if expect_timeout:
            assert bot_timeouts, (difficulty, [(m["source"], m["kind"]) for m in moves])
            assert not any(m["source"] == "go" for m in bot_game), difficulty
        else:
            assert any(m["source"] == "go" for m in bot_game), difficulty
            go = next(m for m in bot_game if m["source"] == "go")
            args = go["arguments"] or {}
            assert args.get("color") == "blue", args
            assert args.get("picks") == ["a", "b"], args
        await _assert_replay(harness, finished["code"])
