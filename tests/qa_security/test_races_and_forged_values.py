"""Races, forged select values, wrong-user peeks, and lobby/modal abuse."""

from __future__ import annotations

import asyncio

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import (
    create_lobby,
    forfeit,
    live_game,
    open_settings,
    open_settings_tab,
    start_match,
    wait_finished,
    wait_source,
)
from tests.harness.render import all_public_text, selects, text
from tests.qa_security.helpers import (
    actor_user,
    board_with_tiles,
    button_by_source,
    component_limit_problems,
    decode,
    modal_text_values,
    select_by_source,
)

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(180)]


async def test_concurrent_clicks_apply_one_move(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = board_with_tiles(harness, thread.id)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    tile = button_by_source(board, "tile_00")
    assert tile.custom_id

    # Out of turn, spectator, and a double click, all at once.
    await asyncio.gather(
        harness.alice.click_custom_id(board, tile.custom_id),
        harness.alice.click_custom_id(board, tile.custom_id),
        harness.alice.click_custom_id(board, tile.custom_id),
        harness.bob.click_custom_id(board, tile.custom_id),
        harness.carol.click_custom_id(board, tile.custom_id),
    )
    moves = await harness.moves(match_id)
    tile_moves = [m for m in moves if m["source"] == "tile_00"]
    assert len(tile_moves) == 1, [m["source"] for m in moves]
    assert len(moves) == 1, [m["source"] for m in moves]
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"

    updated = harness.discord.get_message(int(board["id"])) or board
    occupied = button_by_source(updated, "tile_00")
    rejected = await harness.bob.click_custom_id(updated, occupied.custom_id)
    assert harness.shows(rejected.text(), "errors.invalid_action") or harness.shows(
        rejected.text(), "common.cannot_act"
    ), rejected.text()
    moves_after = await harness.moves(match_id)
    assert len(moves_after) == 1


async def test_concurrent_connect_four_column_applies_once(harness: BotHarness) -> None:
    c4 = await start_match(
        harness, "connect_four", creator=harness.alice, joiners=[harness.bob]
    )
    c4_board = await wait_source(harness, c4.id, "col_0")
    c4_row = await harness.match_row(thread_id=c4.id)
    assert c4_row is not None
    c4_id = int(c4_row["id"])
    col = button_by_source(c4_board, "col_0")
    missing = decode(harness, col.custom_id)
    # Build a sibling id for a column the board does not have by clicking the
    # real control with a forged source only if we can find col_9. The signed
    # id is for col_0; a second user racing it must not place two pieces.
    await asyncio.gather(
        harness.alice.click_custom_id(c4_board, col.custom_id),
        harness.alice.click_custom_id(c4_board, col.custom_id),
        harness.bob.click_custom_id(c4_board, col.custom_id),
        harness.eve.click_custom_id(c4_board, col.custom_id),
    )
    c4_moves = await harness.moves(c4_id)
    assert len([m for m in c4_moves if m["source"] == "col_0"]) == 1, [
        m["source"] for m in c4_moves
    ]
    assert (await harness.match_row(match_id=c4_id))["status"] == "live"
    assert missing.source == "col_0"


async def test_spyfall_villager_guess_does_not_end_or_reveal(
    harness: BotHarness,
) -> None:
    users = [harness.alice, harness.bob, harness.carol]
    thread = await start_match(
        harness, "spyfall", creator=harness.alice, joiners=[harness.bob, harness.carol]
    )
    board = await wait_source(harness, thread.id, "guess_location")
    game = live_game(harness, thread.id)
    location = str(game.location)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    spy = next(u for u in users if seats[u.id] == int(game.spy))
    villager = next(u for u in users if u.id != spy.id)

    loc = select_by_source(board, "location")
    problems = component_limit_problems(board)
    assert not problems, problems
    assert location in {value for _label, value in loc.options}

    # Location not in the list, then the true location from a non-spy.
    bogus = await villager.click_custom_id(
        board, loc.custom_id, component_type=loc.component_type, values=["Not A Place"]
    )
    assert harness.shows(bogus.text(), "errors.invalid_action"), bogus.text()
    await villager.select(board, [location], custom_id=loc.custom_id)
    board = harness.discord.get_message(int(board["id"])) or board
    guessed = await villager.click(board, source="guess_location")
    still = await harness.match_row(match_id=match_id)
    assert still is not None and still["status"] == "live", guessed.text()
    public = all_public_text(harness, thread.id)
    assert f"**Location:** {location}" not in public, public[-1500:]
    assert "You are the spy" not in public

    peek = button_by_source(board, "peek")
    spectator = await harness.eve.click(board, custom_id=peek.custom_id)
    assert harness.shows(spectator.text(), "errors.not_a_player"), spectator.text()
    assert "You are the spy" not in spectator.text()
    assert "Secret location" not in spectator.text()
    own = await villager.click(board, custom_id=peek.custom_id)
    assert "Secret location" in own.text() and f"**{location}**" in own.text(), own.text()
    assert "You are the spy" not in own.text()
    # Peek targeted at the spy's seat still returns the clicker's secret.
    forged = await villager.click_custom_id(
        board, peek.custom_id, values=[str(game.spy)]
    )
    assert "You are the spy" not in forged.text(), forged.text()
    assert location in forged.text(), forged.text()


async def test_coup_rejects_unlisted_actions_and_hides_cards(
    harness: BotHarness,
) -> None:
    users = [harness.alice, harness.bob]
    thread = await start_match(
        harness, "coup", creator=harness.alice, joiners=[harness.bob]
    )
    board = await wait_source(harness, thread.id, "submit_action")
    problems = component_limit_problems(board)
    assert not problems, problems
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])
    actor = actor_user(harness, thread.id, users)
    other = next(u for u in users if u.id != actor.id)
    game = live_game(harness, thread.id)
    coins_before = dict(game.coins)
    action = select_by_source(board, "action")
    offered = {value for _label, value in action.options}
    assert "assassinate" not in offered, offered
    assert "coup" not in offered, offered

    for illegal in ("assassinate", "coup", "nope", "-1", "💀"):
        rejected = await actor.click_custom_id(
            board,
            action.custom_id,
            component_type=action.component_type,
            values=[illegal],
        )
        assert harness.shows(rejected.text(), "errors.invalid_action"), (
            illegal,
            rejected.text(),
        )
    game = live_game(harness, thread.id)
    assert dict(game.coins) == coins_before
    assert game.state_phase == "turn"
    assert (await harness.match_row(match_id=match_id))["status"] == "live"

    peek = button_by_source(board, "peek")
    own = await actor.click(board, custom_id=peek.custom_id)
    assert "Your cards" in own.text(), own.text()
    public = all_public_text(harness, thread.id)
    assert "Your cards" not in public
    stolen = await other.click_custom_id(
        board, peek.custom_id, values=[str(game.current)]
    )
    assert "Your cards" in stolen.text(), stolen.text()
    # The other player's peek is their own hand, not the actor's private line.
    actor_hand = " ".join(card.title() for card in game.hands[game.current])
    other_seat = next(s for s in game.hands if s != game.current)
    other_hand = " ".join(card.title() for card in game.hands[other_seat])
    if actor_hand != other_hand:
        assert actor_hand not in stolen.text(), stolen.text()
    spectator = await harness.eve.click(board, custom_id=peek.custom_id)
    assert harness.shows(spectator.text(), "errors.not_a_player"), spectator.text()
    assert "Your cards" not in spectator.text()

    # Out of turn submit does nothing.
    blocked = await other.click(board, source="submit_action")
    assert harness.shows(blocked.text(), "common.cannot_act"), blocked.text()
    assert live_game(harness, thread.id).state_phase == "turn"


