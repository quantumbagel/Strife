"""Shared layout helpers. Games should look like catalog / about / settings.

One ``Container`` per message.

1. Header — ``### {emoji} Title``. Breadcrumbs use ``forward``.
2. Subtitle — one ``-#`` line.
3. Divider — visible between sections; invisible spacer for air.
4. Body — sentence case, ``**Section Title**``, custom-emoji bullets.
   Hints stay on ``-#`` lines.
5. Buttons — ``SECONDARY`` default, ``PRIMARY`` for the main action,
   ``SUCCESS`` / ``DANGER`` only when the click itself confirms or destroys.

Custom application emoji only — no ⚠️ 🕵️ 📍 ⏱️ in chrome. Piece glyphs
(dice, X/O) are fine from the emoji catalog. Title Case labels. Feedback
is header + optional body, never a bare ``send_message``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from strife.presentation.components import (
    ActionRow,
    Button,
    Container,
    LayoutView,
    Separator,
    TextDisplay,
    TextSize,
    small_text,
)

if TYPE_CHECKING:
    from strife.config.text import TextConfig
    from strife.presentation.emoji import EmojiResolver


def add_header(
    container: Container, title: str, *, emoji: str | None = None
) -> Container:
    prefix = f"{emoji} " if emoji else ""
    container.add_text(
        TextDisplay(
            markdown_content=f"### {prefix}{title}",
            size_style=TextSize.HEADER,
        )
    )
    return container


def add_subtitle(
    container: Container, text: str, *, emoji: str | None = None
) -> Container:
    prefix = f"{emoji} " if emoji else ""
    container.add_text(
        TextDisplay(
            markdown_content=small_text(f"{prefix}{text}"),
            size_style=TextSize.BODY,
        )
    )
    return container


def add_body(container: Container, text: str) -> Container:
    container.add_text(
        TextDisplay(
            markdown_content=text,
            size_style=TextSize.BODY,
        )
    )
    return container


def add_section(container: Container, title: str, body: str | None = None) -> Container:
    content = f"**{title}**"
    if body:
        content = f"{content}\n{body}"
    return add_body(container, content)


def add_meta(container: Container, text: str) -> Container:
    return add_subtitle(container, text)


def add_divider(container: Container) -> Container:
    container.add_separator(Separator(visible=True))
    return container


def add_spacer(container: Container) -> Container:
    container.add_separator(Separator(visible=False))
    return container


def add_pager(
    container: Container,
    text: TextConfig,
    *,
    page: int,
    pages: int,
    prefix: str,
    payload: dict | None = None,
) -> Container:
    """Keep the caller's navigation context; routes use zero-based pages."""
    if pages <= 1:
        return container
    row = ActionRow()
    for source, label, icon, delta in (
        ("prev", text.get("common.prev"), "previous", -1),
        (
            "jump",
            text.get("common.page", page=page + 1, pages=pages),
            None,
            0,
        ),
        ("next", text.get("common.next"), "next", 1),
    ):
        target = min(max(0, page + delta), pages - 1)
        data = {**(payload or {}), "page": target}
        if source == "jump":
            data.update(jump=True, pages=pages)
        row.add_button(
            Button(
                source=source,
                label=label,
                emoji=icon,
                disabled=source != "jump" and target == page,
                route_prefix=prefix,
                payload=data,
            )
        )
    container.add_action_row(row)
    return container


def bullet_lines(
    items: list[str],
    *,
    emoji: EmojiResolver | None = None,
    bullet: str | None = None,
) -> str:
    mark = bullet
    if mark is None and emoji is not None:
        mark = emoji.get("bullet", base=True)
    if mark is None:
        mark = "•"
    return "\n".join(f"{mark} {item}" for item in items)


def history_block(
    entries: list[str],
    emoji: EmojiResolver,
    *,
    title: str = "Recent Events",
    limit: int = 5,
) -> str | None:
    if not entries:
        return None
    shown = entries[-limit:]
    return f"**{title}**\n{bullet_lines(shown, emoji=emoji)}"


def notice_view(
    *,
    title: str,
    emoji: str | None = None,
    body: str | None = None,
    sections: list[tuple[str, str]] | None = None,
) -> LayoutView:
    """Compact ephemeral panel used for peeks, notices, and query errors."""
    container = Container()
    add_header(container, title, emoji=emoji)
    if body:
        add_spacer(container)
        add_body(container, body)
    if sections:
        for section_title, section_body in sections:
            add_divider(container)
            add_section(container, section_title, section_body)
    view = LayoutView()
    view.add_container(container)
    return view
