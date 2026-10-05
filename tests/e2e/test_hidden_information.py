"""Hidden information must stay private (Mafia, Liar's Dice, Coup, Spyfall)."""

from __future__ import annotations

import re
from typing import Any

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import start_match
from tests.harness.render import all_public_text, buttons, describe, selects, text
from tests.harness.users import FakeUser

pytestmark = pytest.mark.e2e

_HIDDEN_WAIT = "Waiting for hidden actions"
_TURN_WARNING = "left to act."
_HIDDEN_TIMEOUT = "Time ran out - your action was skipped this round."
_DM_FAILED = "Couldn't DM"
_REPLAY_LIVE = "That match is still being played. Its replay opens when it ends."
_NOT_A_PLAYER = "You are not a player in this game."
_FORFEITED = "You have forfeited."
_YOUR_DICE = "Your rolled hand:"
_ALL_DICE = "All dice revealed"
_SECRET_LOCATION = "Secret location:"
_YOU_ARE_SPY = "You are the spy"
_LOCATION_WAS = "The location was"
_YOUR_ROLE = "Your role:"
_YOUR_CARDS = "Your cards"
_HIDDEN_CARD = "`[Card]`"
_MAFIA_NIGHT_SOURCES = frozenset({"kill", "protect", "investigate"})
_COUP_ROLES = ("Duke", "Assassin", "Captain", "Ambassador", "Contessa")
_SPYFALL_LOCATIONS = (
    "Airplane",
    "Bank",
    "Beach",
    "Casino",
    "Cathedral",
    "Circus Tent",
    "Embassy",
    "Hospital",
    "Hotel",
    "Military Base",
    "Movie Studio",
    "Ocean Liner",
    "Passenger Train",
    "Pirate Ship",
    "Polar Station",
    "Police Station",
    "Restaurant",
    "School",
    "Service Station",
    "Space Station",
    "Submarine",
    "Supermarket",
    "Theater",
    "University",
    "Zoo",
)

_ROLE_DM_MARKERS = (
    ("mafia", "Choose a target as **Mafia**"),
    ("doctor", "Choose a target as **Doctor**"),
    ("detective", "Choose a target as **Detective**"),
    ("mafia", "Each night, pick a victim"),
    ("doctor", "Each night, protect one player from elimination."),
    ("detective", "Each night, learn one player's alignment."),
    ("villager", "No night action. Find and lynch the mafia."),
)


class _PublicLog:
    """All revisions of public thread + lobby-channel text (never just the latest edit)."""

    def __init__(self) -> None:
        self.harness: BotHarness | None = None
        self.thread_id: int | None = None

    def capture(self, harness: BotHarness, thread_id: int) -> str:
        self.harness = harness
        self.thread_id = int(thread_id)
        return self.joined()

    def joined(self) -> str:
        if self.harness is None or self.thread_id is None:
            return ""
        return "\n".join(
            (
                all_public_text(self.harness, self.thread_id, include_deleted=True),
                all_public_text(
                    self.harness, self.harness.games_channel_id, include_deleted=True
                ),
            )
        )


def _private_blob(user: FakeUser) -> str:
    return "\n".join(text(m) for m in (*user.dms(), *user.ephemerals()))


def _mention_in(blob: str, user: FakeUser) -> bool:
    return user.mention in blob or user.name in blob


def _header_message(harness: BotHarness, match_row: Any) -> dict[str, Any]:
    header_id = match_row["header_message_id"]
    if header_id is None:
        raise AssertionError("matches.header_message_id is null")
    payload = harness.discord.get_message(int(header_id))
    if payload is None:
        raise AssertionError(f"header message {header_id} is gone")
    return payload


def _header_wait_tail(blob: str) -> str:
    idx = blob.find(_HIDDEN_WAIT)
    if idx < 0:
        return ""
    return blob[idx:]


