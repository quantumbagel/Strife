"""Chess slash moves must not be able to abandon a live match."""

from __future__ import annotations

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import forfeit, start_match, wait_finished
from tests.harness.render import all_public_text, text
from tests.qa_security.helpers import actor_user

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(120)]


def _board_text(harness: BotHarness, board_id: int) -> str:
    return text(harness.discord.get_message(board_id) or {})


async def test_huge_illegal_chess_move_does_not_abandon_match(
    harness: BotHarness,
) -> None:
    """A slash string Discord allows (under 6000 chars) must not crash the session.

    Short illegal moves are re-prompted. A multi-thousand-character illegal move
    is echoed into the board lead and must be rejected the same way.
    """
    users = [harness.alice, harness.bob]
    thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"color": "white"},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])
    board_id = int(row["board_message_id"])
    actor = actor_user(harness, thread.id, users)
    other = next(u for u in users if u.id != actor.id)

    short = await other.slash(
        "chess", subcommand="move", move="e4", channel=thread.id
    )
    assert harness.shows(short.text(), "common.cannot_act"), short.text()
    spectator = await harness.carol.slash(
        "chess", subcommand="move", move="e4", channel=thread.id
    )
    assert harness.shows(spectator.text(), "errors.not_a_player"), spectator.text()
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"

    refused = await actor.slash(
        "chess", subcommand="move", move="zzzz", channel=thread.id
    )
    assert not harness.shows(refused.text(), "match.session_crashed"), refused.text()

    async def _short_refused() -> bool:
        return "Invalid or illegal move: 'zzzz'" in _board_text(harness, board_id)

    await harness.wait_for(
        _short_refused, timeout=15.0, message="short illegal move was not refused"
    )
    still = await harness.match_row(match_id=match_id)
    assert still is not None and still["status"] == "live"

    # Discord string options accept up to 6000 characters. 5000 is over the
    # 4000-character component text limit if the raw move is rendered.
    bomb = "Z" * 5000
    submitted = await actor.slash(
        "chess", subcommand="move", move=bomb, channel=thread.id
    )
    assert not harness.shows(submitted.text(), "match.session_crashed"), submitted.text()

    async def _settled() -> bool:
        current = await harness.match_row(match_id=match_id)
        if current is not None and current["status"] != "live":
            return True
        blob = all_public_text(harness, thread.id)
        if harness.shows(blob, "match.session_crashed"):
            return True
        return "Invalid or illegal move:" in _board_text(harness, board_id) and (
            "zzzz" not in _board_text(harness, board_id)
            or "Z" * 40 in _board_text(harness, board_id)
        )

    await harness.wait_for(
        _settled, timeout=20.0, message="huge illegal move never resolved"
    )
    finished = await harness.match_row(match_id=match_id)
    assert finished is not None
    public = all_public_text(harness, thread.id)
    assert finished["status"] == "live", (
        f"status={finished['status']} public={public[-1500:]}"
    )
    assert not harness.shows(public, "match.session_crashed"), public[-1500:]

    # The seat to move can still play. A crash would have abandoned the row.
    follow = await actor.slash(
        "chess", subcommand="move", move="e4", channel=thread.id
    )
    assert not harness.shows(follow.text(), "common.error"), follow.text()
    assert harness.bot.sessions.get_game(thread.id) is not None

    blob = await forfeit(actor, thread.id)
    assert harness.shows(blob, "match.forfeited"), blob
    ended = await wait_finished(harness, match_id)
    assert ended["status"] != "live"
