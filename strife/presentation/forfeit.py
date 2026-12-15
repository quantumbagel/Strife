from __future__ import annotations

from typing import TYPE_CHECKING

import discord

from strife.presentation.components import ButtonStyle
from strife.presentation.feedback import (
    FeedbackAction,
    build_feedback_view,
    send_ephemeral_feedback,
)
from strife.presentation.style import notice_view
from strife.routing import prefixes as P
from strife.session.errors import SessionError

if TYPE_CHECKING:
    from strife.lifecycle.service import LifecycleService
    from strife.matchmaking.service import LobbyService
    from strife.session import GameSession


def forfeit_target(
    lifecycle: LifecycleService, thread_id: int, user_id: int
) -> GameSession:
    """Check the requested thread; occupancy must never select a replacement."""
    session = lifecycle.registries.get_game(thread_id)
    if session is None or session._match_id is None:
        raise SessionError("no_session")
    if lifecycle._session_blocked(session):
        raise SessionError("game_ending")
    loc = lifecycle.registries.location_of(user_id)
    seat = session._seat_for_user(user_id)
    if (
        loc is None
        or loc.kind != "game"
        or loc.thread_id != thread_id
        or seat is None
        or seat in session._removed_seats
    ):
        raise PermissionError
    return session


def offers_forfeit_action(interaction: discord.Interaction) -> bool:
    """Don't edit unrelated messages or accept a button retired by Cancel."""
    message = interaction.message
    custom_id = (interaction.data or {}).get("custom_id")
    if not message or not message.flags.ephemeral or not custom_id:
        return False
    panel = discord.ui.LayoutView.from_message(message)
    return any(
        isinstance(item, discord.ui.Button)
        and not item.disabled
        and item.custom_id == custom_id
        for item in panel.walk_children()
    )


async def cancel_forfeit_prompt(
    interaction: discord.Interaction, lobby: LobbyService, thread_id: int
) -> None:
    view = notice_view(
        title=lobby.text.get("forfeit.cancelled"), emoji=lobby.emoji.get("success")
    )
    await interaction.response.edit_message(
        view=lobby.compiler.compile(view, resource_id=thread_id, prefix=P.FORFEIT)
    )


async def send_forfeit_prompt(
    interaction: discord.Interaction, lobby: LobbyService, session: GameSession
) -> None:
    # Keep both snowflakes and the match ID inline in the signed custom ID so
    # a restart doesn't lose the confirmation to the in-memory payload cache.
    payload = {"u": interaction.user.id, "m": session._match_id}
    view = build_feedback_view(
        icon=lobby.emoji.get_game_emoji(session.game_key),
        title=lobby.text.get(
            "forfeit.title", game=session.game.metadata.name, code=session._match_code
        ),
        body=lobby.text.get("forfeit.body"),
        actions=[
            FeedbackAction(
                label_key="forfeit.cancel",
                style=ButtonStyle.SECONDARY,
                source="cancel",
                payload=payload,
            ),
            FeedbackAction(
                label_key="forfeit.confirm",
                style=ButtonStyle.DANGER,
                source="confirm",
                payload=payload,
            ),
        ],
        text=lobby.text,
    )
    await send_ephemeral_feedback(
        interaction,
        view,
        compiler=lobby.compiler,
        prefix=P.FORFEIT,
        resource_id=session.thread_id,
    )