def _find_control_message(
    messages: list[dict[str, Any]],
    *,
    source: str | None = None,
    label: str | None = None,
) -> dict[str, Any]:
    for message in reversed(messages):
        for button in buttons(message):
            if source is not None and button.source != source:
                continue
            if label is not None and (button.label or "") != label:
                continue
            return message
        for sel in selects(message):
            if source is not None and sel.source != source:
                continue
            return message
    raise AssertionError(
        f"no message with source={source!r} label={label!r}\n"
        + "\n---\n".join(describe(m) for m in messages[-8:])
    )


def _slash_blob(user: FakeUser, result) -> str:
    payloads = [p for p in (result.message, *result.followups) if p]
    if not payloads:
        payloads = user.ephemerals()[-2:]
    return "\n".join(text(p) for p in payloads)


def _assert_not_in_public(secret: str, public: _PublicLog, *, detail: str) -> None:
    joined = public.joined()
    assert secret not in joined, f"{detail} leaked publicly:\n{joined[-4000:]}"


def _assert_secret_held_by(
    secret: str,
    owner: FakeUser,
    others: list[FakeUser],
    public: _PublicLog,
    *,
    detail: str,
) -> None:
    _assert_not_in_public(secret, public, detail=detail)
    owner_blob = _private_blob(owner)
    assert secret in owner_blob, f"{detail} never reached {owner.name}:\n{owner_blob}"
    for other in others:
        blob = _private_blob(other)
        assert secret not in blob, (
            f"{detail} visible to {other.name} (should be {owner.name} only):\n{blob}"
        )


def _role_from_private(blob: str) -> str | None:
    for role, marker in _ROLE_DM_MARKERS:
        if marker in blob:
            return role
    match = re.search(r"Your role: (\w+)", blob)
    if match:
        return match.group(1).lower()
    return None


async def _header_row(harness: BotHarness, thread_id: int):
    row = await harness.match_row(thread_id=thread_id)
    assert row is not None, f"no matches row for thread {thread_id}"
    return row


async def _click_peek(user: FakeUser, thread_id: int) -> str:
    visible = user.visible_messages(thread_id)
    board = _find_control_message(visible, source="peek")
    board_id = int(board["id"])
    before = {int(m["id"]) for m in user.ephemerals()}
    result = await user.click(board, source="peek")
    await user.harness.settle()
    payloads: list[dict[str, Any]] = []
    for message in user.ephemerals():
        if int(message["id"]) not in before:
            payloads.append(message)
    if not payloads:
        for payload in (result.message, *result.followups):
            if payload is None:
                continue
            if int(payload.get("id") or 0) == board_id:
                continue
            if int(payload.get("flags") or 0) & 64:
                payloads.append(payload)
    blob = "\n".join(text(p) for p in payloads)
    assert blob, f"Peek produced no ephemeral for {user.name}"
    return blob


async def _submit_mafia_night(user: FakeUser, thread_id: int) -> str:
    for message in list(reversed(user.dms())) + list(reversed(user.ephemerals())):
        for sel in selects(message):
            if sel.source in _MAFIA_NIGHT_SOURCES and sel.options and not sel.disabled:
                await user.select(message, [sel.options[0][1]], custom_id=sel.custom_id)
                return sel.source
    visible = user.visible_messages(thread_id)
    try:
        board = _find_control_message(visible, source="night_act")
    except AssertionError:
        board = _find_control_message(visible, label="Night Action")
    result = await user.click(board, source="night_act")
    panel = result.message
    for follow in result.followups:
        panel = follow
    if panel is None:
        ephemerals = user.ephemerals()
        panel = ephemerals[-1] if ephemerals else None
    if panel is None:
        raise AssertionError(
            f"{user.name} got no night-action panel\n{describe(board)}"
        )
    current = user.harness.discord.get_message(int(panel["id"])) or panel
    for sel in selects(current):
        if sel.source in _MAFIA_NIGHT_SOURCES and sel.options and not sel.disabled:
            await user.select(current, [sel.options[0][1]], custom_id=sel.custom_id)
            return sel.source
    raise AssertionError(
        f"{user.name} night action had no target select:\n{describe(current)}"
    )


