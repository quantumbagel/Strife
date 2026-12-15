from __future__ import annotations

from collections.abc import Iterable, Mapping

from strife.config.text import TextConfig
from strife.engine.players import GameOutcome, Player
from strife.presentation import style
from strife.presentation.components import (
    ActionRow,
    Button,
    ButtonStyle,
    Container,
    LayoutView,
)
from strife.presentation.emoji import EmojiResolver
from strife.presentation.roster import member_line
from strife.routing import prefixes as P


def result_icon(result: str | None) -> str:
    return {"win": "success", "loss": "error", "draw": "hmm"}.get(result, "bullet")


def outcome_caption(
    *,
    description: str | None,
    winner: str | None,
    results: Iterable[str | None],
    status: str,
    text: TextConfig,
    emoji: EmojiResolver,
) -> str:
    """Use the same verdict for a live result and its recorded replay."""
    outcomes = set(results)
    if winner:
        description = description or text.get("match.winner", winner=winner)
    if status in {"abandoned", "cancelled", "errored"}:
        icon = "error"
        description = description or text.get("replay.abandoned")
    elif outcomes == {"loss"} and not winner:
        icon = "error"
        description = description or text.get("profile.result_loss")
    elif not description:
        icon = "hmm"
        description = text.get("match.draw")
    elif winner or "win" in outcomes:
        icon = "success"
    elif "draw" in outcomes:
        icon = "hmm"
    else:
        icon = "bullet"
    # Bot names and some game captions already carry emphasis. Discord renders
    # adjacent closing bold markers literally instead of nesting them.
    caption = description if "**" in description else f"**{description}**"
    return f"{emoji.get(icon)} {caption}"


def rematch_eligible(
    players: list[Player],
    removed_seats: set[int] | frozenset[int] = frozenset(),
    taken_over_seats: set[int] | frozenset[int] = frozenset(),
) -> list[Player]:
    """Humans who finished the match: not removed mid-game and not taken over by a bot."""
    return [
        p
        for p in players
        if p.user_id
        and not p.is_bot
        and p.seat not in taken_over_seats
        and p.seat not in removed_seats
    ]


def build_results_view(
    *,
    game_name: str,
    game_key: str,
    outcome: GameOutcome,
    players: list[Player],
    thread_id: int,
    match_id: int,
    text: TextConfig,
    emoji: EmojiResolver,
    match_code: str | None = None,
    rematch_count: int = 0,
    rematch_disabled: bool = False,
    rematch_expired: bool = False,
    rematch_expires_at: int | None = None,
    rematch_restarting: bool = False,
    rematch_starting: bool = False,
    replay_disabled: bool = False,
    match_status: str = "completed",
    removed_seats: set[int] | frozenset[int] = frozenset(),
    taken_over_seats: set[int] | frozenset[int] = frozenset(),
    role_keys: Mapping[int, str | None] | None = None,
) -> LayoutView:
    view = LayoutView()
    container = Container()

    forward = emoji.get("forward")
    title = text.get("match.result_title", game_name=game_name, forward=forward)
    if match_code:
        title += " " + text.get("match.result_code", code=match_code)
    style.add_header(container, title, emoji=emoji.get_game_emoji(game_key))

    summary = outcome.summary or {}
    winner_seat = summary.get("winner")
    winner = next((p for p in players if p.seat == winner_seat), None)
    caption = outcome_caption(
        description=outcome.description or summary.get("description"),
        winner=winner.mention_for(emoji)
        if winner
        else summary.get("winning_faction") or summary.get("winner_faction"),
        results=outcome.results.values(),
        status=match_status,
        text=text,
        emoji=emoji,
    )
    style.add_body(container, caption)

    raw_player_descriptions = (
        getattr(outcome, "player_descriptions", None)
        or summary.get("player_descriptions")
        or {}
    )
    player_descriptions = {str(k): v for k, v in raw_player_descriptions.items()}

    lines = []
    for player in players:
        result = outcome.results.get(player.seat, "—")
        role_key = (
            role_keys.get(player.seat) if role_keys is not None else player.role_key
        )
        role = f" ({role_key.replace('_', ' ').title()})" if role_key else ""

        if player.seat in taken_over_seats and outcome.results.get(player.seat):
            # Matches the stored row: a bot finished this AFK seat, so the
            # result (even a win) isn't the player's.
            res_emoji = emoji.get("error")
            res_text = text.get("match.result_taken_over")
        else:
            res_emoji = emoji.get(result_icon(result))
            res_text = player_descriptions.get(str(player.seat)) or (
                str(result).capitalize() if result else "—"
            )

        name = member_line(
            emoji,
            user_id=player.user_id,
            display_name=player.display_name,
            is_bot=player.is_bot and player.seat not in taken_over_seats,
            bot_difficulty=None
            if player.seat in taken_over_seats
            else player.bot_difficulty,
        )
        lines.append(f"{name}{role} {forward} {res_emoji} {res_text}")

    if lines:
        style.add_divider(container)
        style.add_body(container, "\n".join(lines))

    total = len(rematch_eligible(players, removed_seats, taken_over_seats))
    disabled = (
        rematch_disabled
        or rematch_restarting
        or rematch_starting
        or rematch_expired
        or not total
    )
    rematch_label = (
        text.get("match.rematch_label")
        if disabled
        else text.get("match.rematch_progress", count=rematch_count, total=total)
    )
    if rematch_starting:
        style.add_meta(container, text.get("match.rematch_starting"))
    elif rematch_restarting:
        style.add_meta(container, text.get("match.rematch_restarting"))
    elif rematch_disabled and replay_disabled and match_id <= 0:
        style.add_meta(container, text.get("match.rematch_unsaved"))
    elif not total:
        style.add_meta(container, text.get("match.rematch_no_players"))
    elif rematch_expired:
        style.add_meta(container, text.get("match.rematch_expired"))
    elif rematch_disabled:
        style.add_meta(container, text.get("match.rematch_unavailable"))
    elif rematch_expires_at is not None:
        style.add_meta(
            container, text.get("match.rematch_expires", expires=rematch_expires_at)
        )

    row = ActionRow()
    row.add_button(
        Button(
            source="vote",
            label=rematch_label,
            style=ButtonStyle.PRIMARY,
            emoji="rematch",
            route_prefix=P.REMATCH,
            resource_id=thread_id,
            disabled=disabled,
        )
    )
    row.add_button(
        Button(
            source="open",
            label=text.get("match.view_replay_label"),
            style=ButtonStyle.SECONDARY,
            emoji="spectate",
            route_prefix=P.R_NAV,
            resource_id=match_id,
            payload={"frame": 0, "fresh": True},
            disabled=replay_disabled or match_id <= 0,
        )
    )
    container.add_action_row(row)
    view.add_container(container)
    return view
