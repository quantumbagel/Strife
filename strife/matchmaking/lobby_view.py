from __future__ import annotations

from strife.config.text import TextConfig
from strife.engine.metadata import GameMetadata
from strife.matchmaking.lobby import Lobby
from strife.presentation.components import (
    ActionRow,
    Button,
    ButtonStyle,
    Container,
    DescribedSelect,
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
from strife.routing import prefixes as P

# Two pages stay under the 40-component message budget. Further requests
# stay on the approve and deny commands.
_JOIN_REQUEST_MENU_PAGES = 2


def _pending_request_pages(
    pending: dict[int, str],
) -> tuple[list[list[tuple[int, str]]], int]:
    """Newest requests first, at most two menus of 25.

    The leftover count is everyone who did not fit, so the title does not
    count a person the menus cannot select.
    """
    newest_first = list(reversed(pending.items()))
    cap = SELECT_OPTION_LIMIT * _JOIN_REQUEST_MENU_PAGES
    listed = newest_first[:cap]
    pages = [
        listed[start : start + SELECT_OPTION_LIMIT]
        for start in range(0, len(listed), SELECT_OPTION_LIMIT)
    ]
    return pages, len(newest_first) - len(listed)


def build_lobby_view(
    lobby: Lobby,
    meta: GameMetadata,
    emoji: EmojiResolver,
    text: TextConfig,
    *,
    owner_ids: frozenset[int] = frozenset(),
) -> LayoutView:
    game_emoji = emoji.get_game_emoji(meta.key)
    view = LayoutView()
    container = Container()

    # Title moved into the container
    if meta.how_to_play_link:
        title_section = Section(
            accessory=Button(
                label=text.get("lobby.how_to_play"),
                style=ButtonStyle.LINK,
                emoji="learn",
                url=meta.how_to_play_link,
            )
        )
        title_section.add_text(
            TextDisplay(
                markdown_content=f"### {game_emoji} {text.get('lobby.title', game_name=meta.name)}",
                size_style=TextSize.HEADER,
            )
        )
        container.add_section(title_section)
    else:
        container.add_text(
            TextDisplay(
                markdown_content=f"### {game_emoji} {text.get('lobby.title', game_name=meta.name)}",
                size_style=TextSize.HEADER,
            )
        )

    max_players = meta.player_count.max_players
    lobby_full = lobby.is_full(meta)
    if max_players is not None and lobby.total_players > max_players:
        required_to_leave = lobby.total_players - max_players
        waiting_content = text.get("lobby.waiting_to_leave", count=required_to_leave)
    elif lobby.total_players < meta.player_count.min_players:
        waiting_content = text.get(
            "lobby.waiting_for_players",
            count=lobby.total_players,
            min=meta.player_count.min_players,
        )
    else:
        waiting_content = text.get(
            "lobby.waiting_to_ready",
            ready=len(lobby.ready),
            total=len(lobby.members),
        )

    container.add_text(
        TextDisplay(
            markdown_content=f"-# {emoji.get('loading')} {waiting_content}",
            size_style=TextSize.BODY,
        )
    )
    if lobby.ready_reset and not lobby.ready:
        container.add_text(
            TextDisplay(
                markdown_content=text.get("lobby.ready_reset_notice"),
                size_style=TextSize.BODY,
            )
        )

    diff_rating = min(max(0, meta.difficulty), 5)
    diff_display = "★" * diff_rating + "☆" * (5 - diff_rating)
    container.add_text(
        TextDisplay(
            markdown_content=(
                f"{meta.description}\n\n"
                f"-# {emoji.get('user')} {meta.player_count.describe()} • {emoji.get('time')} {meta.time_estimate} • {emoji.get('difficulty')} {diff_display}"
            ),
            size_style=TextSize.BODY,
        )
    )
    container.add_separator()

    if lobby.private:
        container.add_text(
            TextDisplay(
                markdown_content=text.get(
                    "lobby.private_indicator",
                    private_emoji=emoji.get("private"),
                ),
                size_style=TextSize.BODY,
            )
        )

    roster_lines = []
    for member in lobby.members:
        status = (
            text.get("lobby.ready")
            if member.user_id in lobby.ready
            else text.get("lobby.not_ready")
        )
        roster_lines.append(
            member_line(
                emoji,
                user_id=member.user_id,
                display_name=member.display_name,
                owner_ids=owner_ids,
                creator_id=lobby.creator_id,
                suffix=f"({status})",
            )
        )
    for bot in lobby.bots:
        roster_lines.append(
            member_line(
                emoji,
                user_id=None,
                display_name=bot.name,
                is_bot=True,
                bot_difficulty=bot.difficulty,
            )
        )

    container.add_text(
        TextDisplay(
            markdown_content=f"{text.get('lobby.players_title')}\n"
            + ("\n".join(roster_lines) or text.get("lobby.empty_roster")),
            size_style=TextSize.BODY,
        )
    )

    container.add_separator()

    if meta.settings:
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
        rule_lines = format_settings_rules(
            meta.settings,
            requested,
            on_label=text.get("lobby.on_label"),
            off_label=text.get("lobby.off_label"),
            effective=effective,
            adjusted=lambda line, value: text.get(
                "lobby.rule_adjusted", rule=line, requested=value, players=players
            ),
        )
        container.add_text(
            TextDisplay(
                markdown_content=f"{text.get('lobby.rules_title')}\n"
                + "\n".join(rule_lines),
                size_style=TextSize.BODY,
            )
        )

    container.add_separator()

    can_r, _, _ = lobby.can_ready(meta, text)
    join_style = ButtonStyle.SECONDARY if can_r else ButtonStyle.SUCCESS
    ready_style = ButtonStyle.SUCCESS if can_r else ButtonStyle.PRIMARY

    if lobby_full:
        container.add_text(
            TextDisplay(
                markdown_content=text.get("lobby.lobby_full_join_hint"),
                size_style=TextSize.BODY,
            )
        )

    controls = ActionRow()
    if not lobby_full:
        join_label = (
            text.get("lobby.request_join_button")
            if lobby.private
            else text.get("lobby.join_button")
        )
        controls.add_button(
            Button(
                source="join",
                label=join_label,
                style=join_style,
                emoji="join",
                route_prefix=P.LOBBY_JOIN,
            )
        )
    controls.add_button(
        Button(
            source="leave",
            label=text.get("lobby.leave_button"),
            style=ButtonStyle.SECONDARY,
            emoji="leave",
            route_prefix=P.LOBBY_LEAVE,
        )
    )
    if can_r or lobby.ready:
        controls.add_button(
            Button(
                source="ready",
                label=text.get("lobby.ready_button"),
                style=ready_style,
                emoji="ready",
                route_prefix=P.LOBBY_READY,
            )
        )

    controls.add_button(
        Button(
            source="settings",
            label=text.get("lobby.settings_button"),
            style=ButtonStyle.SECONDARY,
            emoji="settings",
            route_prefix=P.LOBBY_SETTINGS,
        )
    )

    # Controls added to the container instead of the view
    container.add_action_row(controls)

    # Public lobbies have no approval step; requesters can just press Join.
    if lobby.private and lobby.pending_requests:
        pages, hidden = _pending_request_pages(lobby.pending_requests)
        page_count = len(pages)
        container.add_separator()
        container.add_text(
            TextDisplay(
                markdown_content=text.get(
                    "lobby.join_requests_title",
                    count=sum(len(page) for page in pages),
                    user_emoji=emoji.get("user"),
                ),
                size_style=TextSize.SUBHEADER,
            )
        )
        container.add_text(
            TextDisplay(
                markdown_content=text.get("lobby.join_requests_creator_hint"),
                size_style=TextSize.BODY,
            )
        )
        if lobby_full:
            container.add_text(
                TextDisplay(
                    markdown_content=text.get("lobby.approve_full_hint"),
                    size_style=TextSize.BODY,
                )
            )
        if hidden:
            container.add_text(
                TextDisplay(
                    markdown_content=text.get("lobby.join_requests_more", count=hidden),
                    size_style=TextSize.BODY,
                )
            )
        for index, page in enumerate(pages):
            page_kwargs = {"page": index + 1, "pages": page_count}
            payload = {"page": index} if index else None
            if not lobby_full:
                approve_placeholder = (
                    text.get("lobby.approve_request_placeholder")
                    if page_count == 1
                    else text.get(
                        "lobby.approve_request_page_placeholder", **page_kwargs
                    )
                )
                container.add_described_select(
                    DescribedSelect(
                        description=text.get("lobby.approve_request_select_desc"),
                        select=Select(
                            source="approve",
                            placeholder=approve_placeholder,
                            choices=[
                                SelectChoice(
                                    label=name,
                                    value=str(uid),
                                    description=text.get("lobby.approve_request_desc"),
                                    emoji="success",
                                )
                                for uid, name in page
                            ],
                            route_prefix=P.LOBBY_APPROVE,
                            resource_id=lobby.thread_id,
                            payload=payload,
                        ),
                    )
                )
            deny_placeholder = (
                text.get("lobby.deny_request_placeholder")
                if page_count == 1
                else text.get("lobby.deny_request_page_placeholder", **page_kwargs)
            )
            container.add_described_select(
                DescribedSelect(
                    description=text.get("lobby.deny_request_select_desc"),
                    select=Select(
                        source="deny",
                        placeholder=deny_placeholder,
                        choices=[
                            SelectChoice(
                                label=name,
                                value=str(uid),
                                description=text.get("lobby.deny_request_desc"),
                                emoji="error",
                            )
                            for uid, name in page
                        ],
                        route_prefix=P.LOBBY_DENY,
                        resource_id=lobby.thread_id,
                        payload=payload,
                    ),
                )
            )

    # Finally, add the fully populated container to the view
    view.add_container(container)

    return view
