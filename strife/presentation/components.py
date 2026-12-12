from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class TextSize(StrEnum):
    HEADER = "header"
    SUBHEADER = "subheader"
    BODY = "body"


class Align(StrEnum):
    LEFT = "left"
    CENTER = "center"
    RIGHT = "right"


class ButtonStyle(StrEnum):
    PRIMARY = "primary"
    SECONDARY = "secondary"
    SUCCESS = "success"
    DANGER = "danger"
    LINK = "link"


@dataclass
class TextDisplay:
    markdown_content: str
    size_style: TextSize = TextSize.BODY
    alignment: Align = Align.LEFT


@dataclass
class Separator:
    visible: bool = True


@dataclass
class MediaGalleryItem:
    media_url: str
    description: str | None = None


@dataclass
class MediaGallery:
    items: list[MediaGalleryItem] = field(default_factory=list)

    def add_item(self, item: MediaGalleryItem) -> MediaGallery:
        self.items.append(item)
        return self


@dataclass
class Section:
    children: list[TextDisplay] = field(default_factory=list)
    accessory: Button | None = None

    def add_text(self, text: TextDisplay) -> Section:
        self.children.append(text)
        return self


@dataclass
class Button:
    source: str = ""
    label: str = ""
    style: ButtonStyle = ButtonStyle.SECONDARY
    emoji: str | None = None
    url: str | None = None
    disabled: bool = False
    payload: dict | None = None
    route_prefix: str | None = None
    resource_id: int | None = None
    query: bool = False


@dataclass
class SelectChoice:
    """One option in a string select.

    ``label`` and ``description`` are plain text. Discord does not render
    markdown or custom-emoji mentions in them; put custom emoji in ``emoji``.
    """

    label: str
    value: str
    description: str | None = None
    emoji: str | None = None
    default: bool = False


@dataclass(frozen=True)
class FormField:
    source: str
    choices: tuple[str, ...]
    multi: bool
    default: str | tuple[str, ...] | None
    min_values: int = 1
    max_values: int = 1


@dataclass(frozen=True)
class SelectOffer:
    """A non-form string select and the values it rendered.

    ``choices`` is the option values on the view, not a game-rules guess.
    A submit whose source matches this select has to land in that list.
    """

    choices: tuple[str, ...]
    min_values: int = 1
    max_values: int = 1


@dataclass
class Select:
    source: str
    choices: list[SelectChoice] = field(default_factory=list)
    placeholder: str | None = None
    min_values: int = 1
    max_values: int = 1
    disabled: bool = False
    payload: dict | None = None
    route_prefix: str | None = None
    resource_id: int | None = None
    query: bool = False
    form: bool = False


@dataclass
class ChannelSelect:
    source: str
    placeholder: str | None = None
    channel_types: tuple[str, ...] = ("text",)
    min_values: int = 1
    max_values: int = 1
    default_id: int | None = None
    disabled: bool = False
    payload: dict | None = None
    route_prefix: str | None = None
    resource_id: int | None = None


@dataclass
class UserSelect:
    source: str
    placeholder: str | None = None
    min_values: int = 1
    max_values: int = 1
    disabled: bool = False
    payload: dict | None = None
    route_prefix: str | None = None
    resource_id: int | None = None


def small_text(content: str) -> str:
    stripped = content.strip()
    if stripped.startswith("-#"):
        return stripped
    return f"-# {stripped}"


@dataclass
class DescribedSelect:
    description: str
    select: Select | ChannelSelect | UserSelect
    label: str | None = None


@dataclass
class ActionRow:
    items: list[Button | Select | ChannelSelect | UserSelect] = field(
        default_factory=list
    )

    def add_button(self, button: Button) -> ActionRow:
        self.items.append(button)
        return self

    def add_select(self, select: Select) -> ActionRow:
        self.items.append(select)
        return self

    def add_channel_select(self, channel_select: ChannelSelect) -> ActionRow:
        self.items.append(channel_select)
        return self

    def add_user_select(self, user_select: UserSelect) -> ActionRow:
        self.items.append(user_select)
        return self


@dataclass
class Container:
    children: list[
        TextDisplay | Separator | MediaGallery | ActionRow | Section | DescribedSelect
    ] = field(default_factory=list)

    def add_text(self, text: TextDisplay) -> Container:
        self.children.append(text)
        return self

    def add_separator(self, separator: Separator | None = None) -> Container:
        self.children.append(
            separator if separator is not None else Separator(visible=False)
        )
        return self

    def set_gallery(self, gallery: MediaGallery) -> Container:
        self.children.append(gallery)
        return self

    def add_action_row(self, row: ActionRow) -> Container:
        self.children.append(row)
        return self

    def add_section(self, section: Section) -> Container:
        self.children.append(section)
        return self

    def add_described_select(self, described: DescribedSelect) -> Container:
        self.children.append(described)
        return self


@dataclass
class ViewFile:
    """Binary attachment for a layout. Host converts this to a Discord file."""

    data: bytes
    filename: str
    description: str | None = None