async def _opening_bid(user: FakeUser, thread_id: int) -> None:
    board = _find_control_message(user.harness.thread_messages(thread_id), source="bid")
    qty = next(s for s in selects(board) if s.source == "quantity" and s.options)
    val = next(s for s in selects(board) if s.source == "value" and s.options)
    await user.select(board, [qty.options[0][1]], custom_id=qty.custom_id)
    board = user.harness.discord.get_message(int(board["id"])) or board
    await user.select(board, [val.options[0][1]], custom_id=val.custom_id)
    board = user.harness.discord.get_message(int(board["id"])) or board
    await user.click(board, source="bid")

    def _bid_posted() -> bool:
        for message in user.harness.thread_messages(thread_id):
            blob = text(message).lower()
            if "current bid:" in blob and "opening bid" not in blob:
                return True
        return False

    await user.harness.wait_for(
        _bid_posted,
        timeout=4.0,
        message=f"{user.name}'s bid did not appear on the board",
    )


def _current_bidder(harness: BotHarness, thread_id: int, humans: list[FakeUser]):
    board = _find_control_message(harness.thread_messages(thread_id), source="bid")
    blob = text(board)
    for human in humans:
        if f"{human.mention} to bid" in blob:
            return human, board
    raise AssertionError(f"no current bidder on board:\n{describe(board)}")


