from __future__ import annotations

from datetime import datetime

from strife.config.text import TextConfig
from strife.lifecycle.results import outcome_caption
from strife.persistence.repositories import MatchDetail
from strife.presentation import style
from strife.presentation.components import (
    ActionRow,
    Button,
    ButtonStyle,
    Container,
    LayoutView,
    small_text,
)
from strife.presentation.emoji import EmojiResolver
from strife.presentation.roster import bot_label, player_mention
from strife.routing import prefixes as P


def _merge_frame_into(container: Container, frame_view: LayoutView) -> None:
    for child in frame_view.children:
        if isinstance(child, Container):
            container.children.extend(child.children)
        elif isinstance(child, ActionRow):
            container.add_action_row(child)
        else:
            container.children.append(child)


def _meta_line(match: MatchDetail, emoji: EmojiResolver) -> str | None:
    parts: list[str] = []

    player_labels = [
        player_mention(
            user_id=p.user_id,
            display_name=p.display_name,
            is_bot=p.is_bot,
            emoji=emoji,
        )
        for p in sorted(match.players, key=lambda p: p.seat_index)
    ]
    if player_labels:
        joiner = " vs " if len(player_labels) == 2 else ", "
        parts.append(f"{emoji.get('user')} {joiner.join(player_labels)}")

    if match.started_at and match.ended_at:
        seconds = int((match.ended_at - match.started_at).total_seconds())
        mins, secs = divmod(seconds, 60)
        duration = f"{mins}m {secs}s" if mins else f"{secs}s"
        parts.append(f"{emoji.get('timer')} {duration}")

    if not parts:
        return None
    return " • ".join(parts)


def build_replay_view(
    match: MatchDetail,
    frame_index: int,
    total: int,
    *,
    owner_id: int,
    frame_view: LayoutView | None = None,
    takeover_info: dict | None = None,
    timestamp: datetime | None = None,
    turn_label: str | None = None,
    text: TextConfig,
    game_name: str,
    emoji: EmojiResolver,
) -> LayoutView:
    view = LayoutView()
    container = Container()

    title = text.get(
        "replay.title",
        code=match.code,
        game_name=game_name,
        forward_emoji=emoji.get("forward"),
    )
    style.add_header(container, title, emoji=emoji.get_game_emoji(match.game_key))
    meta = _meta_line(match, emoji)
    if meta:
        style.add_subtitle(container, meta)

    outcome_dict = match.outcome or {}
    summary = outcome_dict.get("summary") or outcome_dict
    winner_seat = summary.get("winner")
    winner_label = summary.get("winning_faction") or summary.get("winner_faction")
    if isinstance(winner_seat, int):
        winner_player = next(
            (p for p in match.players if p.seat_index == winner_seat), None
        )
        if winner_player:
            winner_label = player_mention(
                user_id=winner_player.user_id,
                display_name=winner_player.display_name,
                is_bot=winner_player.is_bot,
                emoji=emoji,
            )
        else:
            winner_label = f"Seat {winner_seat}"
    caption = outcome_caption(
        description=outcome_dict.get("description") or summary.get("description"),
        winner=winner_label,
        results=(player.result for player in match.players),
        status=match.status,
        text=text,
        emoji=emoji,
    )

    # The engine's default Step N is zero-based, unlike the action counter.
    if turn_label and turn_label not in {
        f"Action {frame_index + 1}",
        f"Step {frame_index}",
    }:
        turn_info = text.get(
            "replay.action_label_detail",
            current=frame_index + 1,
            total=total,
            label=turn_label,
        )
    else:
        turn_info = text.get(
            "replay.action_label", current=frame_index + 1, total=total
        )
    if timestamp:
        turn_info += f" • <t:{int(timestamp.timestamp())}:f>"
    style.add_body(container, f"{caption}\n{small_text(turn_info)}")
    if takeover_info or frame_view:
        style.add_divider(container)

    if takeover_info:
        display_name = takeover_info.get("display_name")
        reason = takeover_info.get("reason", "timeout")
        info_type = takeover_info.get("type", "bot_takeover")
        user_id = takeover_info.get("user_id")
        is_bot = takeover_info.get("is_bot", False)
        if user_id is not None or is_bot:
            name_label = player_mention(
                user_id=user_id,
                display_name=display_name,
                is_bot=is_bot or user_id is None,
                emoji=emoji,
            )
        elif display_name:
            name_label = bot_label(emoji, display_name)
        else:
            name_label = "Unknown"

        if info_type == "bot_takeover":
            reason_str = (
                text.get("replay.reason_inactivity") if reason == "timeout" else reason
            )
            notice = text.get(
                "replay.notice_bot_takeover",
                error_emoji=emoji.get("error"),
                name=name_label,
                reason=reason_str,
            )
        else:  # removal
            action_str = (
                text.get("replay.action_timed_out")
                if reason == "timeout"
                else text.get("replay.action_forfeited")
            )
            notice = text.get(
                "replay.notice_removal",
                error_emoji=emoji.get("error"),
                name=name_label,
                action=action_str,
            )
        style.add_body(container, notice)
        if frame_view:
            style.add_divider(container)

    if frame_view:
        _merge_frame_into(container, frame_view)
        if getattr(frame_view, "files", None):
            view.files.extend(frame_view.files)

    view.add_container(container)
    if total <= 1:
        return view

    nav = ActionRow()
    nav.add_button(
        Button(
            source="first",
            label=text.get("common.first"),
            style=ButtonStyle.SECONDARY,
            emoji="first",
            route_prefix=P.R_NAV,
            payload={"owner": owner_id, "frame": 0},
            disabled=frame_index <= 0,
        )
    )
    nav.add_button(
        Button(
            source="prev",
            label=text.get("common.prev"),
            style=ButtonStyle.SECONDARY,
            emoji="previous",
            route_prefix=P.R_NAV,
            payload={"owner": owner_id, "frame": max(0, frame_index - 1)},
            disabled=frame_index <= 0,
        )
    )
    nav.add_button(
        Button(
            source="jump",
            label=text.get("replay.jump"),
            style=ButtonStyle.SECONDARY,
            route_prefix=P.R_NAV,
            payload={
                "owner": owner_id,
                "jump": True,
                "total": total,
                "frame": frame_index,
            },
        )
    )
    nav.add_button(
        Button(
            source="next",
            label=text.get("common.next"),
            style=ButtonStyle.SECONDARY,
            emoji="next",
            route_prefix=P.R_NAV,
            payload={"owner": owner_id, "frame": min(total - 1, frame_index + 1)},
            disabled=frame_index >= total - 1,
        )
    )
    nav.add_button(
        Button(
            source="last",
            label=text.get("common.last"),
            style=ButtonStyle.SECONDARY,
            emoji="last",
            route_prefix=P.R_NAV,
            payload={"owner": owner_id, "frame": max(0, total - 1)},
            disabled=frame_index >= total - 1,
        )
    )
    container.add_action_row(nav)
    return view
