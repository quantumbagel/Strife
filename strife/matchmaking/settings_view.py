from __future__ import annotations

from dataclasses import dataclass

import discord

from strife.config.text import TextConfig
from strife.engine.metadata import (
    GameMetadata,
    OptionType,
    SettingOption,
)
from strife.matchmaking.lobby import Lobby
from strife.matchmaking.lobby_view import lobby_rules, player_lines, rule_label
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
    UserSelect,
    small_text,
)
from strife.presentation.emoji import EmojiResolver
from strife.presentation.roster import member_line
from strife.presentation.settings import (
    SELECT_OPTION_LIMIT,
    choice_emoji_for,
    int_setting_bounds,
    int_setting_fits_select,
)
from strife.presentation.style import (
    add_body,
    add_divider,
    add_header,
    add_section,
    add_subtitle,
)
from strife.routing import prefixes as P

SETTINGS_TABS = ("general", "access", "rules")


def normalize_settings_tab(tab: str | None) -> str:
    if tab in SETTINGS_TABS:
        return tab
    return "general"


def get_option_emoji(
    resolver: EmojiResolver, option: SettingOption, *, game_key: str | None = None
) -> str:
    bound = resolver.bind_game(game_key) if game_key else resolver
    if option.emoji:
        return bound.get(option.emoji)
    if option.key in bound.config.entries:
        return bound.get(option.key)
    return bound.get("settings", base=True)


def build_lobby_confirmation(
    lobby: Lobby,
    meta: GameMetadata,
    emoji: EmojiResolver,
    text: TextConfig,
    *,
    end: bool,
    message_id: int,
) -> LayoutView:
    action = "end" if end else "reset"
    container = Container()
    add_header(
        container,
        text.get(f"lobby.confirm_{action}_title", game_name=meta.name),
        emoji=emoji.get_game_emoji(meta.key),
    )
    add_body(container, text.get(f"lobby.confirm_{action}_body"))
    row = ActionRow()
    row.add_button(
        Button(
            source="tab",
            label=text.get("lobby.cancel_label"),
            route_prefix=P.LOBBY_SETTINGS,
            resource_id=lobby.thread_id,
            payload={"tab": "general"},
        )
    )
    row.add_button(
        Button(
            source="confirm_end" if end else "confirm_reset_priv",
            label=text.get(
                "lobby.end_lobby_label" if end else "lobby.reset_privacy_label"
            ),
            style=ButtonStyle.DANGER,
            route_prefix=P.LOBBY_END if end else P.LOBBY_RESET_PRIV,
            resource_id=lobby.thread_id,
            payload={"actor": lobby.creator_id, "message": message_id},
        )
    )
    container.add_action_row(row)
    view = LayoutView()
    view.add_container(container)
    return view