@pytest.mark.timeout(40)
async def test_mafia_roles_stay_private_night_header_hides_actors(boot) -> None:
    harness = await boot(
        defaults={
            "turn_timeout_seconds": 4,
            "turn_warning_seconds": 2,
            "play_hang_seconds": 45,
        },
        games={"mafia": {"turn_timeout_seconds": 4}},
    )
    humans = [harness.alice, harness.bob, harness.carol, harness.dave, harness.eve]
    public = _PublicLog()
    thread = await start_match(
        harness, "mafia", creator=harness.alice, joiners=humans[1:]
    )
    public.capture(harness, thread.id)

    row = await _header_row(harness, thread.id)
    assert row["status"] == "live"
    assert row["game_key"] == "mafia"
    players = await harness.db.fetch(
        "SELECT user_id FROM match_players WHERE match_id = $1", row["id"]
    )
    assert {p["user_id"] for p in players} == {h.id for h in humans}

    async def _roles_ready() -> dict[int, str] | None:
        found: dict[int, str] = {}
        for human in humans:
            role = _role_from_private(_private_blob(human))
            if role:
                found[human.id] = role
        return found if len(found) == len(humans) else None

    await harness.wait_for(_roles_ready, timeout=8.0, message="mafia role DMs missing")
    roles = await _roles_ready()
    assert roles is not None
    assert "mafia" in roles.values(), roles
    public.capture(harness, thread.id)
    _assert_not_in_public(_YOUR_ROLE, public, detail="role peek title")
    _assert_not_in_public("Mafia teammates", public, detail="mafia teammate list")
    _assert_not_in_public("Choose a target as", public, detail="night-action prompt")
    _assert_not_in_public(
        "Each night, pick a victim", public, detail="mafia instructions"
    )
    _assert_not_in_public(
        "Each night, protect one player", public, detail="doctor instructions"
    )

    for human in humans:
        others = [h for h in humans if h.id != human.id]
        role = roles[human.id]
        unique = None
        if role == "doctor":
            unique = "Each night, protect one player from elimination."
        elif role == "detective":
            unique = "Each night, learn one player's alignment."
        elif role == "mafia":
            unique = (
                "Each night, pick a victim. Most mafia picks wins; ties are random."
            )
        if unique:
            _assert_secret_held_by(
                unique,
                human,
                others,
                public,
                detail=f"{human.name} {role} instructions",
            )
        for other in others:
            if roles[other.id] == role:
                continue
            blob = _private_blob(other)
            if unique:
                assert unique not in blob, (
                    f"{other.name} saw {human.name}'s {role} instructions:\n{blob}"
                )

    async def _night_header() -> bool:
        header = _header_message(harness, await _header_row(harness, thread.id))
        public.capture(harness, thread.id)
        return _HIDDEN_WAIT in text(header)

    await harness.wait_for(
        _night_header,
        timeout=6.0,
        message="night header never showed hidden-actions wait",
    )
    header = _header_message(harness, await _header_row(harness, thread.id))
    night_blob = text(header)
    wait_tail = _header_wait_tail(night_blob)
    assert _HIDDEN_WAIT in wait_tail, night_blob
    for human in humans:
        assert human.mention not in wait_tail, (
            f"night wait line named {human.name}:\n{wait_tail}"
        )
    assert ": Timeout " not in night_blob, night_blob
    header_before = wait_tail

    night_actors = [
        h for h in humans if roles[h.id] in {"mafia", "doctor", "detective"}
    ]
    assert night_actors, roles
    actor = next((h for h in night_actors if roles[h.id] == "doctor"), night_actors[0])
    remaining = [h for h in night_actors if h.id != actor.id]
    await _submit_mafia_night(actor, thread.id)
    public.capture(harness, thread.id)

    async def _header_still_hidden() -> bool:
        header = _header_message(harness, await _header_row(harness, thread.id))
        return _HIDDEN_WAIT in text(header)

    await harness.wait_for(
        _header_still_hidden,
        timeout=4.0,
        message="header left hidden-actions wait after a night submit",
    )
    header = _header_message(harness, await _header_row(harness, thread.id))
    after_blob = text(header)
    after_tail = _header_wait_tail(after_blob)
    assert _HIDDEN_WAIT in after_tail, after_blob
    assert ": Timeout " not in after_blob, after_blob
    for human in humans:
        assert human.mention not in after_tail, (
            f"header named {human.name} after a night submit:\n{after_tail}"
        )
    assert header_before.split("<t:")[0] == after_tail.split("<t:")[0], (
        f"hidden wait copy changed:\nbefore={header_before!r}\nafter={after_tail!r}"
    )

    if remaining:
        warned = remaining[0]

        async def _warning_dm() -> bool:
            return _TURN_WARNING in _private_blob(warned)

        await harness.wait_for(
            _warning_dm,
            timeout=5.0,
            message="night actor never got a DM turn warning",
        )
        public.capture(harness, thread.id)
        thread_now = "\n".join(text(m) for m in harness.thread_messages(thread.id))
        assert _TURN_WARNING not in thread_now, thread_now
        for other in humans:
            if other.id == warned.id:
                continue
            assert _TURN_WARNING not in _private_blob(other), (
                f"turn warning leaked to {other.name}"
            )

        async def _timeout_dm() -> bool:
            return _HIDDEN_TIMEOUT in _private_blob(warned)

        await harness.wait_for(
            _timeout_dm,
            timeout=5.0,
            message="night actor never got hidden_action_timed_out",
        )
        public.capture(harness, thread.id)
        public_now = public.joined()
        assert _HIDDEN_TIMEOUT not in public_now, public_now
        assert f"{warned.mention} timed out" not in public_now, public_now

    async def _day_header() -> bool:
        header = _header_message(harness, await _header_row(harness, thread.id))
        blob = text(header)
        public.capture(harness, thread.id)
        return ": Timeout " in blob and any(h.mention in blob for h in humans)

    await harness.wait_for(
        _day_header, timeout=8.0, message="day vote header never listed voters"
    )
    header = _header_message(harness, await _header_row(harness, thread.id))
    day_blob = text(header)
    assert _HIDDEN_WAIT not in day_blob, day_blob
    listed = [h for h in humans if f"{h.mention}: Timeout " in day_blob]
    assert listed, day_blob
    peek = await _click_peek(humans[0], thread.id)
    assert _YOUR_ROLE in peek or roles[humans[0].id].title() in peek, peek
    public.capture(harness, thread.id)
    _assert_not_in_public(_YOUR_ROLE, public, detail="role peek after day start")

    replay = await harness.alice.slash(
        "strife",
        subcommand="replay",
        match=row["code"],
        channel=harness.games_channel_id,
    )
    replay_blob = _slash_blob(harness.alice, replay)
    assert _REPLAY_LIVE in replay_blob, replay_blob
    assert _YOUR_ROLE not in replay_blob, replay_blob
    live = await harness.match_row(match_id=row["id"])
    assert live is not None
    assert live["status"] == "live"


