from __future__ import annotations

import re
from itertools import islice

from strife.config.text import TextConfig
from strife.engine.metadata import GameMetadata
from strife.matchmaking.lobby import Lobby
from strife.presentation.components import (
    ActionRow,
    Button,
    ButtonStyle,
    Container,
    LayoutView,
    Section,
    Select,
    SelectChoice,
    TextDisplay,
    TextSize,
)
from strife.presentation.emoji import EmojiResolver
from strife.presentation.roster import member_line
from strife.presentation.settings import SELECT_OPTION_LIMIT, format_settings_rules
from strife.presentation.style import (
    add_body,
    add_divider,
    add_header,
    add_section,
    add_subtitle,
)
from strife.routing import prefixes as P

# Further requests stay available through the approve and deny commands.
_JOIN_REQUEST_MENU_PAGES = 2


def _pending_request_pages(
    pending: dict[int, str],
) -> tuple[list[list[tuple[int, str]]], int]:
    """Newest requests first, at most two menus of 25."""
    cap = SELECT_OPTION_LIMIT * _JOIN_REQUEST_MENU_PAGES
    listed = list(islice(reversed(pending.items()), cap))
    pages = [
        listed[start : start + SELECT_OPTION_LIMIT]
        for start in range(0, len(listed), SELECT_OPTION_LIMIT)
    ]
    return pages, len(pending) - len(listed)


def rule_label(label: str) -> str:
    # Keep plugin keys and values (e.g. first_move=creator) intact on the wire.
    return re.sub(r"\bCreator\b", "Host", label)


def lobby_rules(lobby: Lobby, meta: GameMetadata, text: TextConfig) -> str:
    requested = {
        option.key: lobby.settings.get(option.key, option.default)
        for option in meta.settings
    }
    players = lobby.total_players
    effective = (
        meta.effective_settings(requested, players)
        if meta.effective_settings is not None
        else None
    )
    lines = format_settings_rules(
        meta.settings,
        requested,
        on_label=text.get("lobby.on_label"),
        off_label=text.get("lobby.off_label"),
        effective=effective,
        adjusted=lambda line, value: text.get(
            "lobby.rule_adjusted", rule=line, requested=value, players=players
        ),
    )
    return rule_label("\n".join(lines))


def player_lines(
    lobby: Lobby, emoji: EmojiResolver, text: TextConfig, owner_ids: frozenset[int]
) -> list[str]:
    ready, waiting = text.get("lobby.ready"), text.get("lobby.not_ready")
    return [
        member_line(
            emoji,
            user_id=member.user_id,
            display_name=member.display_name,
            owner_ids=owner_ids,
            creator_id=lobby.creator_id,
            suffix=f"({ready if member.user_id in lobby.ready else waiting})",
        )
        for member in lobby.members
    ]


def _add_requests(
    container: Container,
    lobby: Lobby,
    emoji: EmojiResolver,
    text: TextConfig,
    full: bool,
) -> None:
    pages, hidden = _pending_request_pages(lobby.pending_requests)
    add_divider(container)
    add_section(
        container,
        text.get(
            "lobby.join_requests_title",
            count=len(lobby.pending_requests) - hidden,
            user_emoji=emoji.get("user"),
        ),
    )
    add_subtitle(container, text.get("lobby.join_requests_creator_hint"))
    if full:
        add_subtitle(container, text.get("lobby.approve_full_hint"))
    if hidden:
        add_subtitle(container, text.get("lobby.join_requests_more", count=hidden))
    for index, page in enumerate(pages):
        for action, prefix, icon in (
            ("approve", P.LOBBY_APPROVE, "success"),
            ("deny", P.LOBBY_DENY, "error"),
        ):
            if full and action == "approve":
                continue
            placeholder = (
                text.get(f"lobby.{action}_request_placeholder")
                if len(pages) == 1
                else text.get(
                    f"lobby.{action}_request_page_placeholder",
                    page=index + 1,
                    pages=len(pages),
                )
            )
            menu = Select(
                source=action,
                placeholder=placeholder,
                choices=[
                    SelectChoice(
                        label=name,
                        value=str(uid),
                        description=text.get(f"lobby.{action}_request_desc"),
                        emoji=icon,
                    )
                    for uid, name in page
                ],
                route_prefix=prefix,
                resource_id=lobby.thread_id,
                payload={"page": index} if index else None,
            )
            container.add_action_row(ActionRow().add_select(menu))


