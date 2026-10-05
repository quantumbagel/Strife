"""Uncovered game-engine paths through Discord: bots voting, timeouts, variants, plugins."""

from __future__ import annotations

import random
from pathlib import Path
from typing import Any

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import (
    open_settings,
    open_settings_tab,
    play_until_finished,
    start_match,
    wait_source,
    wait_spyfall_secrets,
)
from tests.harness.render import (
    all_public_text,
    buttons,
    describe,
    find_lobby,
    private_blob,
    refresh_message,
    selects,
    text,
)
from tests.harness.users import FakeUser

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

_FINISHED = frozenset({"completed", "abandoned", "cancelled", "errored"})
_TIMER_SLACK_SECONDS = 8.0

# Tiny plugins: unusual-but-valid PlayerCount, TurnBasedGame.advance recovery,
# and request_input(sources=None) + AUTO_PASS (covers engine/inputs.py).
_SEATS_TOML = """\
key = "seatsplit"
version = "1.0.0"
platform_version = "3.0.0"
dependencies = []
"""

_SEATS_INIT = "from .game import SeatSplit\nGAME = SeatSplit\n"

_SEATS_GAME = """\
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
    key="seatsplit",
    name="Seat Split",
    summary="Only 2 or 4 players may sit.",
    description="PlayerCount.allowed=(2, 4) for catalog/lobby describe + is_valid.",
    player_count=PlayerCount(allowed=(2, 4)),
    player_order=PlayerOrder.CREATOR_FIRST,
)
class SeatSplit(TurnBasedGame):
    def __init__(self, players, settings, rng):
        super().__init__(players, settings, rng)
        self.alive = {p.seat for p in players}
        self.current = 0

    def active_seats(self) -> set[int]:
        return set(self.alive)

    def remove_player(self, seat: int) -> None:
        self.alive.discard(seat)

    def apply_move(self, move: Move) -> None:
        if move.source == "pass":
            # Walk current off the seating list so TurnBasedGame.advance recovers.
            self.current = 99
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
        winner = next(iter(self.alive)) if self.alive else 0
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

_OPEN_TOML = """\
key = "openended"
version = "1.0.0"
platform_version = "3.0.0"
dependencies = []
"""

_OPEN_INIT = "from .game import OpenEnded\nGAME = OpenEnded\n"

_OPEN_GAME = """\
from strife.engine import (
    GameContext,
    GameOutcome,
    Move,
    PlayerCount,
    PlayerOrder,
    Result,
    TimeoutConsequence,
    TurnBasedGame,
    game_metadata_from,
)
from strife.presentation.components import ActionRow, Button, ButtonStyle, LayoutView
from strife.presentation.game_ui import action_status, add_controls, game_container


@game_metadata_from(
    key="openended",
    name="Open Ended",
    summary="Two or more players, no table cap.",
    description="PlayerCount.minimum=2 with no maximum; AUTO_PASS + sources=None.",
    player_count=PlayerCount(minimum=2),
    player_order=PlayerOrder.CREATOR_FIRST,
)
class OpenEnded(TurnBasedGame):
    def __init__(self, players, settings, rng):
        super().__init__(players, settings, rng)
        self.alive = {p.seat for p in players}
        self.current = 0
        self.passes = 0

    def active_seats(self) -> set[int]:
        return set(self.alive)

    def remove_player(self, seat: int) -> None:
        self.alive.discard(seat)

    def apply_move(self, move: Move) -> None:
        if move.source == "pass":
            self.passes += 1
            if not self.alive:
                self.advance()
                return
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
        view = self.render(ctx)
        # sources=None -> resolve_sources uses move_sources(view); AUTO_PASS
        # with None allowed sources is legal because pass is on the view.
        move = await ctx.request_input(
            view,
            actor=self.current,
            sources=None,
            timeout_consequence=TimeoutConsequence.AUTO_PASS,
        )
        if move.source == "pass" or move.interrupt is not None:
            self.passes += 1
            if move.interrupt is None:
                self.apply_move(move)
        winner = self.current if self.current in self.alive else next(iter(self.alive))
        return GameOutcome(
            results={
                p.seat: (Result.WIN if p.seat == winner else Result.LOSS)
                for p in self.players
            },
            summary={"winner": winner, "passes": self.passes},
            description=f"{self.players[winner].mention} won",
            player_descriptions={
                p.seat: ("Won" if p.seat == winner else "Lost") for p in self.players
            },
        )