def _add_general_tab(
    container: Container,
    *,
    lobby: Lobby,
    meta: GameMetadata,
    emoji: EmojiResolver,
    text: TextConfig,
) -> None:
    container.add_described_select(
        DescribedSelect(
            label=f"**{text.get('lobby.privacy_title')}**",
            description=text.get("lobby.privacy_select_desc"),
            select=Select(
                source="priv",
                placeholder=text.get("lobby.privacy_placeholder"),
                choices=[
                    SelectChoice(
                        label=text.get("lobby.public_label"),
                        value="public",
                        default=not lobby.private,
                        description=text.get("lobby.public_desc"),
                        emoji="public",
                    ),
                    SelectChoice(
                        label=text.get("lobby.private_label"),
                        value="private",
                        default=lobby.private,
                        description=text.get("lobby.private_desc"),
                        emoji="private",
                    ),
                ],
                route_prefix=P.LOBBY_PRIV,
                resource_id=lobby.thread_id,
            ),
        )
    )

    if meta.supports_bots:
        add_divider(container)
        bot_lines = [
            member_line(
                emoji,
                user_id=None,
                display_name=bot.name,
                is_bot=True,
                bot_difficulty=bot.difficulty,
            )
            for bot in lobby.bots
        ]
        add_section(
            container,
            text.get("lobby.bots_title", bot_emoji=emoji.get("bot")),
            "\n".join(bot_lines),
        )

        can_add_bot = not lobby.is_full(meta)
        if can_add_bot:
            container.add_described_select(
                DescribedSelect(
                    description=text.get("lobby.add_bot_select_desc"),
                    select=Select(
                        source="bot_add",
                        placeholder=text.get("lobby.add_bot_placeholder"),
                        choices=[
                            SelectChoice(
                                label=spec.display_label(),
                                value=spec.difficulty,
                                emoji="bot",
                            )
                            for spec in meta.bots
                        ],
                        route_prefix=P.LOBBY_BOT_ADD,
                        resource_id=lobby.thread_id,
                    ),
                )
            )
        else:
            add_subtitle(container, text.get("lobby.bots_full_hint"))

        if lobby.bots:
            container.add_action_row(
                ActionRow().add_select(
                    Select(
                        source="bot_remove",
                        placeholder=text.get("lobby.remove_bot_placeholder"),
                        choices=[
                            SelectChoice(
                                label=bot.name,
                                value=bot.name,
                                description=text.get(
                                    "lobby.remove_bot_desc",
                                    name=bot.name,
                                ),
                                emoji="leave",
                            )
                            for bot in lobby.bots
                        ],
                        route_prefix=P.LOBBY_BOT_REMOVE,
                        resource_id=lobby.thread_id,
                    )
                )
            )

    add_divider(container)
    admin = ActionRow()
    if lobby.ready:
        admin.add_button(
            Button(
                source="clear_ready",
                label=text.get("lobby.clear_ready_label"),
                style=ButtonStyle.SECONDARY,
                emoji="restart",
                route_prefix=P.LOBBY_CLEAR_READY,
                resource_id=lobby.thread_id,
            )
        )
    admin.add_button(
        Button(
            source="reset_priv",
            label=text.get("lobby.reset_privacy_label"),
            style=ButtonStyle.SECONDARY,
            emoji="previous",
            route_prefix=P.LOBBY_RESET_PRIV,
            resource_id=lobby.thread_id,
        )
    )
    admin.add_button(
        Button(
            source="end",
            label=text.get("lobby.end_lobby_label"),
            style=ButtonStyle.SECONDARY,
            emoji="leave",
            route_prefix=P.LOBBY_END,
            resource_id=lobby.thread_id,
        )
    )
    container.add_action_row(admin)


# Bound both the visible text and the number of member lookups per interaction.
_ACCESS_PAGE_SIZE = 10


@dataclass(frozen=True)
class AccessPage:
    ids: tuple[int, ...]
    index: int
    count: int
    total: int