@dataclass(frozen=True, slots=True)
class DeferredViewFile:
    """Replay-only attachment. The renderer must own a snapshot, not a live game."""

    render: Callable[[], bytes]
    filename: str
    description: str | None = None

    @property
    def data(self) -> bytes:
        return self.render()


@dataclass
class LayoutView:
    children: list[
        Container | ActionRow | TextDisplay | Separator | MediaGallery | Section
    ] = field(default_factory=list)
    files: list[ViewFile | DeferredViewFile] = field(default_factory=list)

    def add_container(self, container: Container) -> LayoutView:
        self.children.append(container)
        return self

    @property
    def containers(self) -> list[Container]:
        return [child for child in self.children if isinstance(child, Container)]

    def add_action_row(self, row: ActionRow) -> LayoutView:
        self.children.append(row)
        return self

    def add_section(self, section: Section) -> LayoutView:
        self.children.append(section)
        return self

    def header(
        self,
        emoji_name: str,
        title: str,
        *,
        emoji_resolver: object | None = None,
        base: bool = False,
    ) -> LayoutView:
        emoji = (
            emoji_resolver.get(emoji_name, base=base)  # type: ignore[union-attr]
            if emoji_resolver is not None
            else emoji_name
        )
        self.children.append(
            TextDisplay(
                markdown_content=f"### {emoji} {title}",
                size_style=TextSize.HEADER,
            )
        )
        return self


def walk_interactive(
    view: LayoutView,
) -> list[Button | Select | ChannelSelect | UserSelect]:
    items: list[Button | Select | ChannelSelect | UserSelect] = []

    def visit(node: object) -> None:
        if isinstance(node, Button | Select | ChannelSelect | UserSelect):
            items.append(node)
        elif isinstance(node, ActionRow):
            for child in node.items:
                visit(child)
        elif isinstance(node, Container):
            for child in node.children:
                visit(child)
        elif isinstance(node, DescribedSelect):
            visit(node.select)
        elif isinstance(node, Section):
            if node.accessory:
                visit(node.accessory)
            for child in node.children:
                visit(child)
        elif isinstance(node, LayoutView):
            for child in node.children:
                visit(child)

    visit(view)
    return items


def disable_all(view: LayoutView) -> None:
    for item in walk_interactive(view):
        item.disabled = True


def _is_query_control(item: Button | Select | ChannelSelect | UserSelect) -> bool:
    if isinstance(item, Button):
        return item.query or item.style == ButtonStyle.LINK or not item.source
    return bool(getattr(item, "query", False))


def _is_form_select(item: Button | Select | ChannelSelect | UserSelect) -> bool:
    return isinstance(item, Select) and item.form


def query_sources(view: LayoutView) -> set[str]:
    """Sources marked as query (or link) controls — never submitted as moves."""
    sources: set[str] = set()
    for item in walk_interactive(view):
        if _is_query_control(item) and item.source:
            sources.add(item.source)
    return sources


def select_offers(view: LayoutView) -> dict[str, SelectOffer]:
    """Non-form string selects: the choice list a move with that source may use."""
    offers: dict[str, SelectOffer] = {}
    for item in walk_interactive(view):
        if not isinstance(item, Select) or item.form or item.query or not item.source:
            continue
        offers[item.source] = SelectOffer(
            choices=tuple(choice.value for choice in item.choices),
            min_values=item.min_values,
            max_values=item.max_values,
        )
    return offers


def form_fields(view: LayoutView) -> dict[str, FormField]:
    """Form selects: stored per seat until the next real move."""
    fields: dict[str, FormField] = {}
    for item in walk_interactive(view):
        if not isinstance(item, Select) or not item.form or not item.source:
            continue
        multi = item.max_values != 1
        defaults = tuple(choice.value for choice in item.choices if choice.default)
        if not defaults:
            default: str | tuple[str, ...] | None = None
        elif multi:
            default = defaults
        else:
            default = defaults[0]
        fields[item.source] = FormField(
            source=item.source,
            choices=tuple(choice.value for choice in item.choices),
            multi=multi,
            default=default,
            min_values=item.min_values,
            max_values=item.max_values,
        )
    return fields


def default_form_values(fields: Mapping[str, Any]) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for name, form_field in fields.items():
        if form_field.default is None:
            continue
        min_values = getattr(form_field, "min_values", 1)
        if form_field.multi:
            value = (
                list(form_field.default)
                if isinstance(form_field.default, tuple)
                else [form_field.default]
            )
            if len(value) < min_values:
                continue
            values[name] = value
        else:
            if min_values > 1:
                continue
            values[name] = form_field.default
    return values


def move_sources(view: LayoutView) -> set[str]:
    """Interactive sources that should resolve ``request_input``."""
    sources: set[str] = set()
    for item in walk_interactive(view):
        if item.source and not _is_query_control(item) and not _is_form_select(item):
            sources.add(item.source)
    return sources
