"""About → What's New: player updates and Game API release notes."""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from textwrap import shorten

from strife.changelog import Changelog, ChangelogCatalog, Release
from strife.config.text import TextConfig
from strife.engine.metadata import GameMetadata
from strife.presentation import style
from strife.presentation.about_view import add_back
from strife.presentation.components import (
    ActionRow,
    Button,
    ButtonStyle,
    Container,
    LayoutView,
    Section,
    TextDisplay,
)
from strife.presentation.emoji import EmojiResolver
from strife.routing import prefixes as P

GAMES_PER_PAGE = 3
HUB_GAME_PREVIEWS = 3
# Leave room for the breadcrumb and controls. Bound height as well as text:
# a dozen short bullets can take up more screen than a paragraph.
PAGE_CHARS = 950
PAGE_LINES = 11

# Highlight API calls, settings and identifiers, leaving authored code and links alone.
_CODE = re.compile(
    r"`[^`]*`|\[[^\]]*\]\([^)]+\)|https?://\S+|"
    r"(?P<code>/strife \w+|\b(?:"
    r"(?:[A-Za-z_]\w*\.)*[A-Za-z_]\w*(?:\([^()\n]*\))+"  # calls
    r"|(?:ctx|[A-Z]\w*)\.\w+(?:\.\w+)*"  # API attributes
    r"|[A-Za-z]\w*_\w+(?:=\w+)?\b|[A-Z][a-z]+[A-Z]\w*\b))"
)


def _inline_code(note: str) -> str:
    return _CODE.sub(lambda m: f"`{m['code']}`" if m["code"] else m[0], note)


def _note_parts(note: str) -> Iterator[str]:
    """Split an exceptional single note, preferring whitespace to a hard cut."""
    start = 0
    while start < len(note):
        end = min(len(note), start + 700)
        lines = note[start:end].splitlines(keepends=True)
        if len(lines) > 7:
            end = start + sum(map(len, lines[:7]))
        elif end < len(note):
            space = note.rfind(" ", start + 350, end)
            if space != -1:
                end = space + 1
        if part := note[start:end].strip():
            yield _inline_code(part)
        start = end


def _release_blocks(
    release: Release, emoji: EmojiResolver, text: TextConfig, *, bot: bool
) -> Iterator[str]:
    """Keep a group heading with its notes, repeating context on continuation pages."""
    heading = f"**v{release.version}**"
    if release.date:
        heading += f" · {release.date}"
    bullet = emoji.get("bullet", base=True)
    block = heading
    # Show changes to matches before new server configuration on the bot page.
    kinds = (
        ("changed", "fixed", "added", "removed")
        if bot
        else ("added", "changed", "fixed", "removed")
    )
    for kind in ("summary", *kinds):
        summary = kind == "summary"
        notes = (release.summary,) if summary else getattr(release, kind)
        group = "" if summary else f"\n\n**{text.get(f'changes.{kind}')}**"
        prefix = group
        for note in notes:
            for part in _note_parts(note):
                line = f"\n{part}" if summary else f"\n{bullet} {part}"
                candidate = block + prefix + line
                if block != heading and (
                    len(candidate) > PAGE_CHARS or candidate.count("\n") >= PAGE_LINES
                ):
                    yield block
                    block = f"{heading} · {text.get('changes.continued')}{group}{line}"
                else:
                    block = candidate
                prefix = ""
    yield block


def _release_pages(
    log: Changelog, emoji: EmojiResolver, text: TextConfig
) -> list[list[str]]:
    pages: list[list[str]] = []
    for release in log.releases:
        blocks = list(_release_blocks(release, emoji, text, bot=log.kind == "bot"))
        # An entire short release can share the preceding page, but never split
        # one just to fill the remaining space.
        if len(blocks) == 1 and pages and len(pages[-1]) == 1:
            pair = pages[-1][0] + "\n\n" + blocks[0]
            if len(pair) <= PAGE_CHARS and pair.count("\n") < PAGE_LINES:
                pages[-1].append(blocks[0])
                continue
        pages.extend([block] for block in blocks)
    return pages


def _preview(name: str, icon: str, release: Release | None, text: TextConfig) -> str:
    heading = f"{icon} **{name}**"
    if not release:
        return f"{heading}\n{text.get('changes.empty')}"
    date = f" · {release.date}" if release.date else ""
    notes = release.added or release.changed or release.fixed or release.removed
    summary = release.summary or (notes[0] if notes else text.get("changes.empty"))
    # Only previews are abbreviated. Every note is available in the detail view.
    snippet = shorten(summary, width=145, placeholder="…")
    if snippet == "…" and len(summary) > 145:
        snippet = summary[:144] + "…"
    return f"{heading} · v{release.version}{date}\n{_inline_code(snippet)}"


def _hub(
    container: Container,
    emoji: EmojiResolver,
    text: TextConfig,
    changelogs: ChangelogCatalog,
    games: Sequence[GameMetadata],
) -> None:
    latest = [
        (meta, release)
        for meta in games
        if (release := changelogs.latest_for_game(meta.key)) is not None
    ]
    # Dates are ISO strings; undated releases sort last, ties keep catalog order.
    latest.sort(key=lambda item: item[1].date, reverse=True)
    if latest:
        previews = [
            _preview(meta.name, emoji.get_game_emoji(meta.key), release, text)
            for meta, release in latest[:HUB_GAME_PREVIEWS]
        ]
        style.add_section(
            container, text.get("changes.games_heading"), "\n\n".join(previews)
        )
        style.add_divider(container)
    for scope, icon, log in (
        ("bot", "logo", changelogs.bot),
        ("platform", "configure", changelogs.platform),
    ):
        heading = text.get(f"changes.{scope}_heading")
        style.add_body(container, _preview(heading, emoji.get(icon), log.latest, text))