def _access_page(ids: set[int], page: object) -> AccessPage:
    # Names may be uncached or change between clicks. Slice by stable ID first.
    count = max(1, (len(ids) + _ACCESS_PAGE_SIZE - 1) // _ACCESS_PAGE_SIZE)
    index = max(0, min(page, count - 1)) if type(page) is int else 0
    start = index * _ACCESS_PAGE_SIZE
    visible = sorted(ids)[start : start + _ACCESS_PAGE_SIZE]
    return AccessPage(tuple(visible), index, count, len(ids))


def access_pages(lobby: Lobby, payload: dict) -> tuple[AccessPage, AccessPage]:
    seated = {member.user_id for member in lobby.members}
    return (
        _access_page(
            lobby.approved - seated if lobby.private else set(),
            payload.get("approved_page"),
        ),
        _access_page(lobby.blacklist, payload.get("blocked_page")),
    )


def _add_access_list(
    container: Container,
    *,
    lobby: Lobby,
    emoji: EmojiResolver,
    text: TextConfig,
    page: AccessPage,
    blocked: bool,
    names: dict[int, str],
    payload: dict,
) -> None:
    add_divider(container)
    title = (
        text.get("lobby.access_control_title", ban_emoji=emoji.get("ban"))
        if blocked
        else text.get("lobby.preapprove_title", success_emoji=emoji.get("success"))
    )
    rendered = ", ".join(
        discord.utils.escape_mentions(discord.utils.escape_markdown(names[uid]))
        for uid in page.ids
    ) or text.get("lobby.access_none")
    summary = (
        text.get("lobby.blacklisted_label", blacklist=rendered)
        if blocked
        else text.get("lobby.preapprove_summary", names=rendered)
    )
    add_section(container, title, summary)
    if page.count > 1:
        add_subtitle(
            container,
            text.get(
                "lobby.access_page",
                page=page.index + 1,
                pages=page.count,
                total=page.total,
            ),
        )
        nav = ActionRow()
        key = "blocked_page" if blocked else "approved_page"
        for direction, target in (
            ("previous", page.index - 1),
            ("next", page.index + 1),
        ):
            if 0 <= target < page.count:
                nav.add_button(
                    Button(
                        source="tab",
                        label=text.get(f"lobby.{direction}_page"),
                        emoji=direction,
                        route_prefix=P.LOBBY_SETTINGS,
                        resource_id=lobby.thread_id,
                        payload={**payload, "tab": "access", key: target},
                    )
                )
        container.add_action_row(nav)

    source = "add_blacklist" if blocked else "preapprove"
    container.add_described_select(
        DescribedSelect(
            description=text.get(f"lobby.{source}_select_desc"),
            select=UserSelect(
                source=source,
                placeholder=text.get(f"lobby.{source}_placeholder"),
                route_prefix=P.LOBBY_ADD_BLACKLIST if blocked else P.LOBBY_PRE_APPROVE,
                resource_id=lobby.thread_id,
                payload=payload,
            ),
        )
    )
    if page.ids:
        source = "remove_blacklist" if blocked else "revoke_approval"
        menu = Select(
            source=source,
            placeholder=text.get(f"lobby.{source}_placeholder"),
            choices=[
                SelectChoice(
                    label=names[uid],
                    value=str(uid),
                    description=text.get("lobby.allow_join_again_desc")
                    if blocked
                    else text.get("lobby.revoke_approval_desc", name=names[uid]),
                    emoji="join" if blocked else "error",
                )
                for uid in page.ids
            ],
            route_prefix=P.LOBBY_REMOVE_BLACKLIST
            if blocked
            else P.LOBBY_REVOKE_APPROVAL,
            resource_id=lobby.thread_id,
            payload=payload,
        )
        container.add_action_row(ActionRow().add_select(menu))


def _add_access_tab(
    container: Container,
    *,
    lobby: Lobby,
    emoji: EmojiResolver,
    text: TextConfig,
    interaction: discord.Interaction | None,
    owner_ids: frozenset[int],
    access_names: dict[int, str] | None,
    pages: tuple[AccessPage, AccessPage],
) -> None:
    approved, blocked = pages
    payload = {"approved_page": approved.index, "blocked_page": blocked.index}
    add_section(
        container,
        text.get("lobby.seated_players_title", user_emoji=emoji.get("user")),
        "\n".join(player_lines(lobby, emoji, text, owner_ids))
        or text.get("lobby.empty_roster"),
    )
    kickable = [m for m in lobby.members if m.user_id != lobby.creator_id]
    if kickable:
        menu = Select(
            source="kick",
            placeholder=text.get("lobby.kick_player_placeholder"),
            choices=[
                SelectChoice(
                    label=member.display_name,
                    value=str(member.user_id),
                    description=text.get(
                        "lobby.kick_player_desc", name=member.display_name
                    ),
                    emoji="leave",
                )
                for member in kickable[:SELECT_OPTION_LIMIT]
            ],
            route_prefix=P.LOBBY_KICK,
            resource_id=lobby.thread_id,
            payload=payload,
        )
        container.add_action_row(ActionRow().add_select(menu))
    else:
        add_subtitle(container, text.get("lobby.kick_empty_hint"))

    names = {}
    for uid in (*approved.ids, *blocked.ids):
        name = (access_names or {}).get(uid)
        if not name and interaction and interaction.guild:
            member = interaction.guild.get_member(uid) or interaction.client.get_user(
                uid
            )
            if member:
                name = member.display_name
        # Keep names on one line, even in synthetic data or with Markdown syntax.
        clean = " ".join(name.split()) if name else ""
        names[uid] = clean[:32] or text.get(
            "autocomplete.unknown_user_label", user_id=uid
        )

    if lobby.private:
        if lobby.pending_requests:
            add_subtitle(
                container,
                text.get(
                    "lobby.pending_requests_hint", count=len(lobby.pending_requests)
                ),
            )
        _add_access_list(
            container,
            lobby=lobby,
            emoji=emoji,
            text=text,
            page=approved,
            blocked=False,
            names=names,
            payload=payload,
        )
    _add_access_list(
        container,
        lobby=lobby,
        emoji=emoji,
        text=text,
        page=blocked,
        blocked=True,
        names=names,
        payload=payload,
    )


def _add_rules_tab(
    container: Container,
    *,
    lobby: Lobby,
    meta: GameMetadata,
    emoji: EmojiResolver,
    text: TextConfig,
) -> None:
    for option in meta.settings:
        title = rule_label(option.title)
        opt_emoji = get_option_emoji(emoji, option, game_key=lobby.game_key)
        if option.type == OptionType.BOOL:
            current = bool(lobby.settings.get(option.key, option.default))
            choices = [
                SelectChoice(
                    label=text.get("lobby.on_label"),
                    value="true",
                    default=current,
                    description=text.get(
                        "lobby.enable_option_desc", title=title.lower()
                    ),
                    emoji="success",
                ),
                SelectChoice(
                    label=text.get("lobby.off_label"),
                    value="false",
                    default=not current,
                    description=text.get(
                        "lobby.disable_option_desc", title=title.lower()
                    ),
                    emoji="error",
                ),
            ]
        elif option.type == OptionType.CHOICE:
            current = str(lobby.settings.get(option.key, option.default))
            choices = [
                SelectChoice(
                    label=rule_label(value.capitalize()),
                    value=value,
                    default=value == current,
                    description=text.get(
                        "lobby.set_choice_option_desc",
                        title=title.lower(),
                        value=rule_label(value.capitalize()).lower(),
                    ),
                    emoji=choice_emoji_for(option, value),
                )
                for value in (option.choices or ())
            ]
        elif option.type == OptionType.INT:
            _add_int_setting(
                container,
                lobby=lobby,
                option=option,
                text=text,
                opt_emoji=opt_emoji,
            )
            continue

        container.add_described_select(
            DescribedSelect(
                label=f"**{opt_emoji} {title}**",
                description=option.description,
                select=Select(
                    source="opt",
                    placeholder=text.get(
                        "lobby.configure_option_placeholder", title=title
                    ),
                    choices=choices,
                    payload={
                        "option_key": option.key,
                        "option_type": option.type.value,
                    },
                    route_prefix=P.LOBBY_OPT,
                    resource_id=lobby.thread_id,
                ),
            )
        )

    add_divider(container)
    reset = ActionRow()
    reset.add_button(
        Button(
            source="reset_rules",
            label=text.get("lobby.reset_rules_label"),
            style=ButtonStyle.SECONDARY,
            emoji="restart",
            route_prefix=P.LOBBY_RESET_RULES,
            resource_id=lobby.thread_id,
        )
    )
    container.add_action_row(reset)


def _add_int_setting(
    container: Container,
    *,
    lobby: Lobby,
    option: SettingOption,
    text: TextConfig,
    opt_emoji: str,
) -> None:
    minimum, maximum = int_setting_bounds(option)
    current = int(lobby.settings.get(option.key, option.default))

    if int_setting_fits_select(option):
        choices = [
            SelectChoice(
                label=str(value),
                value=str(value),
                default=value == current,
                description=text.get(
                    "lobby.set_int_option_desc", title=option.title.lower(), value=value
                ),
                emoji="user",
            )
            for value in range(minimum, maximum + 1)
        ]
        container.add_described_select(
            DescribedSelect(
                label=f"**{opt_emoji} {option.title}**",
                description=option.description,
                select=Select(
                    source="opt",
                    placeholder=text.get(
                        "lobby.configure_option_placeholder", title=option.title
                    ),
                    choices=choices,
                    payload={
                        "option_key": option.key,
                        "option_type": option.type.value,
                    },
                    route_prefix=P.LOBBY_OPT,
                    resource_id=lobby.thread_id,
                ),
            )
        )
        return

    # Keep units with the current value; the modal already shows the allowed range.
    title = rule_label(option.title)
    action_title = title.partition(" (")[0] or title
    section = Section(
        accessory=Button(
            source="opt_modal",
            label=text.get("lobby.set_int_option_button", title=action_title),
            route_prefix=P.LOBBY_OPT_MODAL,
            resource_id=lobby.thread_id,
            payload={"option_key": option.key},
        )
    )
    setting = text.get("lobby.int_option_current", title=title, value=current)
    section.add_text(
        TextDisplay(f"**{opt_emoji} {setting}**\n{small_text(option.description)}")
    )
    container.add_section(section)


def _add_tab_nav(
    container: Container,
    *,
    lobby: Lobby,
    meta: GameMetadata,
    text: TextConfig,
    active_tab: str,
) -> None:
    nav = ActionRow()
    tabs: list[tuple[str, str, str]] = [
        ("general", "lobby.settings_tab_general", "settings"),
        ("access", "lobby.settings_tab_access", "user"),
    ]
    if meta.settings:
        tabs.append(("rules", "lobby.settings_tab_rules", "restart"))

    for tab_key, label_key, tab_emoji in tabs:
        nav.add_button(
            Button(
                source="tab",
                label=text.get(label_key),
                style=ButtonStyle.PRIMARY
                if tab_key == active_tab
                else ButtonStyle.SECONDARY,
                emoji=tab_emoji,
                route_prefix=P.LOBBY_SETTINGS,
                resource_id=lobby.thread_id,
                payload={"tab": tab_key},
                disabled=tab_key == active_tab,
            )
        )
    container.add_action_row(nav)


def build_settings_view(
    lobby: Lobby,
    meta: GameMetadata,
    emoji: EmojiResolver,
    text: TextConfig,
    interaction: discord.Interaction | None = None,
    *,
    tab: str = "general",
    readonly: bool = False,
    owner_ids: frozenset[int] = frozenset(),
    access_names: dict[int, str] | None = None,
    pages: tuple[AccessPage, AccessPage] | None = None,
) -> LayoutView:
    active_tab = normalize_settings_tab(tab)
    if active_tab == "rules" and not meta.settings:
        active_tab = "general"

    view = LayoutView()
    container = Container()
    add_header(
        container,
        text.get(
            "lobby.settings_title",
            game_name=meta.name,
            forward_emoji=emoji.get("forward"),
        ),
        emoji=emoji.get_game_emoji(meta.key),
    )
    view.add_container(container)
    if readonly:
        add_subtitle(
            container,
            text.get("lobby.settings_readonly_hint", creator=f"<@{lobby.creator_id}>"),
        )
        add_divider(container)
        add_body(
            container,
            text.get(
                "lobby.settings_summary",
                joining=text.get(
                    "lobby.private_label" if lobby.private else "lobby.public_label"
                ),
                players=lobby.total_players,
                bots=len(lobby.bots),
                ready=len(lobby.ready),
                members=len(lobby.members),
            ),
        )
        rules = (
            lobby_rules(lobby, meta, text)
            if meta.settings
            else text.get("lobby.no_game_options")
        )
        add_body(container, f"{text.get('lobby.rules_title')}\n{rules}")
        return view

    _add_tab_nav(container, lobby=lobby, meta=meta, text=text, active_tab=active_tab)
    add_divider(container)
    if active_tab == "general":
        _add_general_tab(container, lobby=lobby, meta=meta, emoji=emoji, text=text)
    elif active_tab == "access":
        _add_access_tab(
            container,
            lobby=lobby,
            emoji=emoji,
            text=text,
            interaction=interaction,
            owner_ids=owner_ids,
            access_names=access_names,
            pages=pages or access_pages(lobby, {}),
        )
    else:
        _add_rules_tab(container, lobby=lobby, meta=meta, emoji=emoji, text=text)
    return view
