from __future__ import annotations

from strife import __platform_version__, __version__
from strife.config.text import TextConfig
from strife.presentation import style
from strife.presentation.components import (
    ActionRow,
    Button,
    ButtonStyle,
    Container,
    LayoutView,
)
from strife.presentation.emoji import EmojiResolver
from strife.routing import prefixes as P


def add_back(
    container: Container,
    text: TextConfig,
    *,
    payload: dict | None = None,
    label_key: str = "about.back_btn",
) -> None:
    container.add_action_row(
        ActionRow().add_button(
            Button(
                source="back",
                label=text.get(label_key),
                emoji="previous",
                route_prefix=P.ABOUT_NAV,
                payload=payload or {"tab": "main"},
            )
        )
    )


def _main(container: Container, text: TextConfig) -> None:
    style.add_body(container, text.get("about.description"))
    versions = text.get(
        "about.version_line", platform=__platform_version__, version=__version__
    )
    style.add_meta(container, f"{text.get('about.developer')} · {versions}")
    style.add_divider(container)

    play = ActionRow()
    play.add_button(
        Button(
            source="catalog",
            label=text.get("about.browse_catalog_btn"),
            style=ButtonStyle.PRIMARY,
            emoji="game",
            route_prefix=P.CAT_NAV,
            payload={"from_about": True, "page": 0},
        )
    )
    play.add_button(
        Button(
            source="changes",
            label=text.get("about.changes_btn"),
            emoji="time",
            route_prefix=P.ABOUT_NAV,
            payload={"tab": "changes", "scope": "hub"},
        )
    )
    container.add_action_row(play)

    project = ActionRow()
    for tab, icon in (("background", "learn"), ("attributions", "creator")):
        project.add_button(
            Button(
                source=tab,
                label=text.get(f"about.{tab}_btn"),
                emoji=icon,
                route_prefix=P.ABOUT_NAV,
                payload={"tab": tab},
            )
        )
    project.add_button(
        Button(
            label=text.get("about.github_btn"),
            style=ButtonStyle.LINK,
            emoji="github",
            url="https://github.com/quantumbagel/Strife",
        )
    )
    container.add_action_row(project)


def build_about_view(
    emoji: EmojiResolver, text: TextConfig, active_tab: str = "main"
) -> LayoutView:
    container = Container()
    title_key = {
        "background": "about.bg_title",
        "attributions": "about.attributions_title",
    }.get(active_tab, "about.title")
    title = text.get(title_key, forward=emoji.get("forward"))
    style.add_header(container, title, emoji=emoji.get("logo"))

    if active_tab == "background":
        style.add_body(container, text.get("about.bg_description"))
        style.add_divider(container)
        style.add_body(container, text.get("about.bg_signoff"))
        style.add_meta(container, text.get("about.bg_oss"))
        add_back(container, text)
    elif active_tab == "attributions":
        style.add_section(
            container,
            text.get("about.other_heading"),
            style.bullet_lines(
                text.get("about.other_attributions").splitlines(), emoji=emoji
            ),
        )
        style.add_divider(container)
        style.add_section(
            container,
            text.get("about.libraries_heading"),
            style.bullet_lines(
                text.get("about.attributions").splitlines(), emoji=emoji
            ),
        )
        add_back(container, text)
    else:
        _main(container, text)
    return LayoutView().add_container(container)