async def test_liars_dice_button_cannot_override_face_past_validation(
    harness: BotHarness,
) -> None:
    users = [harness.alice, harness.bob]
    thread = await start_match(
        harness, "liars_dice", creator=harness.alice, joiners=[harness.bob]
    )
    board = await wait_source(harness, thread.id, "bid")
    problems = component_limit_problems(board)
    assert not problems, problems
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    actor = actor_user(harness, thread.id, users)
    other = next(u for u in users if u.id != actor.id)
    quantity = select_by_source(board, "quantity")
    face = select_by_source(board, "value")
    await actor.select(board, ["1"], custom_id=quantity.custom_id)
    board = harness.discord.get_message(int(board["id"])) or board
    face = select_by_source(board, "value")
    legal_faces = {value for _label, value in face.options}
    assert "2" in legal_faces
    await actor.select(board, ["2"], custom_id=face.custom_id)
    board = harness.discord.get_message(int(board["id"])) or board
    bid = button_by_source(board, "bid")

    # The form field is named "value", and a button click's unsigned value
    # overrides it. Validation must still reject faces that were not legal.
    for illegal in ("1", "7", "99", "-3", "0", "nope"):
        rejected = await actor.click_custom_id(board, bid.custom_id, values=[illegal])
        game = live_game(harness, thread.id)
        assert game.current_bid is None, (illegal, game.current_bid, rejected.text())
        assert (await harness.match_row(match_id=match_id))["status"] == "live"

    out_of_turn = await other.click_custom_id(board, bid.custom_id, values=["6"])
    assert harness.shows(out_of_turn.text(), "common.cannot_act"), out_of_turn.text()
    assert live_game(harness, thread.id).current_bid is None

    peek = button_by_source(board, "peek")
    spectator = await harness.eve.click(board, custom_id=peek.custom_id)
    assert harness.shows(spectator.text(), "errors.not_a_player"), spectator.text()
    own = await actor.click(board, custom_id=peek.custom_id)
    assert "Your dice" in own.text() or "die" in own.text().lower(), own.text()
    public = all_public_text(harness, thread.id)
    assert own.text().strip() not in public