def _add_pager(
    container: Container, text: TextConfig, page: int, pages: int, payload: dict
) -> None:
    style.add_pager(
        container,
        text,
        page=page,
        pages=pages,
        prefix=P.ABOUT_NAV,
        payload=payload,
    )


def _games_list(
    container: Container,
    emoji: EmojiResolver,
    text: TextConfig,
    changelogs: ChangelogCatalog,
    games: Sequence[GameMetadata],
    page: int,
) -> None:
    if not games:
        style.add_body(container, text.get("changes.no_games"))
        return
    pages = (len(games) + GAMES_PER_PAGE - 1) // GAMES_PER_PAGE
    page = max(0, min(page, pages - 1))
    start = page * GAMES_PER_PAGE
    for index, meta in enumerate(games[start : start + GAMES_PER_PAGE]):
        if index:
            style.add_divider(container)
        release = changelogs.latest_for_game(meta.key)
        section = Section(
            accessory=Button(
                source="game",
                label=text.get("changes.view_btn"),
                emoji="learn",
                route_prefix=P.ABOUT_NAV,
                payload={
                    "tab": "changes",
                    "scope": "game",
                    "game": meta.key,
                    "games_page": page,
                    "page": 0,
                },
            )
        )
        preview = _preview(meta.name, emoji.get_game_emoji(meta.key), release, text)
        section.add_text(TextDisplay(markdown_content=preview))
        container.add_section(section)
    _add_pager(container, text, page, pages, {"tab": "changes", "scope": "games"})


def _detail(
    container: Container,
    emoji: EmojiResolver,
    text: TextConfig,
    log: Changelog,
    page: int,
    games_page: int,
) -> None:
    pages = _release_pages(log, emoji, text)
    if not pages:
        style.add_body(container, text.get("changes.empty"))
        return
    page = max(0, min(page, len(pages) - 1))
    for index, block in enumerate(pages[page]):
        if index:
            style.add_divider(container)
        style.add_body(container, block)
    payload = {"tab": "changes", "scope": log.kind}
    if log.kind == "game":
        payload.update(game=log.key, games_page=games_page)
    _add_pager(container, text, page, len(pages), payload)


def _tabs(container: Container, text: TextConfig, scope: str) -> None:
    row = ActionRow()
    for target, icon in (("games", "game"), ("bot", "logo"), ("platform", "configure")):
        active = target == scope
        row.add_button(
            Button(
                source=target,
                label=text.get(f"changes.{target}_btn"),
                style=ButtonStyle.PRIMARY if active else ButtonStyle.SECONDARY,
                emoji=icon,
                disabled=active,
                route_prefix=P.ABOUT_NAV,
                payload={"tab": "changes", "scope": target},
            )
        )
    container.add_action_row(row)


def build_changes_view(
    emoji: EmojiResolver,
    text: TextConfig,
    changelogs: ChangelogCatalog,
    games: Sequence[GameMetadata],
    *,
    scope: str = "hub",
    game_key: str | None = None,
    page: int = 0,
    games_page: int = 0,
) -> LayoutView:
    container = Container()
    forward = emoji.get("forward")
    if scope == "game" and game_key:
        meta = next((item for item in games if item.key == game_key), None)
        title = text.get(
            "changes.game_title",
            forward=forward,
            game=meta.name if meta else game_key,
            game_emoji=emoji.get_game_emoji(game_key),
        )
        style.add_header(container, title, emoji=emoji.get("logo"))
        log = changelogs.for_game(game_key)
        if meta and not log.latest:
            style.add_meta(
                container, text.get("changes.game_subtitle", version=meta.version)
            )
        _detail(container, emoji, text, log, page, games_page)
        add_back(
            container,
            text,
            label_key="changes.back_games_btn",
            payload={"tab": "changes", "scope": "games", "page": games_page},
        )
    elif scope in ("bot", "platform", "games"):
        title = text.get(f"changes.{scope}_title", forward=forward)
        style.add_header(container, title, emoji=emoji.get("logo"))
        style.add_subtitle(
            container, text.get(f"changes.{scope}_subtitle", count=len(games))
        )
        _tabs(container, text, scope)
        style.add_divider(container)
        if scope == "games":
            _games_list(container, emoji, text, changelogs, games, page)
        else:
            log = changelogs.bot if scope == "bot" else changelogs.platform
            _detail(container, emoji, text, log, page, games_page)
        add_back(container, text, payload={"tab": "changes", "scope": "hub"})
    else:
        style.add_header(
            container,
            text.get("changes.title", forward=forward),
            emoji=emoji.get("logo"),
        )
        _tabs(container, text, "hub")
        style.add_divider(container)
        _hub(container, emoji, text, changelogs, games)
        add_back(container, text)
    return LayoutView().add_container(container)