async def test_liars_dice_hands_private_until_challenge_reveal(
    harness: BotHarness,
) -> None:
    humans = [harness.alice, harness.bob]
    public = _PublicLog()
    thread = await start_match(
        harness, "liars_dice", creator=harness.alice, joiners=[harness.bob]
    )

    async def _dice_dms() -> bool:
        return all(_YOUR_DICE in _private_blob(h) for h in humans)

    await harness.wait_for(_dice_dms, timeout=8.0, message="dice DMs never arrived")
    public.capture(harness, thread.id)
    hands: dict[int, str] = {}
    blobs = {human.id: _private_blob(human) for human in humans}
    for human in humans:
        match = re.search(rf"{re.escape(_YOUR_DICE)}\s*(.+)", blobs[human.id])
        assert match, blobs[human.id]
        hands[human.id] = match.group(1).strip()
    _assert_not_in_public(_YOUR_DICE, public, detail="dice DM title")
    for human in humans:
        secret = f"{_YOUR_DICE} {hands[human.id]}".rstrip()
        assert secret in blobs[human.id], blobs[human.id]
        for other in humans:
            if other.id == human.id or hands[other.id] == hands[human.id]:
                continue
            assert secret not in blobs[other.id], (
                f"{other.name} saw {human.name}'s dice:\n{blobs[other.id]}"
            )

    peek = await _click_peek(harness.alice, thread.id)
    assert "Your dice" in peek, peek
    alice_hand = hands[harness.alice.id]
    assert alice_hand in peek or any(ch in peek for ch in alice_hand if ch.strip()), (
        peek
    )
    bob_peek_before = _private_blob(harness.bob)
    assert alice_hand not in bob_peek_before or bob_peek_before.count(alice_hand) == (
        1 if hands[harness.bob.id] == alice_hand else 0
    )
    public.capture(harness, thread.id)
    joined = public.joined()
    assert _YOUR_DICE not in joined, joined
    assert _ALL_DICE not in joined, joined
    for human in humans:
        hand = hands[human.id]
        if hand and hand in joined:
            pytest.fail(f"{human.name}'s dice leaked before the challenge:\n{joined}")

    actor, _board = _current_bidder(harness, thread.id, humans)
    await _opening_bid(actor, thread.id)
    public.capture(harness, thread.id)
    challenger = harness.bob if actor.id == harness.alice.id else harness.alice

    async def _liar_enabled() -> bool:
        board = _find_control_message(
            harness.thread_messages(thread.id), source="challenge"
        )
        return any(b.source == "challenge" and not b.disabled for b in buttons(board))

    await harness.wait_for(_liar_enabled, message="Call Liar stayed disabled after bid")
    board = _find_control_message(
        harness.thread_messages(thread.id), source="challenge"
    )
    await challenger.click(board, source="challenge")

    async def _revealed() -> bool:
        public.capture(harness, thread.id)
        return _ALL_DICE in public.joined()

    await harness.wait_for(
        _revealed, timeout=8.0, message="challenge never revealed dice publicly"
    )
    revealed = public.joined()
    assert _ALL_DICE in revealed, revealed
    for human in humans:
        assert hands[human.id] in revealed, (
            f"{human.name}'s dice missing from challenge reveal:\n{revealed[-3000:]}"
        )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    assert row["status"] == "live"
    replay = await harness.alice.slash(
        "strife",
        subcommand="replay",
        match=row["code"],
        channel=harness.games_channel_id,
    )
    assert _REPLAY_LIVE in _slash_blob(harness.alice, replay)


