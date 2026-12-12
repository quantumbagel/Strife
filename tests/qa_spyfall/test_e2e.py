"""Spyfall through FakeDiscord. Failing tests are confirmed-bug repros."""

from __future__ import annotations

import pytest

from strife.engine import BotRequest
from strife.engine.players import Move
from tests.harness.bot import BotHarness
from tests.harness.driver import (
    assert_released,
    forfeit,
    live_game,
    select_source,
    start_match,
    wait_finished,
    wait_source,
    wait_spyfall_secrets,
)
from tests.harness.render import (
    all_public_text,
    buttons,
    enabled_select,
    find_lobby,
    private_blob,
    text,
)
from tests.harness.users import FakeUser

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(120)]


def _others(users: list[FakeUser], user: FakeUser) -> list[FakeUser]:
    return [candidate for candidate in users if candidate.id != user.id]


def _is_spy(user: FakeUser) -> bool:
    blob = private_blob(user).lower()
    return "you are the spy" in blob and "secret location" not in blob


async def test_unanimous_guilty_still_convicts_when_voter_leaves_after_voting(
    harness: BotHarness,
) -> None:
    users = [harness.alice, harness.bob, harness.carol]
    thread = await start_match(
        harness, "spyfall", creator=harness.alice, joiners=[harness.bob, harness.carol]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    spy, _location = await wait_spyfall_secrets(harness, users)
    villagers = _others(users, spy)
    accuser, quitter = villagers
    board = await wait_source(harness, thread.id, "accuse")
    await select_source(accuser, board, "target", [str(seats[spy.id])])
    board = harness.discord.get_message(int(board["id"])) or board
    await accuser.click(board, source="accuse")
    board = await wait_source(harness, thread.id, "vote_guilty")
    await quitter.click(board, source="vote_guilty")
    session = harness.bot.sessions.get_game(thread.id)
    assert session is not None
    quitter_seat = seats[quitter.id]

    def _voted() -> bool:
        return any(
            move.source == "vote_guilty" and move.actor_seat == quitter_seat
            for move in session.log.entries
        )

    await harness.wait_for(_voted, timeout=5, message="guilty vote was not logged")
    await forfeit(quitter, thread.id)
    entries = session.log.entries
    vote_at = next(
        index
        for index, move in enumerate(entries)
        if move.source == "vote_guilty" and move.actor_seat == quitter_seat
    )
    forfeit_at = next(
        index
        for index, move in enumerate(entries)
        if move.source == "forfeit" and move.actor_seat == quitter_seat
    )
    assert forfeit_at > vote_at
    assert entries[forfeit_at].args.get("removed") is True
    board = harness.discord.get_message(int(board["id"])) or board
    await accuser.click(board, source="vote_guilty")

    async def _resolved() -> bool:
        current = await harness.match_row(match_id=match_id)
        if current is not None and current["status"] != "live":
            return True
        return "guilty votes" in all_public_text(harness, thread.id)

    await harness.wait_for(_resolved, timeout=8, message="accusation never resolved")
    finished = await harness.match_row(match_id=match_id)
    public = all_public_text(harness, thread.id)
    assert finished is not None and finished["status"] == "completed", public
    results = await harness.player_results(match_id)
    assert results[spy.id] == "loss", (results, public)
    assert results[accuser.id] == "win", (results, public)
    assert results[quitter.id] == "loss", (results, public)


async def test_vote_board_hides_player_who_already_left(harness: BotHarness) -> None:
    users = [harness.alice, harness.bob, harness.carol]
    thread = await start_match(
        harness, "spyfall", creator=harness.alice, joiners=[harness.bob, harness.carol]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    spy, _location = await wait_spyfall_secrets(harness, users)
    quitter, accuser = _others(users, spy)
    notice = await forfeit(quitter, thread.id)
    assert harness.shows(notice, "match.forfeited"), notice
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    assert seats[quitter.id] not in live_game(harness, thread.id).alive
    board = await wait_source(harness, thread.id, "accuse")
    await select_source(accuser, board, "target", [str(seats[spy.id])])
    board = harness.discord.get_message(int(board["id"])) or board
    await accuser.click(board, source="accuse")
    board = await wait_source(harness, thread.id, "vote_guilty")
    blob = text(board)
    assert quitter.mention not in blob, blob


async def test_last_human_villager_forfeit_does_not_crown_both_factions(
    harness: BotHarness,
) -> None:
    for _attempt in range(8):
        thread = await start_match(
            harness, "spyfall", creator=harness.alice, joiners=[], bots=2
        )
        await harness.wait_for(
            lambda: (
                "spy" in private_blob(harness.alice).lower()
                or "secret location" in private_blob(harness.alice).lower()
            ),
            timeout=8,
            message="role DM never arrived",
        )
        row = await harness.match_row(thread_id=thread.id)
        assert row is not None
        match_id = int(row["id"])
        if row["status"] != "live" or _is_spy(harness.alice):
            if row["status"] == "live":
                await forfeit(harness.alice, thread.id)
            await wait_finished(harness, match_id)
            await assert_released(harness, harness.alice)
            continue
        game = live_game(harness, thread.id)
        spy_seat = int(game.spy)
        human_seat = (await harness.player_seats(match_id))[harness.alice.id]
        assert human_seat != spy_seat
        spy_name = game._name(spy_seat)
        seat0_name = game._name(0)
        await forfeit(harness.alice, thread.id)
        finished = await wait_finished(harness, match_id)
        await harness.wait_for(
            lambda: "spy was" in all_public_text(harness, thread.id).lower(),
            timeout=8,
            message="final board never named the spy",
        )
        rows = await harness.db.fetch(
            "SELECT seat_index, result, display_name, is_bot "
            "FROM match_players WHERE match_id = $1 ORDER BY seat_index",
            match_id,
        )
        by_seat = {int(record["seat_index"]): record for record in rows}
        other = next(seat for seat in by_seat if seat not in {spy_seat, human_seat})
        public = all_public_text(harness, thread.id)
        detail = (
            f"status={finished['status']} spy_seat={spy_seat} "
            f"named={seat0_name!r} real={spy_name!r}\n"
            f"outcome={finished['outcome']}\n"
            f"players={[dict(record) for record in rows]}\n{public}"
        )
        spy_won = by_seat[spy_seat]["result"] == "win"
        villager_won = by_seat[other]["result"] == "win"
        assert not (spy_won and villager_won), detail
        if spy_seat != 0:
            assert spy_name in public, detail
            assert f"The spy was **{seat0_name}**" not in public, detail
        return
    pytest.fail("human was the spy on every attempt")


async def test_vote_timeout_is_not_recorded_as_innocent(boot) -> None:
    harness = await boot(
        defaults={
            "turn_timeout_seconds": 12,
            "turn_warning_seconds": 2,
            "play_hang_seconds": 45,
            "turn_timeout_consequence": "skip",
        },
        games={
            "spyfall": {
                "turn_timeout_seconds": 12,
                "turn_warning_seconds": 2,
                "play_hang_seconds": 45,
                "turn_timeout_consequence": "skip",
            }
        },
    )
    users = [harness.alice, harness.bob, harness.carol]
    thread = await start_match(
        harness, "spyfall", creator=harness.alice, joiners=[harness.bob, harness.carol]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    board = await wait_source(harness, thread.id, "accuse")
    seats = await harness.player_seats(match_id)
    spy, _location = await wait_spyfall_secrets(harness, users)
    accuser, voter = _others(users, spy)
    afk_seat = seats[accuser.id]
    await select_source(accuser, board, "target", [str(seats[spy.id])])
    board = harness.discord.get_message(int(board["id"])) or board
    await accuser.click(board, source="accuse")
    board = await wait_source(harness, thread.id, "vote_guilty")
    await voter.click(board, source="vote_guilty")

    async def _resolved() -> bool:
        moves = await harness.moves(match_id)
        return any(move["source"] == "accusation_resolve" for move in moves)

    await harness.wait_for(
        _resolved, timeout=20, message="vote never resolved after the skip timeout"
    )
    moves = await harness.moves(match_id)
    guilty = [move for move in moves if move["source"] == "vote_guilty"]
    timeouts = [
        move
        for move in moves
        if move["source"] == "timeout" and move["actor_seat"] == afk_seat
    ]
    assert len(guilty) == 1, [(m["source"], m["actor_seat"]) for m in moves]
    assert len(timeouts) == 1, [(m["source"], m["actor_seat"]) for m in moves]
    resolved = next(move for move in moves if move["source"] == "accusation_resolve")
    recorded = dict((resolved["arguments"] or {}).get("votes") or {})
    ballot = recorded.get(afk_seat, recorded.get(str(afk_seat)))
    assert ballot != "innocent", recorded


@pytest.mark.timeout(150)
async def test_round_timer_ends_rounds_when_bots_pass_and_the_human_is_afk(
    boot,
) -> None:
    """Each bot pass used to open a fresh round clock, so passing bots and one
    AFK human kept the first round (and the match) open forever."""
    timers = {
        "turn_timeout_seconds": 6,
        "turn_warning_seconds": 2,
        "play_hang_seconds": 60,
        "turn_timeout_consequence": "skip",
    }
    harness = await boot(defaults=dict(timers), games={"spyfall": dict(timers)})
    thread = await start_match(
        harness, "spyfall", creator=harness.alice, joiners=[], bots=2
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    game = live_game(harness, thread.id)

    async def _always_pass(request: BotRequest) -> Move:
        return Move(actor_seat=request.seat, source="pass", args={})

    # Bots that only pass (as a bot spy always does) are the stuck case.
    game.bot_move = _always_pass
    finished = await wait_finished(harness, match_id, timeout=100)
    assert finished["status"] == "completed", finished
    moves = await harness.moves(match_id)
    sources = [move["source"] for move in moves]
    assert "limit_reached" in sources, sources
    round_timeouts = [
        move
        for move in moves
        if move["source"] == "timeout" and move["actor_seat"] is None
    ]
    assert len(round_timeouts) == 5, sources
    # A bot passes at most once a round; the rest of the round waits on Alice.
    assert sources.count("pass") <= 2 * 5, sources


async def test_spyfall_ready_rejects_fewer_than_three_players(
    harness: BotHarness,
) -> None:
    await harness.alice.slash("play", game="spyfall", channel=harness.games_channel_id)
    await harness.wait_for(
        lambda: any(
            button.source == "join"
            for message in harness.discord.messages_in(harness.games_channel_id)
            for button in buttons(message)
        ),
        timeout=10,
        message="spyfall lobby was not posted",
    )
    alone = await harness.alice.slash(
        "strife", subcommand="lobby ready", channel=harness.games_channel_id
    )
    assert harness.shows(alone.text(), "errors.need_players")
    lobby = find_lobby(harness, source="join", channel_id=harness.games_channel_id)
    await harness.bob.click(lobby, source="join")
    pair = await harness.alice.slash(
        "strife", subcommand="lobby ready", channel=harness.games_channel_id
    )
    assert harness.shows(pair.text(), "errors.need_players")
    assert harness.discord.newest_thread(harness.games_channel_id) is None


async def test_eight_players_keep_location_secret_and_fit_the_guess_menu(
    harness: BotHarness,
) -> None:
    humans = [
        harness.alice,
        harness.bob,
        harness.carol,
        harness.dave,
        harness.eve,
    ]
    thread = await start_match(
        harness,
        "spyfall",
        creator=harness.alice,
        joiners=humans[1:],
        bots=3,
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    seats = await harness.player_seats(int(row["id"]))

    async def _dealt() -> bool:
        return all(private_blob(user) for user in humans)

    await harness.wait_for(_dealt, timeout=15, message="role DMs never arrived")
    game = live_game(harness, thread.id)
    location = game.location
    spy_seat = int(game.spy)
    for user in humans:
        blob = private_blob(user)
        if seats[user.id] == spy_seat:
            assert "you are the spy" in blob.lower(), blob
            assert "Secret location:" not in blob
            assert location not in blob
        else:
            assert f"Secret location: **{location}**" in blob, blob
            assert "you are the spy" not in blob.lower()
    board = await wait_source(harness, thread.id, "guess_location")
    locations = enabled_select(board, "location")
    targets = enabled_select(board, "target")
    assert locations is not None and len(locations.options) == 25
    assert targets is not None and len(targets.options) == 8
    public = all_public_text(harness, thread.id)
    assert "Secret location" not in public
    assert "You are the spy" not in public
    assert len(public) > 0