def build_lobby_view(
    lobby: Lobby,
    meta: GameMetadata,
    emoji: EmojiResolver,
    text: TextConfig,
    *,
    owner_ids: frozenset[int] = frozenset(),
) -> LayoutView:
    game_emoji = emoji.get_game_emoji(meta.key)
    title = text.get("lobby.title", game_name=meta.name)
    container = Container()
    if meta.how_to_play_link:
        section = Section(
            accessory=Button(
                label=text.get("lobby.how_to_play"),
                style=ButtonStyle.LINK,
                emoji="learn",
                url=meta.how_to_play_link,
            )
        )
        section.add_text(TextDisplay(f"### {game_emoji} {title}", TextSize.HEADER))
        container.add_section(section)
    else:
        add_header(container, title, emoji=game_emoji)

    full = lobby.is_full(meta)
    can_ready, _, _ = lobby.can_ready(meta, text)
    count = lobby.total_players
    maximum = meta.player_count.max_players
    if maximum is not None and count > maximum:
        status = text.get("lobby.waiting_to_leave", count=count - maximum)
    elif not can_ready:
        # Some games only support particular table sizes, e.g. 2 or 4.
        target = min(
            (n for n in meta.player_count.allowed or () if n > count),
            default=meta.player_count.min_players,
        )
        status = text.get("lobby.waiting_for_players", count=count, min=target)
    else:
        status = text.get(
            "lobby.waiting_to_ready", ready=len(lobby.ready), total=len(lobby.members)
        )
    if full:
        status = f"{text.get('lobby.lobby_full_join_hint')} · {status}"
    add_subtitle(container, status, emoji=emoji.get("ready" if can_ready else "user"))
    if lobby.private:
        add_subtitle(
            container,
            text.get("lobby.private_indicator", private_emoji=emoji.get("private")),
        )
    if lobby.ready_reset and not lobby.ready:
        add_subtitle(container, text.get("lobby.ready_reset_notice"))
    elif lobby.ready:
        add_subtitle(container, text.get("lobby.ready_toggle"))

    add_divider(container)
    roster = player_lines(lobby, emoji, text, owner_ids)
    roster.extend(
        member_line(
            emoji,
            user_id=None,
            display_name=bot.name,
            is_bot=True,
            bot_difficulty=bot.difficulty,
        )
        for bot in lobby.bots
    )
    details = f"{emoji.get('user')} {meta.player_count.describe()} · {emoji.get('time')} {meta.time_estimate}"
    add_body(
        container,
        f"{text.get('lobby.players_title')} · {details}\n"
        + ("\n".join(roster) or text.get("lobby.empty_roster")),
    )
    if meta.settings:
        add_body(
            container,
            f"{text.get('lobby.rules_title')}\n{lobby_rules(lobby, meta, text)}",
        )

    controls = ActionRow()
    if not full:
        controls.add_button(
            Button(
                source="join",
                label=text.get(
                    "lobby.request_join_button"
                    if lobby.private
                    else "lobby.join_button"
                ),
                style=ButtonStyle.SECONDARY if can_ready else ButtonStyle.PRIMARY,
                emoji="join",
                route_prefix=P.LOBBY_JOIN,
            )
        )
    if can_ready or lobby.ready:
        controls.add_button(
            Button(
                source="ready",
                label=text.get("lobby.ready_button"),
                style=ButtonStyle.PRIMARY if can_ready else ButtonStyle.SECONDARY,
                emoji="ready",
                route_prefix=P.LOBBY_READY,
            )
        )
    controls.add_button(
        Button(
            source="leave",
            label=text.get("lobby.leave_button"),
            emoji="leave",
            route_prefix=P.LOBBY_LEAVE,
        )
    )
    controls.add_button(
        Button(
            source="settings",
            label=text.get("lobby.settings_button"),
            emoji="settings",
            route_prefix=P.LOBBY_SETTINGS,
        )
    )
    container.add_action_row(controls)
    if lobby.private and lobby.pending_requests:
        _add_requests(container, lobby, emoji, text, full)
    view = LayoutView()
    view.add_container(container)
    return view