async def test_coup_influence_private_until_revealed(harness: BotHarness) -> None:
    humans = [harness.alice, harness.bob]
    public = _PublicLog()
    thread = await start_match(
        harness, "coup", creator=harness.alice, joiners=[harness.bob]
    )

    async def _board_ready() -> bool:
        messages = harness.thread_messages(thread.id)
        return any(b.source == "peek" for m in messages for b in buttons(m))

    await harness.wait_for(_board_ready, message="coup board never showed Peek")
    public.capture(harness, thread.id)
    peeks: dict[int, str] = {}
    cards: dict[int, set[str]] = {}
    for human in humans:
        peeks[human.id] = await _click_peek(human, thread.id)
        assert _YOUR_CARDS in peeks[human.id], peeks[human.id]
        cards[human.id] = {name for name in _COUP_ROLES if name in peeks[human.id]}
        assert cards[human.id], peeks[human.id]
    public.capture(harness, thread.id)
    joined = public.joined()
    assert _HIDDEN_CARD in joined, joined
    assert "coins" in joined.lower(), joined
    assert _YOUR_CARDS not in joined, joined
    for role in _COUP_ROLES:
        assert f"~~{role}~~" not in joined, joined
        assert role not in joined, f"unrevealed {role} appeared publicly:\n{joined}"

    alice_only = cards[harness.alice.id] - cards[harness.bob.id]
    bob_only = cards[harness.bob.id] - cards[harness.alice.id]
    for role in alice_only:
        assert role not in peeks[harness.bob.id], peeks[harness.bob.id]
        _assert_not_in_public(role, public, detail=f"alice's {role}")
    for role in bob_only:
        assert role not in peeks[harness.alice.id], peeks[harness.alice.id]
        _assert_not_in_public(role, public, detail=f"bob's {role}")

    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    assert row["status"] == "live"
    replay = await harness.alice.slash(
        "strife",
        subcommand="replay",
        match=row["code"],
        channel=harness.games_channel_id,
    )
    replay_blob = _slash_blob(harness.alice, replay)
    assert _REPLAY_LIVE in replay_blob, replay_blob
    assert "Your cards" not in replay_blob, replay_blob