async def test_lobby_settings_ignore_non_creator_and_out_of_range(
    harness: BotHarness,
) -> None:
    lobby_msg = await create_lobby(harness, harness.alice, "liars_dice")
    view = await open_settings(harness.alice, lobby_msg)
    view = await open_settings_tab(harness.alice, view, "rules")
    dice = next(
        sel
        for sel in selects(view)
        if sel.options and all(value.isdigit() for _label, value in sel.options)
    )
    loc = harness.bot.sessions.location_of(harness.alice.id)
    assert loc is not None
    lobby = harness.bot.sessions.get_lobby(loc.thread_id)
    assert lobby is not None
    assert int(lobby.settings.get("dice_count", 5)) == 5

    stolen = await harness.bob.click_custom_id(
        view, dice.custom_id, component_type=dice.component_type, values=["2"]
    )
    assert harness.shows(stolen.text(), "lobby.creator_only"), stolen.text()
    assert int(lobby.settings.get("dice_count", 5)) == 5

    for raw in ("99", "-1", "0", "1", "nope", "2.5", "💀"):
        rejected = await harness.alice.click_custom_id(
            view, dice.custom_id, component_type=dice.component_type, values=[raw]
        )
        assert int(lobby.settings.get("dice_count", 5)) == 5, (raw, rejected.text())

    # A legal value still applies, so the control itself works.
    await harness.alice.select(view, ["2"], custom_id=dice.custom_id)
    assert int(lobby.settings.get("dice_count")) == 2

    # Join uses the clicking user, not a forged id in values.
    join = button_by_source(lobby_msg, "join")
    await harness.bob.click_custom_id(lobby_msg, join.custom_id, values=[str(harness.dave.id)])
    member_ids = {m.user_id for m in lobby.members}
    assert harness.bob.id in member_ids
    assert harness.dave.id not in member_ids


async def test_clock_modal_rejects_junk_and_non_creator(harness: BotHarness) -> None:
    lobby_msg = await create_lobby(harness, harness.alice, "chess")
    view = await open_settings(harness.alice, lobby_msg)
    view = await open_settings_tab(harness.alice, view, "rules")
    clock = None
    for button in selects(view):
        pass
    from tests.harness.render import buttons as all_buttons

    for button in all_buttons(view):
        if not button.custom_id or button.source != "opt_modal":
            continue
        route = decode(harness, button.custom_id)
        if route.payload.get("option_key") == "clock_minutes":
            clock = button
            break
    assert clock is not None and clock.custom_id
    loc = harness.bot.sessions.location_of(harness.alice.id)
    assert loc is not None
    lobby = harness.bot.sessions.get_lobby(loc.thread_id)
    assert lobby is not None
    assert int(lobby.settings.get("clock_minutes", 0)) == 0

    opened = await harness.alice.click(view, custom_id=clock.custom_id)
    assert opened.modal, opened.text()

    stolen = await harness.bob.submit_modal(
        opened, **modal_text_values(opened.modal, "15")
    )
    assert int(lobby.settings.get("clock_minutes", 0)) == 0, stolen.text()

    for raw in ("-1", "181", "999999", "nope", "💥", "1e2", "  ", "+"):
        again = await harness.alice.click(view, custom_id=clock.custom_id)
        assert again.modal, again.text()
        await harness.alice.submit_modal(again, **modal_text_values(again.modal, raw))
        assert int(lobby.settings.get("clock_minutes", 0)) == 0, raw
        assert harness.bot.sessions.get_lobby(loc.thread_id) is lobby

    good = await harness.alice.click(view, custom_id=clock.custom_id)
    await harness.alice.submit_modal(good, **modal_text_values(good.modal, "15"))
    assert int(lobby.settings.get("clock_minutes", 0)) == 15


async def test_double_forfeit_ends_once(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    await asyncio.gather(
        forfeit(harness.alice, thread.id),
        forfeit(harness.alice, thread.id),
        forfeit(harness.bob, thread.id),
    )
    finished = await wait_finished(harness, match_id)
    assert finished["status"] in {"completed", "abandoned"}
    results = await harness.player_results(match_id)
    assert results, results
    assert set(results.values()) <= {"win", "loss", "draw"}
    assert list(results.values()).count("win") <= 1 or finished["status"] == "abandoned"