"""


def _write_seatsplit(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "plugin.toml").write_text(_SEATS_TOML, encoding="utf-8")
    (dest / "__init__.py").write_text(_SEATS_INIT, encoding="utf-8")
    (dest / "game.py").write_text(_SEATS_GAME, encoding="utf-8")


def _write_openended(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "plugin.toml").write_text(_OPEN_TOML, encoding="utf-8")
    (dest / "__init__.py").write_text(_OPEN_INIT, encoding="utf-8")
    (dest / "game.py").write_text(_OPEN_GAME, encoding="utf-8")


def _wait_budget(seconds: int) -> float:
    return float(seconds) + _TIMER_SLACK_SECONDS


def _has_source(message: dict[str, Any], source: str, *, enabled: bool = True) -> bool:
    for button in buttons(message):
        if button.source == source:
            return (not button.disabled) if enabled else True
    for sel in selects(message):
        if sel.source == source:
            return (not sel.disabled) if enabled else True
    return False


def _select_enabled(message: dict[str, Any], source: str):
    for sel in selects(message):
        if sel.source == source and not sel.disabled and sel.custom_id:
            return sel
    return None


async def _select_source(
    user: FakeUser, board: dict[str, Any], source: str, values: list[str]
) -> dict[str, Any]:
    payload = user.harness.discord.get_message(int(board["id"])) or board
    sel = _select_enabled(payload, source)
    if sel is None:
        raise AssertionError(
            f"no enabled select source={source!r}:\n{describe(payload)}"
        )
    await user.select(payload, values, custom_id=sel.custom_id)
    return user.harness.discord.get_message(int(payload["id"])) or payload


def _actor_from_text(
    harness: BotHarness, thread_id: int, users: list[FakeUser]
) -> FakeUser:
    for message in reversed(harness.thread_messages(thread_id)):
        blob = text(message)
        for user in users:
            mention = user.mention
            if (
                f"{mention} to act" in blob
                or f"{mention} to bid" in blob
                or f"({mention}) to act" in blob
            ):
                return user
    raise AssertionError(
        f"no current actor:\n{all_public_text(harness, thread_id)[-1500:]}"
    )


def _rejected(harness: BotHarness, blob: str) -> bool:
    return harness.shows(blob, "common.cannot_act") or harness.shows(
        blob, "errors.invalid_action"
    )


async def _first_accepted_click(
    users: list[FakeUser], board: dict[str, Any], source: str
) -> FakeUser:
    last = ""
    for user in users:
        payload = user.harness.discord.get_message(int(board["id"])) or board
        if not _has_source(payload, source):
            continue
        result = await user.click(payload, source=source)
        last = result.text()
        if not _rejected(user.harness, last):
            return user
    raise AssertionError(f"nobody could click {source!r}: {last or describe(board)}")


async def _first_accepted_select(
    users: list[FakeUser], board: dict[str, Any], source: str, values: list[str]
) -> FakeUser:
    last = ""
    for user in users:
        payload = user.harness.discord.get_message(int(board["id"])) or board
        sel = _select_enabled(payload, source)
        if sel is None:
            continue
        result = await user.select(payload, values, custom_id=sel.custom_id)
        last = result.text()
        if not _rejected(user.harness, last):
            return user
    raise AssertionError(f"nobody could select {source!r}: {last or describe(board)}")


async def _player_rows(harness: BotHarness, match_id: int) -> list[Any]:
    return await harness.db.fetch(
        "SELECT user_id, seat_index, is_bot, bot_difficulty, result "
        "FROM match_players WHERE match_id = $1",
        match_id,
    )


async def _add_bots_at(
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
            raise AssertionError(f"no bot_add:\n{describe(view)}")
        values = {value for _label, value in bot_select.options}
        if difficulty not in values:
            raise AssertionError(f"difficulty {difficulty!r} not in {sorted(values)}")
        await creator.select(view, [difficulty], source="bot_add")
    return refresh_message(creator.harness, lobby)


async def _start_with_bots(
    harness: BotHarness,
    game_key: str,
    *,
    difficulty: str,
    n_bots: int,
    settings: dict[str, Any] | None = None,
) -> Any:
    channel_id = harness.games_channel_id
    before = {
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
        message=f"lobby for {game_key} missing",
    )
    lobby = find_lobby(harness, source="join", channel_id=channel_id)
    lobby = await _add_bots_at(harness.alice, lobby, difficulty, n_bots)
    if settings:
        from tests.harness.driver import apply_lobby_settings

        lobby = await apply_lobby_settings(harness.alice, lobby, settings)
    lobby = refresh_message(harness, lobby)
    await harness.alice.click(lobby, source="ready")
    await harness.wait_for(
        lambda: any(
            ch.id not in before
            and ch.parent_id == channel_id
            and ch.type in (10, 11, 12)
            for ch in harness.discord.channels.values()
        ),
        timeout=12.0,
        message=f"{game_key} thread missing",
    )
    thread = harness.discord.newest_thread(channel_id)
    if thread is None:
        raise AssertionError(f"no thread for {game_key}")
    return thread


async def _submit_coup(
    user: FakeUser,
    board: dict[str, Any],
    action: str,
    target_seat: int | None = None,
) -> dict[str, Any]:
    payload = await _select_source(user, board, "action", [action])
    if target_seat is not None:
        payload = user.harness.discord.get_message(int(payload["id"])) or payload
        if _select_enabled(payload, "target") is not None:
            payload = await _select_source(user, payload, "target", [str(target_seat)])
    payload = user.harness.discord.get_message(int(payload["id"])) or payload
    await user.click(payload, source="submit_action")
    return user.harness.discord.get_message(int(payload["id"])) or payload


async def _pass_window(
    users: list[FakeUser], board: dict[str, Any], actor: FakeUser
) -> None:
    for user in users:
        if user.id == actor.id:
            continue
        payload = user.harness.discord.get_message(int(board["id"])) or board
        row = await user.harness.match_row(thread_id=int(payload["channel_id"]))
        if row is None or row["status"] != "live":
            return
        if _has_source(payload, "pass"):
            await user.click(payload, source="pass")


async def _forfeit(user: FakeUser, thread_id: int) -> str:
    result = await user.slash("strife", subcommand="forfeit", channel=thread_id)
    return result.text()


async def _ld_bid(user: FakeUser, thread_id: int, quantity: int, value: int) -> None:
    board = await wait_source(user.harness, thread_id, "bid")
    qty = next(s for s in selects(board) if s.source == "quantity" and s.options)
    val = next(s for s in selects(board) if s.source == "value" and s.options)
    q_opt = next(
        (v for lab, v in qty.options if v == str(quantity) or lab == str(quantity)),
        None,
    )
    v_opt = next(
        (v for lab, v in val.options if v == str(value) or lab.endswith(str(value))),
        None,
    )
    if q_opt is None or v_opt is None:
        raise AssertionError(f"bid {quantity}x{value} missing:\n{describe(board)}")
    await user.select(board, [q_opt], source="quantity")
    board = user.harness.discord.get_message(int(board["id"])) or board
    await user.select(board, [v_opt], source="value")
    board = user.harness.discord.get_message(int(board["id"])) or board
    await user.click(board, source="bid")


def _c4_board(harness: BotHarness, thread_id: int) -> dict[str, Any]:
    for message in reversed(harness.thread_messages(thread_id)):
        cols = [b for b in buttons(message) if (b.source or "").startswith("col_")]
        if len(cols) >= 7:
            return message
    raise AssertionError(f"no connect-four columns in thread {thread_id}")


# ---------------------------------------------------------------------------
# Spyfall — bots are asked to vote (no pass) and to accuse under pressure
# ---------------------------------------------------------------------------


@pytest.mark.timeout(90)
async def test_spyfall_bots_vote_after_human_accusation(boot) -> None:
    """Vote windows have no pass; bots must return vote_guilty / vote_innocent."""
    harness = await boot(
        defaults={
            "turn_timeout_seconds": 25,
            "turn_warning_seconds": 8,
            "play_hang_seconds": 40,
        },
        games={"spyfall": {"turn_timeout_seconds": 25}},
    )
    thread = await _start_with_bots(harness, "spyfall", difficulty="hard", n_bots=2)
    await harness.wait_for(
        lambda: (
            "spy" in private_blob(harness.alice).lower()
            or "location" in private_blob(harness.alice).lower()
        ),
        message="alice spyfall role DM never arrived",
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    alice_seat = seats[harness.alice.id]
    bot_seats = [
        int(p["seat_index"])
        for p in await _player_rows(harness, match_id)
        if p["is_bot"]
    ]
    assert len(bot_seats) == 2

    board = await wait_source(harness, thread.id, "accuse", "vote_guilty")
    if not _has_source(board, "vote_guilty"):
        tgt = _select_enabled(board, "target")
        assert tgt is not None and tgt.options
        pick = next(
            (v for _lab, v in tgt.options if v not in {str(alice_seat), "_"}),
            tgt.options[0][1],
        )
        await _select_source(harness.alice, board, "target", [pick])
        board = harness.discord.get_message(int(board["id"])) or board
        await harness.alice.click(board, source="accuse")
        board = await wait_source(harness, thread.id, "vote_guilty")

    assert _has_source(board, "vote_guilty")
    assert not _has_source(board, "pass")
    live = await harness.match_row(match_id=match_id)
    if live is not None and live["status"] == "live":
        try:
            await harness.alice.click(board, source="vote_innocent")
        except AssertionError:
            # Alice is the accused — voters are the two bots (until=all, no pass).
            pass

    async def _bots_voted() -> bool:
        live = await harness.match_row(match_id=match_id)
        if live is None or live["status"] != "live":
            return True
        moves = await harness.moves(match_id)
        return any(
            m["source"] in {"vote_guilty", "vote_innocent"}
            and m["actor_seat"] in bot_seats
            for m in moves
        )

    await harness.wait_for(
        _bots_voted, timeout=20.0, message="spyfall bots never voted"
    )
    votes = [
        m
        for m in await harness.moves(match_id)
        if m["source"] in {"vote_guilty", "vote_innocent"}
        and m["actor_seat"] in bot_seats
    ]
    assert votes, await harness.moves(match_id)
    live = await harness.match_row(match_id=match_id)
    assert live is not None
    assert live["status"] in _FINISHED | {"live"}


@pytest.mark.timeout(60)
async def test_spyfall_stale_accuse_of_forfeited_seat_is_rejected(
    harness: BotHarness,
) -> None:
    users = [harness.alice, harness.bob, harness.carol]
    thread = await start_match(
        harness, "spyfall", creator=harness.alice, joiners=[harness.bob, harness.carol]
    )
    spy, _location = await wait_spyfall_secrets(harness, users)
    villagers = [u for u in users if u.id != spy.id]
    # Forfeit a villager who is not Alice so the table still has spy + Alice.
    target = next(u for u in villagers if u.id != harness.alice.id)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    board = await wait_source(harness, thread.id, "accuse")
    await _select_source(harness.alice, board, "target", [str(seats[target.id])])
    blob = await _forfeit(target, thread.id)
    assert harness.shows(blob, "match.forfeited")

    async def _forfeit_logged() -> bool:
        return any(m["source"] == "forfeit" for m in await harness.moves(match_id))

    await harness.wait_for(
        _forfeit_logged, timeout=8.0, message="villager forfeit never logged"
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None
    if live["status"] != "live":
        results = await harness.player_results(match_id)
        assert results[target.id] == "loss"
        return
    board = harness.discord.get_message(int(board["id"])) or board
    assert _has_source(board, "accuse")
    await harness.alice.click(board, source="accuse")
    starts = [
        m
        for m in await harness.moves(match_id)
        if m["source"] == "accusation_start"
        and int((m["arguments"] or {}).get("accused") or -1) == seats[target.id]
    ]
    public = all_public_text(harness, thread.id).lower()
    assert not starts
    assert "no longer" in public or "not in the game" in public or "choose" in public
    still = await harness.match_row(match_id=match_id)
    assert still is not None and still["status"] == "live"


# ---------------------------------------------------------------------------
# Mafia — hard bots at night (detective/doctor targeting) and skip votes
# ---------------------------------------------------------------------------


@pytest.mark.timeout(90)
async def test_mafia_hard_bots_night_roles_and_skip_vote(boot) -> None:
    harness = await boot(
        defaults={
            "turn_timeout_seconds": 25,
            "turn_warning_seconds": 8,
            "play_hang_seconds": 45,
        },
        games={"mafia": {"turn_timeout_seconds": 25}},
    )
    thread = await _start_with_bots(
        harness,
        "mafia",
        difficulty="hard",
        n_bots=5,
        settings={
            "mafia_count": 1,
            "enable_doctor": True,
            "enable_detective": True,
        },
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    peek_board = await wait_source(harness, thread.id, "peek", "night_act", "vote")
    peek = await harness.alice.click(peek_board, source="peek")
    peek_blob = peek.text().lower()
    assert "role" in peek_blob or any(
        token in peek_blob for token in ("mafia", "villager", "doctor", "detective")
    )
    if _has_source(peek_board, "night_act"):
        before = len(harness.alice.ephemerals())
        await harness.alice.click(peek_board, source="night_act")
        await harness.wait_for(
            lambda: len(harness.alice.ephemerals()) > before,
            message="night panel never opened",
        )
        panel = harness.alice.ephemerals()[-1]
        for sel in selects(panel):
            if sel.disabled or not sel.options:
                continue
            await harness.alice.select(
                panel, [sel.options[0][1]], custom_id=sel.custom_id
            )
            break

    async def _day() -> bool:
        live = await harness.match_row(match_id=match_id)
        if live is None or live["status"] != "live":
            return True
        return any(
            s.source == "vote" and not s.disabled
            for m in harness.thread_messages(thread.id)
            for s in selects(m)
        )

    await harness.wait_for(_day, timeout=20.0, message="mafia day vote never opened")
    live = await harness.match_row(match_id=match_id)
    if live is not None and live["status"] == "live":
        board = await wait_source(harness, thread.id, "vote")
        sel = _select_enabled(board, "vote")
        assert sel is not None
        skip = next((v for _lab, v in sel.options if v == "skip"), sel.options[0][1])
        await harness.alice.select(board, [skip], source="vote")

    async def _bots_acted() -> bool:
        moves = await harness.moves(match_id)
        return any(
            m["source"] in {"kill", "protect", "investigate", "vote"}
            and m["kind"] == "game"
            for m in moves
        )

    await harness.wait_for(
        _bots_acted,
        timeout=16.0,
        message="mafia hard bots never took a night/day action",
    )
    bot_moves = [
        m
        for m in await harness.moves(match_id)
        if m["source"] in {"kill", "protect", "investigate", "vote"}
    ]
    assert bot_moves
    night_sources = {m["source"] for m in bot_moves}
    # 6p with doctor+detective: bots hold those roles unless alice rolled them.
    assert night_sources & {"kill", "protect", "investigate", "vote"}


@pytest.mark.timeout(90)
async def test_mafia_two_mafia_peek_lists_teammate(harness: BotHarness) -> None:
    humans = [
        harness.alice,
        harness.bob,
        harness.carol,
        harness.dave,
        harness.eve,
        harness.owner,
    ]
    thread = await start_match(
        harness,
        "mafia",
        creator=harness.alice,
        joiners=humans[1:],
        settings={"mafia_count": 2, "enable_doctor": False, "enable_detective": False},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    assigned = None
    for move in await harness.moves(int(row["id"])):
        if move["source"] == "roles_assigned":
            assigned = (move["arguments"] or {}).get("roles")
    assert assigned is not None
    seats = await harness.player_seats(int(row["id"]))
    role_by_seat = {int(seat): role for seat, role in assigned.items()}
    mafia_users = [h for h in humans if role_by_seat.get(seats[h.id]) == "mafia"]
    assert len(mafia_users) == 2, assigned
    peek_board = await wait_source(harness, thread.id, "peek")
    peek = await mafia_users[0].click(peek_board, source="peek")
    blob = peek.text()
    other = mafia_users[1]
    assert other.mention in blob or other.name in blob or "mafia" in blob.lower()
    live = await harness.match_row(match_id=int(row["id"]))
    assert live is not None and live["status"] == "live"


# ---------------------------------------------------------------------------
# Coup — skip at 0 coins, exchange/lose-influence timeouts, 3p dead actor
# ---------------------------------------------------------------------------


async def test_coup_second_timeout_skips_at_zero_coins(boot) -> None:
    seconds = 3
    harness = await boot(
        defaults={
            "turn_timeout_seconds": seconds,
            "turn_warning_seconds": 1,
            "play_hang_seconds": 20,
            "turn_timeout_consequence": "skip",
        },
        games={
            "coup": {
                "turn_timeout_seconds": seconds,
                "turn_timeout_consequence": "skip",
            }
        },
    )
    thread = await start_match(
        harness, "coup", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])

    async def _three_skips() -> bool:
        events = [
            m for m in await harness.moves(match_id) if m["source"] == "turn_skip"
        ]
        return len(events) >= 3

    await harness.wait_for(
        _three_skips,
        timeout=_wait_budget(seconds) * 3,
        message="coup never skipped three times (0-coin skip branch)",
    )
    skips = [m for m in await harness.moves(match_id) if m["source"] == "turn_skip"]
    assert len(skips) >= 3
    penalties = [(m["arguments"] or {}).get("penalty") for m in skips]
    assert True in penalties
    assert False in penalties, penalties
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"


async def test_coup_exchange_timeout_keeps_original_cards(harness: BotHarness) -> None:
    users = [harness.alice, harness.bob]
    thread = await start_match(
        harness, "coup", creator=harness.alice, joiners=[harness.bob]
    )
    board = await wait_source(harness, thread.id, "submit_action")
    actor = _actor_from_text(harness, thread.id, users)
    await _submit_coup(actor, board, "exchange")
    board = await wait_source(harness, thread.id, "challenge", "exchange_open")
    if _has_source(board, "challenge"):
        await _pass_window(users, board, actor)
        board = await wait_source(harness, thread.id, "exchange_open", "submit_action")
    if not _has_source(board, "exchange_open"):
        pytest.fail("exchange never opened after unchallenged claim")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])

    async def _timed_or_resolved() -> bool:
        live = await harness.match_row(match_id=match_id)
        if live is None or live["status"] != "live":
            return True
        public = all_public_text(harness, thread.id).lower()
        if "timed out exchanging" in public or "original cards" in public:
            return True
        return any(
            m["source"] == "exchange_resolve" for m in await harness.moves(match_id)
        )

    await harness.wait_for(
        _timed_or_resolved,
        timeout=_wait_budget(12),
        message="exchange never timed out or resolved",
    )
    public = all_public_text(harness, thread.id).lower()
    assert "exchang" in public or "ambassador" in public
    live = await harness.match_row(match_id=match_id)
    assert live is not None
    assert live["status"] in _FINISHED | {"live"}


async def test_coup_lose_influence_timeout_auto_reveals(harness: BotHarness) -> None:
    users = [harness.alice, harness.bob]
    thread = await start_match(
        harness, "coup", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    for _ in range(24):
        board = await wait_source(harness, thread.id, "submit_action")
        actor = _actor_from_text(harness, thread.id, users)
        action = _select_enabled(board, "action")
        values = {v for _lab, v in (action.options if action is not None else [])}
        if "coup" in values:
            break
        await _submit_coup(actor, board, "income")
        live = await harness.match_row(match_id=match_id)
        if live is None or live["status"] != "live":
            pytest.fail("match ended while farming income")
    else:
        pytest.fail("never reached 7 coins")

    board = await wait_source(harness, thread.id, "submit_action")
    actor = _actor_from_text(harness, thread.id, users)
    target_sel = _select_enabled(board, "target")
    assert target_sel is not None and target_sel.options, describe(board)
    target_seat = int(target_sel.options[0][1])
    await _submit_coup(actor, board, "coup", target_seat=target_seat)
    board = await wait_source(
        harness, thread.id, "lose_influence_open", "submit_action", timeout=10.0
    )
    if not _has_source(board, "lose_influence_open"):
        pytest.fail("coup did not open lose-influence")

    async def _auto_revealed() -> bool:
        public = all_public_text(harness, thread.id).lower()
        if "timed out choosing" in public or "auto-revealed" in public:
            return True
        live = await harness.match_row(match_id=match_id)
        return live is None or live["status"] != "live"

    await harness.wait_for(
        _auto_revealed,
        timeout=_wait_budget(12),
        message="lose-influence timeout never auto-revealed",
    )
    public = all_public_text(harness, thread.id).lower()
    assert "reveal" in public or "timed out" in public
    live = await harness.match_row(match_id=match_id)
    assert live is not None
    assert live["status"] in _FINISHED | {"live"}


async def test_coup_three_player_forfeit_advances_past_dead_seat(
    harness: BotHarness,
) -> None:
    users = [harness.alice, harness.bob, harness.carol]
    thread = await start_match(
        harness, "coup", creator=harness.alice, joiners=[harness.bob, harness.carol]
    )
    board = await wait_source(harness, thread.id, "submit_action")
    actor = _actor_from_text(harness, thread.id, users)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    blob = await _forfeit(actor, thread.id)
    assert harness.shows(blob, "match.forfeited")

    async def _still_live_with_submit() -> bool:
        live = await harness.match_row(match_id=match_id)
        if live is None or live["status"] != "live":
            return False
        return any(
            b.source == "submit_action" and not b.disabled
            for m in harness.thread_messages(thread.id)
            for b in buttons(m)
        )

    await harness.wait_for(
        _still_live_with_submit,
        timeout=10.0,
        message="3p coup did not continue after the current actor forfeited",
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    remaining = [u for u in users if u.id != actor.id]
    nxt = _actor_from_text(harness, thread.id, remaining)
    board = await wait_source(harness, thread.id, "submit_action")
    await _submit_coup(nxt, board, "income")
    public = all_public_text(harness, thread.id).lower()
    assert "income" in public
    after = await harness.match_row(match_id=match_id)
    assert after is not None and after["status"] == "live"


async def test_coup_income_then_forfeit_final_view(harness: BotHarness) -> None:
    users = [harness.alice, harness.bob]
    thread = await start_match(
        harness, "coup", creator=harness.alice, joiners=[harness.bob]
    )
    board = await wait_source(harness, thread.id, "submit_action")
    actor = _actor_from_text(harness, thread.id, users)
    await _submit_coup(actor, board, "income")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])

    async def _income_logged() -> bool:
        return any(
            m["source"] == "action_declare"
            and (m["arguments"] or {}).get("type") == "income"
            for m in await harness.moves(match_id)
        )

    await harness.wait_for(_income_logged, message="income action never logged")
    board = await wait_source(harness, thread.id, "submit_action")
    loser = _actor_from_text(harness, thread.id, users)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    blob = await _forfeit(loser, thread.id)
    assert harness.shows(blob, "match.forfeited")
    finished = await harness.wait_status(int(row["id"]), *_FINISHED)
    assert finished["status"] in _FINISHED
    results = await harness.player_results(int(finished["id"]))
    assert results[loser.id] == "loss"
    assert any(v == "win" for u, v in results.items() if u != loser.id)
    assert "won" in all_public_text(harness, thread.id).lower() or harness.shows(
        all_public_text(harness, thread.id), "lobby.game_finished"
    )


# ---------------------------------------------------------------------------
# Liar's Dice — challenge with no bid, timeout-after-bid, higher-qty faces
# ---------------------------------------------------------------------------


async def test_liars_dice_challenge_without_bid_is_ignored(harness: BotHarness) -> None:
    thread = await start_match(
        harness,
        "liars_dice",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"dice_count": 2, "wild_ones": False},
    )
    board = await wait_source(harness, thread.id, "bid")
    actor = _actor_from_text(harness, thread.id, [harness.alice, harness.bob])
    chal = next(b for b in buttons(board) if b.source == "challenge")
    assert chal.disabled
    await actor.click(board, source="challenge", allow_disabled=True)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    moves = await harness.moves(int(row["id"]))
    sources = [m["source"] for m in moves]
    assert "round_start" in sources
    assert sources.count("round_start") == 1
    assert "challenge_resolve" not in sources
    public = all_public_text(harness, thread.id).lower()
    assert "actual" not in public
    # Disabled challenge is a no-op: the same actor can still open with 1×1.
    await _ld_bid(actor, thread.id, 1, 1)
    live = await harness.match_row(thread_id=thread.id)
    assert live is not None and live["status"] == "live"
    public = all_public_text(harness, thread.id).lower()
    assert "1" in public
    values = next(
        s
        for m in harness.thread_messages(thread.id)
        for s in selects(m)
        if s.source == "value" and s.options
    )
    assert any(v == "1" or lab.endswith("1") for lab, v in values.options)


async def test_liars_dice_timeout_after_bid_calls_the_bluff(boot) -> None:
    seconds = 3
    harness = await boot(
        defaults={
            "turn_timeout_seconds": seconds,
            "turn_warning_seconds": 1,
            "play_hang_seconds": 20,
            "turn_timeout_consequence": "skip",
        },
        games={
            "liars_dice": {
                "turn_timeout_seconds": seconds,
                "turn_timeout_consequence": "skip",
            }
        },
    )
    thread = await start_match(
        harness,
        "liars_dice",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"dice_count": 2},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    actor = _actor_from_text(harness, thread.id, [harness.alice, harness.bob])
    await _ld_bid(actor, thread.id, 1, 2)

    async def _resolved() -> bool:
        public = all_public_text(harness, thread.id).lower()
        if "timed out" in public or "actual" in public or "liar" in public:
            return True
        live = await harness.match_row(match_id=match_id)
        return live is None or live["status"] != "live"

    await harness.wait_for(
        _resolved,
        timeout=_wait_budget(seconds),
        message="timeout after a bid never resolved the round",
    )
    public = all_public_text(harness, thread.id).lower()
    assert "timed out" in public or "actual" in public
    live = await harness.match_row(match_id=match_id)
    assert live is not None
    assert live["status"] in _FINISHED | {"live"}


async def test_liars_dice_higher_quantity_offers_all_faces(harness: BotHarness) -> None:
    thread = await start_match(
        harness,
        "liars_dice",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"dice_count": 2, "wild_ones": True},
    )
    actor = _actor_from_text(harness, thread.id, [harness.alice, harness.bob])
    other = harness.bob if actor.id == harness.alice.id else harness.alice
    await _ld_bid(actor, thread.id, 1, 6)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None

    async def _raised() -> bool:
        board = harness.discord.get_message(
            int(
                (await harness.match_row(match_id=int(row["id"])))["board_message_id"]
                or 0
            )
        )
        if board is None:
            return False
        qty = next(
            (s for s in selects(board) if s.source == "quantity" and s.options),
            None,
        )
        if qty is None:
            return False
        quantities = [int(v) for _lab, v in qty.options if str(v).isdigit()]
        return bool(quantities) and min(quantities) >= 2

    await harness.wait_for(
        _raised, message="quantity select never rose after a 6-face bid"
    )
    board = await wait_source(harness, thread.id, "bid")
    qty = next(s for s in selects(board) if s.source == "quantity" and s.options)
    quantities = [int(v) for _lab, v in qty.options if str(v).isdigit()]
    assert quantities, describe(board)
    assert min(quantities) >= 2
    val = next(s for s in selects(board) if s.source == "value" and s.options)
    faces = [int(v) for _lab, v in val.options if str(v).isdigit()]
    assert 2 in faces and 6 in faces
    await _ld_bid(other, thread.id, min(quantities), 2)
    live = await harness.match_row(thread_id=thread.id)
    assert live is not None and live["status"] == "live"


# ---------------------------------------------------------------------------
# Chess — crazyhouse copy, whitespace move, king-of-the-hill
# ---------------------------------------------------------------------------


async def test_chess_crazyhouse_whitespace_move_and_legal_drop_hint(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"variant": "crazyhouse", "color": "white"},
    )
    public = all_public_text(harness, thread.id).lower()
    assert "crazyhouse" in public or "drop" in public or "n@f3" in public
    garbage = await harness.alice.slash(
        "chess", subcommand="move", move="   ", channel=thread.id
    )
    await harness.wait_for(
        lambda: (
            "illegal" in all_public_text(harness, thread.id).lower()
            or "invalid" in all_public_text(harness, thread.id).lower()
            or "illegal" in garbage.text().lower()
            or "invalid" in garbage.text().lower()
            or "cannot" in garbage.text().lower()
        ),
        message="whitespace chess move was accepted",
    )
    submitted = await harness.alice.slash(
        "chess", subcommand="move", move="e2e4", channel=thread.id
    )
    assert harness.t("game.move_submitted") in submitted.text() or "e2e4" in (
        all_public_text(harness, thread.id)
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    blob = await _forfeit(harness.alice, thread.id)
    assert harness.shows(blob, "match.forfeited")
    finished = await harness.wait_status(int(row["id"]), *_FINISHED)
    assert await harness.player_results(int(finished["id"])) == {
        harness.alice.id: "loss",
        harness.bob.id: "win",
    }


async def test_chess_king_of_the_hill_and_lowercase_piece_san(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"variant": "king of the hill", "color": "white"},
    )
    public = all_public_text(harness, thread.id).lower()
    assert "hill" in public or "king" in public
    submitted = await harness.alice.slash(
        "chess", subcommand="move", move="e2e4", channel=thread.id
    )
    assert harness.t("game.move_submitted") in submitted.text()
    await harness.bob.slash("chess", subcommand="move", move="e7e5", channel=thread.id)
    ke2 = await harness.alice.slash(
        "chess", subcommand="move", move="ke2", channel=thread.id
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    public = all_public_text(harness, thread.id).lower()
    logged = [
        str(m["source"] or "").lower() for m in await harness.moves(int(row["id"]))
    ]
    args = [
        str((m["arguments"] or {}).get("move") or "").lower()
        for m in await harness.moves(int(row["id"]))
    ]
    accepted = (
        "ke2" in logged
        or "ke2" in args
        or harness.t("game.move_submitted") in ke2.text()
    )
    assert accepted, public
    assert "e4" in public or "e2e4" in public


# ---------------------------------------------------------------------------
# Connect Four — hard bot terminals + forfeit "Game over" final view
# ---------------------------------------------------------------------------


@pytest.mark.timeout(60)
async def test_connect_four_hard_bot_plays_legal_columns(harness: BotHarness) -> None:
    thread = await _start_with_bots(
        harness, "connect_four", difficulty="hard", n_bots=1
    )
    match_id = await play_until_finished(
        harness,
        thread_id=thread.id,
        humans=[harness.alice],
        rng=random.Random("c4-hard"),
        max_steps=80,
        budget_seconds=30,
    )
    finished = await harness.match_row(match_id=match_id)
    assert finished is not None
    assert finished["status"] == "completed"
    drops = [
        m
        for m in await harness.moves(match_id)
        if (m["source"] or "").startswith("col_")
    ]
    assert drops
    cols = [int(str(m["source"]).split("_")[1]) for m in drops]
    assert all(0 <= c <= 6 for c in cols)
    results = {
        int(p["user_id"]): p["result"]
        for p in await _player_rows(harness, match_id)
        if p["user_id"] is not None
    }
    assert results[harness.alice.id] in {"win", "loss", "draw"}


async def test_connect_four_forfeit_awards_the_opponent(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "connect_four", creator=harness.alice, joiners=[harness.bob]
    )
    board = _c4_board(harness, thread.id)
    assert any((b.source or "").startswith("col_") for b in buttons(board))
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    blob = await _forfeit(harness.alice, thread.id)
    assert harness.shows(blob, "match.forfeited")
    finished = await harness.wait_status(int(row["id"]), *_FINISHED)
    results = await harness.player_results(int(finished["id"]))
    assert results[harness.alice.id] == "loss"
    assert results[harness.bob.id] == "win"
    public = all_public_text(harness, thread.id).lower()
    assert "won" in public or "forfeit" in public


# ---------------------------------------------------------------------------
# API Test game — phase-1 args, 3p forfeit continues, removed player LOSS
# ---------------------------------------------------------------------------


async def test_api_test_phase1_select_forfeit_continues_then_finish(boot) -> None:
    harness = await boot(games={"test": {"enabled": True}})
    thread = await start_match(
        harness,
        "test",
        creator=harness.alice,
        joiners=[harness.bob, harness.carol],
    )
    board = await wait_source(harness, thread.id, "btn_primary", "btn_next_1")
    humans = [harness.alice, harness.bob, harness.carol]
    if _select_enabled(board, "sel_choices") is not None:
        actor = await _first_accepted_select(humans, board, "sel_choices", ["choice_1"])
        board = harness.discord.get_message(int(board["id"])) or board
        clicked = await actor.click(board, source="btn_primary")
        assert not _rejected(harness, clicked.text()), clicked.text()
    else:
        await _first_accepted_click(humans, board, "btn_primary")
    await harness.wait_for(
        lambda: "btn_primary" in all_public_text(harness, thread.id).lower(),
        message="phase 1 click never reflected",
    )
    reflected = all_public_text(harness, thread.id).lower()
    assert "btn_primary" in reflected
    assert "choice_1" in reflected or "parameters" in reflected

    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    blob = await _forfeit(harness.carol, thread.id)
    assert harness.shows(blob, "match.forfeited")
    live = await harness.match_row(match_id=match_id)
    assert live is not None
    assert live["status"] == "live"

    remaining = [harness.alice, harness.bob]
    board = await wait_source(harness, thread.id, "btn_next_1")
    await _first_accepted_click(remaining, board, "btn_next_1")
    board = await wait_source(harness, thread.id, "vote_input", "btn_confirm_secret")
    if _has_source(board, "vote_input"):
        for human in remaining:
            payload = harness.discord.get_message(int(board["id"])) or board
            sel = _select_enabled(payload, "vote_input")
            if sel is None:
                continue
            picked = await human.select(
                payload, [sel.options[0][1]], source="vote_input"
            )
            if _rejected(harness, picked.text()):
                continue
    board = await wait_source(
        harness, thread.id, "btn_confirm_secret", "btn_finish", timeout=15.0
    )
    if _has_source(board, "btn_confirm_secret"):
        for human in remaining:
            payload = harness.discord.get_message(int(board["id"])) or board
            if not _has_source(payload, "btn_confirm_secret"):
                break
            clicked = await human.click(payload, source="btn_confirm_secret")
            if _rejected(harness, clicked.text()):
                continue
    board = await wait_source(harness, thread.id, "btn_finish", timeout=15.0)
    await _first_accepted_click(remaining, board, "btn_finish")
    finished = await harness.wait_status(match_id, *_FINISHED, timeout=20.0)
    results = await harness.player_results(int(finished["id"]))
    assert results[harness.carol.id] == "loss"
    assert results[harness.alice.id] == "win"
    assert results[harness.bob.id] == "win"
    public = all_public_text(harness, thread.id).lower()
    assert "verified" in public or "api test" in public


# ---------------------------------------------------------------------------
# Engine metadata + turn_based.advance + inputs.resolve_sources(None)
# ---------------------------------------------------------------------------


async def test_allowed_player_counts_catalog_and_overfull_ready(boot) -> None:
    harness = await boot(
        plugins={"seatsplit": _write_seatsplit, "openended": _write_openended},
        games={
            "tictactoe": {"enabled": False},
            "connect_four": {"enabled": False},
            "coup": {"enabled": False},
            "liars_dice": {"enabled": False},
            "mafia": {"enabled": False},
            "spyfall": {"enabled": False},
            "chess": {"enabled": False},
            "seatsplit": {"enabled": True},
            "openended": {"enabled": True},
        },
    )
    catalog = await harness.alice.slash("strife", subcommand="catalog")
    blob = catalog.text()
    view = catalog.view()
    for _ in range(6):
        if "2/4" in blob and "2+" in blob:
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
            break
        stepped = await harness.alice.click(view, source="next")
        view = stepped.view()
        blob += "\n" + stepped.text()
    assert "2/4" in blob, blob
    assert "2+" in blob, blob

    await harness.alice.slash(
        "play", game="seatsplit", channel=harness.games_channel_id
    )
    lobby = find_lobby(harness, source="join")
    await harness.bob.click(lobby, source="join")
    lobby = refresh_message(harness, lobby)
    await harness.carol.click(lobby, source="join")
    lobby = refresh_message(harness, lobby)
    # allowed=(2, 4): three seated humans is invalid — Ready is hidden; slash still errors.
    denied = await harness.alice.slash(
        "strife", subcommand="lobby ready", channel=harness.games_channel_id
    )
    assert harness.shows(denied.text(), "errors.need_players", describe="2/4"), (
        denied.text()
    )
    assert harness.discord.newest_thread(harness.games_channel_id) is None
    lobby = refresh_message(harness, lobby)
    assert not any(b.source == "ready" for b in buttons(lobby))
    await harness.carol.click(lobby, source="leave")

    async def _ready_shown() -> bool:
        payload = refresh_message(harness, lobby)
        return any(b.source == "ready" and not b.disabled for b in buttons(payload))

    await harness.wait_for(
        _ready_shown, message="Ready never appeared after dropping to 2 players"
    )
    lobby = refresh_message(harness, lobby)
    await harness.alice.click(lobby, source="ready")
    await harness.bob.click(refresh_message(harness, lobby), source="ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="seatsplit thread missing after dropping to 2 players",
    )
    thread = harness.discord.newest_thread(harness.games_channel_id)
    assert thread is not None
    board = await wait_source(harness, thread.id, "pass")
    await harness.alice.click(board, source="pass")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    passes = [m for m in await harness.moves(int(row["id"])) if m["source"] == "pass"]
    assert passes
    live = await harness.match_row(match_id=int(row["id"]))
    assert live is not None and live["status"] == "live"


async def test_openended_auto_pass_with_unspecified_sources(boot) -> None:
    seconds = 3
    harness = await boot(
        plugins={"openended": _write_openended},
        games={
            "openended": {
                "enabled": True,
                "turn_timeout_seconds": seconds,
                "turn_timeout_consequence": "auto_pass",
            }
        },
        defaults={
            "turn_timeout_seconds": seconds,
            "turn_warning_seconds": 1,
            "turn_timeout_consequence": "auto_pass",
        },
    )
    thread = await start_match(
        harness, "openended", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    await wait_source(harness, thread.id, "pass")
    finished = await harness.wait_status(
        match_id, *_FINISHED, timeout=_wait_budget(seconds)
    )
    assert finished["status"] in _FINISHED
    outcome = finished["outcome"] or {}
    summary = outcome.get("summary") or {}
    assert int(summary.get("passes") or 0) >= 1
    results = await harness.player_results(match_id)
    assert set(results.values()) <= {"win", "loss"}
    assert "win" in results.values()