async def test_spyfall_location_private_until_game_ends(harness: BotHarness) -> None:
    humans = [harness.alice, harness.bob, harness.carol]
    public = _PublicLog()
    thread = await start_match(
        harness, "spyfall", creator=harness.alice, joiners=[harness.bob, harness.carol]
    )

    async def _privates_ready() -> bool:
        return any(_YOU_ARE_SPY in _private_blob(h) for h in humans) and any(
            _SECRET_LOCATION in _private_blob(h) for h in humans
        )

    await harness.wait_for(
        _privates_ready, timeout=8.0, message="spyfall private views never arrived"
    )
    public.capture(harness, thread.id)
    spy = next(h for h in humans if _YOU_ARE_SPY in _private_blob(h))
    villagers = [h for h in humans if h.id != spy.id]
    location = None
    for villager in villagers:
        blob = _private_blob(villager)
        match = re.search(r"Secret location:\s*\*\*(.+?)\*\*", blob)
        assert match, blob
        if location is None:
            location = match.group(1)
        else:
            assert match.group(1) == location, blob
    assert location is not None
    assert location in _SPYFALL_LOCATIONS

    _assert_secret_held_by(
        f"{_SECRET_LOCATION} **{location}**",
        villagers[0],
        [spy],
        public,
        detail="secret location",
    )
    for villager in villagers[1:]:
        assert f"{_SECRET_LOCATION} **{location}**" in _private_blob(villager)
    spy_blob = _private_blob(spy)
    assert _YOU_ARE_SPY in spy_blob, spy_blob
    assert _SECRET_LOCATION not in spy_blob, spy_blob
    for villager in villagers:
        assert _YOU_ARE_SPY not in _private_blob(villager), _private_blob(villager)

    joined = public.joined()
    assert _SECRET_LOCATION not in joined, joined
    assert _YOU_ARE_SPY not in joined, joined
    assert _LOCATION_WAS not in joined, joined
    assert f"**Location:** {location}" not in joined, joined

    spy_peek = await _click_peek(spy, thread.id)
    assert _YOU_ARE_SPY.lower() in spy_peek.lower() or "spy" in spy_peek.lower(), (
        spy_peek
    )
    assert location not in spy_peek, spy_peek
    villager_peek = await _click_peek(villagers[0], thread.id)
    assert location in villager_peek, villager_peek
    assert _YOU_ARE_SPY not in villager_peek, villager_peek
    public.capture(harness, thread.id)
    assert _SECRET_LOCATION not in public.joined()

    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    live_replay = await harness.alice.slash(
        "strife",
        subcommand="replay",
        match=row["code"],
        channel=harness.games_channel_id,
    )
    live_blob = _slash_blob(harness.alice, live_replay)
    assert _REPLAY_LIVE in live_blob, live_blob
    assert _SECRET_LOCATION not in live_blob, live_blob
    assert f"**Location:** {location}" not in live_blob, live_blob

    board = _find_control_message(
        spy.visible_messages(thread.id), source="guess_location"
    )
    loc_select = next(s for s in selects(board) if s.source == "location")
    guess = next(v for _label, v in loc_select.options if v == location)
    await spy.select(board, [guess], custom_id=loc_select.custom_id)
    board = harness.discord.get_message(int(board["id"])) or board
    await spy.click(board, source="guess_location")

    async def _finished() -> bool:
        current = await harness.match_row(match_id=row["id"])
        return current is not None and current["status"] != "live"

    await harness.wait_for(
        _finished, timeout=10.0, message="spyfall did not end after spy guess"
    )
    public.capture(harness, thread.id)
    ended = public.joined()
    assert location in ended, ended
    assert _LOCATION_WAS in ended or f"**{location}**" in ended, ended
    finished = await harness.match_row(match_id=row["id"])
    assert finished is not None
    assert finished["status"] == "completed"

    replay = await harness.alice.slash(
        "strife",
        subcommand="replay",
        match=finished["code"],
        channel=harness.games_channel_id,
    )
    replay_blob = _slash_blob(harness.alice, replay)
    assert location in replay_blob, replay_blob
    assert "Spy" in replay_blob or spy.mention in replay_blob, replay_blob


async def test_closed_dms_fall_back_to_ephemeral_peek(harness: BotHarness) -> None:
    harness.discord.close_dms(harness.alice.id)
    public = _PublicLog()
    thread = await start_match(
        harness,
        "spyfall",
        creator=harness.alice,
        joiners=[harness.bob],
        bots=1,
    )
    await harness.settle()
    public.capture(harness, thread.id)

    async def _fallback() -> bool:
        public.capture(harness, thread.id)
        blob = public.joined()
        messages = harness.thread_messages(thread.id)
        has_peek = any(b.source == "peek" for m in messages for b in buttons(m))
        return has_peek and (_DM_FAILED in blob or "Peek" in blob)

    await harness.wait_for(
        _fallback, timeout=8.0, message="closed DMs never showed Peek or dm_failed"
    )
    joined = public.joined()
    if _DM_FAILED not in joined:
        pytest.fail(f"expected match.dm_failed notice in thread:\n{joined[-3000:]}")
    assert harness.alice.name in joined or harness.alice.mention in joined
    assert not any(_SECRET_LOCATION in text(m) for m in harness.alice.dms())
    assert not any(_YOU_ARE_SPY in text(m) for m in harness.alice.dms())

    peek = await _click_peek(harness.alice, thread.id)
    private = _YOU_ARE_SPY in peek or "Secret location" in peek or "spy" in peek.lower()
    assert private, peek
    for other in (harness.bob, harness.carol, harness.dave):
        other_eph = "\n".join(text(m) for m in other.ephemerals())
        if _YOU_ARE_SPY in peek:
            assert _YOU_ARE_SPY not in other_eph, other_eph
        if "Secret location" in peek:
            assert "Secret location" not in other_eph, other_eph
    public.capture(harness, thread.id)
    assert _SECRET_LOCATION not in public.joined()
    assert _YOU_ARE_SPY not in public.joined()


