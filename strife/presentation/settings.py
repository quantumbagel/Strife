from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from strife.engine.metadata import OptionType, SettingOption

SELECT_OPTION_LIMIT = 25
INT_SETTING_SELECT_LIMIT = SELECT_OPTION_LIMIT


def int_setting_bounds(option: SettingOption) -> tuple[int, int]:
    minimum = option.minimum if option.minimum is not None else int(option.default)
    maximum = option.maximum if option.maximum is not None else minimum + 5
    return minimum, maximum


def int_setting_fits_select(option: SettingOption) -> bool:
    minimum, maximum = int_setting_bounds(option)
    return maximum - minimum + 1 <= INT_SETTING_SELECT_LIMIT


def choice_emoji_for(
    option: SettingOption, value: str, *, default: str = "pointing"
) -> str:
    if option.choice_emojis:
        for choice_value, emoji_key in option.choice_emojis:
            if choice_value == value:
                return emoji_key
    if option.emoji:
        return option.emoji
    return default


def format_setting_value(
    option: SettingOption,
    value: Any,
    *,
    on_label: str = "On",
    off_label: str = "Off",
) -> str:
    if option.type == OptionType.BOOL:
        return on_label if bool(value) else off_label
    if option.type == OptionType.CHOICE:
        return str(value).capitalize()
    return str(value)


def format_setting_display(
    option: SettingOption,
    value: Any,
    *,
    on_label: str = "On",
    off_label: str = "Off",
) -> str:
    display_value = format_setting_value(
        option, value, on_label=on_label, off_label=off_label
    )
    return f"{option.title}: {display_value}"


def format_settings_rules(
    options: tuple[SettingOption, ...],
    settings: Mapping[str, Any],
    *,
    on_label: str,
    off_label: str,
    effective: Mapping[str, Any] | None = None,
    adjusted: Callable[[str, str], str] | None = None,
) -> list[str]:
    """One ``Title: value`` line per option.

    With ``effective`` (what the table actually plays), each line shows that
    value; where it differs from ``settings``, ``adjusted(line, requested)``
    rewrites the line to name the requested value.
    """
    lines: list[str] = []
    for option in options:
        requested = settings.get(option.key, option.default)
        value = requested if effective is None else effective.get(option.key, requested)
        line = format_setting_display(
            option, value, on_label=on_label, off_label=off_label
        )
        if adjusted is not None and value != requested:
            line = adjusted(
                line,
                format_setting_value(
                    option, requested, on_label=on_label, off_label=off_label
                ),
            )
        lines.append(line)
    return lines