async def test_removed_and_taken_over_seats_lose_private_access(
    harness: BotHarness,
) -> None:
    humans = [harness.alice, harness.bob, harness.carol]
    public = _PublicLog()
    thread = await start_match(
        harness,
        "liars_dice",
        creator=harness.alice,
        joiners=[harness.bob, harness.carol],
    )

    async def _dice_ready() -> bool:
        return all(_YOUR_DICE in _private_blob(h) for h in humans)

    await harness.wait_for(_dice_ready, timeout=8.0, message="dice DMs missing")
    public.capture(harness, thread.id)
    carol_hands = sum(1 for m in harness.carol.dms() if _YOUR_DICE in text(m))
    assert carol_hands >= 1

    result = await harness.carol.slash(
        "strife", subcommand="forfeit", channel=thread.id
    )
    assert _FORFEITED in _slash_blob(harness.carol, result), _slash_blob(
        harness.carol, result
    )
    public.capture(harness, thread.id)

    async def _still_live() -> bool:
        row = await harness.match_row(thread_id=thread.id)
        return row is not None and row["status"] == "live"

    await harness.wait_for(_still_live, message="forfeit ended the three-player match")
    board = _find_control_message(harness.thread_messages(thread.id), source="peek")
    peek_result = await harness.carol.click(board, source="peek")
    peek_blob = _slash_blob(harness.carol, peek_result)
    assert _NOT_A_PLAYER in peek_blob, peek_blob
    assert "Your dice" not in peek_blob, peek_blob

    bob_peek = await _click_peek(harness.bob, thread.id)
    assert "Your dice" in bob_peek, bob_peek

    remaining = [harness.alice, harness.bob]
    actor, _board = _current_bidder(harness, thread.id, remaining)
    taken = actor
    kept = harness.bob if taken.id == harness.alice.id else harness.alice
    taken_hands_before = sum(1 for m in taken.dms() if _YOUR_DICE in text(m))
    taken_dm_count = len(taken.dms())

    async def _takeover() -> bool:
        row = await harness.match_row(thread_id=thread.id)
        if row is None:
            return False
        sources = [m["source"] for m in await harness.moves(row["id"])]
        return "bot_takeover" in sources

    await harness.wait_for(
        _takeover, timeout=12.0, message="current player was never taken over by a bot"
    )
    public.capture(harness, thread.id)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    assert "bot_takeover" in [m["source"] for m in await harness.moves(row["id"])]

    async def _kept_to_act() -> bool:
        try:
            actor, _ = _current_bidder(harness, thread.id, [kept])
            return actor.id == kept.id
        except AssertionError:
            return False

    await harness.wait_for(
        _kept_to_act, timeout=6.0, message="kept seat never got the turn"
    )
    await _opening_bid(kept, thread.id)
    await harness.settle()
    assert sum(1 for m in taken.dms() if _YOUR_DICE in text(m)) == taken_hands_before
    new_dms = taken.dms()[taken_dm_count:]
    leaked = [
        text(m) for m in new_dms if _YOUR_DICE in text(m) or "Your dice" in text(m)
    ]
    assert not leaked, (
        f"taken-over {taken.name} still received private views:\n{leaked}"
    )
    public.capture(harness, thread.id)
