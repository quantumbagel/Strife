from __future__ import annotations

import asyncio
from collections import Counter
from typing import ClassVar

from strife.engine import (
    BotRequest,
    Game,
    GameContext,
    GameOutcome,
    Move,
    Player,
    Result,
    SeatPrompt,
    run_cpu,
    select_value,
)
from strife.games.mafia.bot import choose_mafia_move
from strife.games.mafia.roles import compose_roles, describe_deal
from strife.presentation.components import (
    ActionRow,
    Button,
    ButtonStyle,
    Container,
    LayoutView,
    Select,
    SelectChoice,
    TextDisplay,
)
from strife.presentation.game_ui import message_lead, query_panel
from strife.presentation.roster import member_line
from strife.presentation.style import history_block


class Mafia(Game):
    _ROLE_EMOJI: ClassVar[dict[str, str]] = {
        "mafia": "werewolf",
        "villager": "villager",
        "doctor": "doctor",
        "detective": "detective",
    }

    def __init__(self, players, settings, rng):
        super().__init__(players, settings, rng)
        role_list = compose_roles(self.metadata, len(players), settings, rng)
        self._setup_note = describe_deal(settings, role_list)
        self.role: dict[int, str] = {
            p.seat: role_list[i] for i, p in enumerate(players)
        }
        for player in players:
            player.role_key = self.role[player.seat]
        self.alive: set[int] = {p.seat for p in players}
        self.forfeited: set[int] = set()
        self.day = 0
        self.history: list[str] = []
        self._phase = "night"
        self.death_reason: dict[int, str] = {}
        self.investigations: dict[int, list[str]] = {}
        self._night_views: dict[int, LayoutView] = {}
        self._final_winner: str | None = None

    def _name(self, seat: int) -> str:
        return self.players[seat].mention

    def _choice_label(self, seat: int, seats: list[int]) -> str:
        """Select text. Shared names get a stable suffix so the rows stay distinct."""
        name = self.players[seat].display_name
        same = sum(1 for other in seats if self.players[other].display_name == name)
        if same < 2 and name != "Skip":
            return name
        player = self.players[seat]
        suffix = f" ({player.user_id})" if player.user_id is not None else f" ({seat + 1})"
        room = 100 - len(suffix)
        if room <= 0:
            return suffix[:100]
        return f"{name[:room]}{suffix}"

    def _role_emoji(self, ctx: GameContext, role: str) -> str:
        key = self._ROLE_EMOJI.get(role)
        if key is None:
            return ctx.emoji.get("user", base=True)
        return ctx.emoji.get(key)

    def _roster_with_roles(self, ctx: GameContext) -> str:
        forward = ctx.emoji.get("forward", base=True)
        lines = []
        for player in self.players:
            role = self.role.get(player.seat, "unknown")
            role_emoji = self._role_emoji(ctx, role)
            name = member_line(
                ctx.emoji,
                user_id=player.user_id,
                display_name=player.display_name,
                is_bot=player.is_bot,
                bot_difficulty=player.bot_difficulty,
            )
            if player.seat in self.alive:
                status = "Alive"
            else:
                reason = self.death_reason.get(player.seat, "out")
                status = f"Dead ({reason})"
            bullet = ctx.emoji.get("bullet", base=True)
            lines.append(
                f"{bullet} {name} {forward} {role_emoji} **{role.title()}** · {status}"
            )
        return "**Players (roles revealed)**\n" + (
            "\n".join(lines) if lines else "_None_"
        )

    def render_replay(
        self, ctx: GameContext, live_view: LayoutView | None
    ) -> LayoutView | None:
        if self._final_winner is not None:
            # The last frame is the finished match, as the thread showed it.
            return self._game_over_view(ctx, self._final_winner)
        view = LayoutView()
        container = Container()
        if self._phase == "day":
            message_lead(
                container,
                "Discussion and vote.",
                emoji=ctx.emoji,
                prefix_emoji="loading",
            )
        else:
            message_lead(
                container,
                "Night falls across the town...",
                emoji=ctx.emoji,
                prefix_emoji="timer",
            )
        container.add_text(TextDisplay(markdown_content=self._roster_with_roles(ctx)))
        history_block = self._history_block(ctx)
        if history_block:
            container.add_separator()
            container.add_text(TextDisplay(markdown_content=history_block))
        view.add_container(container)
        return view

    def replay_label(self) -> str | None:
        label = "Day" if self._phase == "day" else "Night"
        return f"{label} {self.day}"

    def _alive_roster(self, ctx: GameContext, alive: set[int] | None = None) -> str:
        seats = sorted(alive if alive is not None else self.alive)
        lines = [
            member_line(
                ctx.emoji,
                user_id=self.players[s].user_id,
                display_name=self.players[s].display_name,
                is_bot=self.players[s].is_bot,
                bot_difficulty=self.players[s].bot_difficulty,
            )
            for s in seats
        ]
        return "**Players**\n" + ("\n".join(lines) if lines else "_None_")

    def _history_block(
        self, ctx: GameContext, history: list[str] | None = None
    ) -> str | None:
        entries = history if history is not None else self.history
        return history_block(entries, ctx.emoji)

    def _game_over_view(
        self, ctx: GameContext, winner: str, roles: dict[int, str] | None = None
    ) -> LayoutView:
        role_map = roles if roles is not None else self.role
        view = LayoutView()
        container = Container()
        message_lead(
            container,
            f"{winner.title()} wins!",
            emoji=ctx.emoji,
            prefix_emoji="success",
        )
        forward = ctx.emoji.get("forward", base=True)
        lines = []
        for player in self.players:
            role = role_map.get(player.seat, "unknown")
            role_emoji = self._role_emoji(ctx, role)
            name = member_line(
                ctx.emoji,
                user_id=player.user_id,
                display_name=player.display_name,
                is_bot=player.is_bot,
                bot_difficulty=player.bot_difficulty,
            )
            lines.append(
                f"{ctx.emoji.get('bullet', base=True)} {name} {forward} {role_emoji} **{role.title()}**"
            )
        container.add_text(TextDisplay(markdown_content="\n".join(lines)))
        recent_history = self._history_block(ctx)
        if recent_history:
            container.add_separator()
            container.add_text(TextDisplay(markdown_content=recent_history))
        view.add_container(container)
        return view

    async def play(self, ctx: GameContext) -> GameOutcome:
        await ctx.record_event("roles_assigned", {"roles": self.role})
        await self._send_role_dms(ctx)
        winner = None
        while winner is None:
            self.day += 1
            await self._night(ctx)
            winner = self._winner()
            if winner:
                break
            await self._day(ctx)
            winner = self._winner()
        await ctx.record_event(
            "winner", {"winning_faction": winner, "roles": self.role}
        )
        return self._finish(winner)

    async def final_view(
        self, ctx: GameContext, outcome: GameOutcome
    ) -> LayoutView | None:
        summary = outcome.summary or {}
        winner = summary.get("winning_faction", "unknown")
        self._final_winner = winner
        return self._game_over_view(ctx, winner)

    def _normalize_target(self, move: Move) -> str | int | None:
        target = select_value(move, "target")
        if target is not None:
            move.args["target"] = target
        return target

    def _parse_seat(self, raw: str | int | None) -> int | None:
        if raw is None or raw == "skip":
            return None
        if isinstance(raw, int):
            seat = raw
        elif isinstance(raw, str) and raw.isdigit():
            seat = int(raw)
        else:
            return None
        if seat not in self.role:
            return None
        return seat

    def _parse_alive_target(self, raw: str | int | None) -> int | None:
        seat = self._parse_seat(raw)
        if seat is None or seat not in self.alive:
            return None
        return seat

    async def _send_role_dms(self, ctx: GameContext) -> None:
        async def send_one(player: Player) -> None:
            role = self.role[player.seat]
            role_emoji = self._role_emoji(ctx, role)
            instructions = next(
                (r.instructions for r in self.metadata.roles if r.key == role), ""
            )
            view = LayoutView()
            container = Container()
            message_lead(
                container, instructions or f"Your Role: {role.title()}", emoji=ctx.emoji
            )
            if role == "mafia":
                teammates = [
                    self._name(p.seat)
                    for p in self.players
                    if self.role[p.seat] == "mafia" and p.seat != player.seat
                ]
                if teammates:
                    container.add_separator()
                    container.add_text(
                        TextDisplay(
                            markdown_content=(
                                f"{role_emoji} **Mafia teammates:** {', '.join(teammates)}"
                            )
                        )
                    )
            view.add_container(container)
            # After a restart, catch-up re-sends each seat's latest DM only to
            # the seats the next request waits on. By day that is a role DM
            # for plain villagers and a night DM for everyone else, so an
            # announced failure would mark the seat as a villager. Peek Role
            # shows the same text when the DM never arrives.
            await ctx.send_private(player.seat, view, announce_failure=False)

        await asyncio.gather(*(send_one(player) for player in self.players))

    async def _night(self, ctx: GameContext) -> None:
        self._phase = "night"
        await ctx.update(
            self._public_view(
                ctx,
                lead="Night falls across the town...",
                prefix_emoji="timer",
            )
        )
        await ctx.record_event("night_start", {"day": self.day})
        # A removal logged before night_start is applied there, so pick the
        # night actors after it. Otherwise the night waits on a seat that left.
        acting = sorted(
            seat
            for seat in self.alive
            if self.role[seat] in {"mafia", "doctor", "detective"}
        )
        source_map = {"mafia": "kill", "doctor": "protect", "detective": "investigate"}
        private_views: dict[int, LayoutView] = {}
        per_seat: dict[int, SeatPrompt] = {}
        for seat in acting:
            role = self.role[seat]
            shown = [
                s
                for s in sorted(self.alive)
                if not (role == "mafia" and self.role[s] == "mafia")
            ]
            choices = [
                SelectChoice(label=self._choice_label(s, shown), value=str(s))
                for s in shown
            ]
            private = LayoutView()
            container = Container()
            source = source_map[role]
            if choices:
                message_lead(
                    container,
                    f"Choose a target as **{role.title()}**",
                    emoji=ctx.emoji,
                    prefix_emoji="loading",
                )
                row = ActionRow()
                row.add_select(
                    Select(
                        source=source, placeholder="Choose a target", choices=choices
                    )
                )
                container.add_action_row(row)
            else:
                message_lead(
                    container,
                    "No valid targets tonight.",
                    emoji=ctx.emoji,
                    prefix_emoji="hmm",
                )
            private.add_container(container)
            private_views[seat] = private
            per_seat[seat] = SeatPrompt(sources={source})

        self._night_views = private_views
        # Night actions are simultaneous. Someone alive when the night opened
        # can still be investigated after they are killed or leave.
        eligible = set(self.alive)
        # Only night roles get this DM, and after a restart only they get it
        # re-sent, so an announced failure would out them. The Night Action
        # button shows the same menu when the DM never arrives.
        await asyncio.gather(
            *(
                ctx.send_private(seat, private_views[seat], announce_failure=False)
                for seat in acting
            )
        )
        public = self._public_view(
            ctx,
            lead="Waiting for night actions...",
            prefix_emoji="loading",
        )
        moves = await ctx.request_inputs(
            public,
            actors=set(acting),
            sources=None,
            per_seat=per_seat,
            until="all",
            conceal_actors=True,
        )
        self._night_views = {}
        for move in moves.values():
            if move.interrupt is not None:
                continue
            self._normalize_target(move)

        victim = None
        if self._winner() is None:
            # A seat that already left is gone before this phase resolves.
            # Their locked kill or save does not happen. Mafia are never
            # offered as kill targets, so a mafia target is not a kill.
            kills = [
                seat_target
                for seat, m in moves.items()
                if (
                    m.interrupt is None
                    and seat in self.alive
                    and self.role[seat] == "mafia"
                )
                for seat_target in [self._parse_alive_target(self._normalize_target(m))]
                if seat_target is not None and self.role[seat_target] != "mafia"
            ]
            protects = [
                seat_target
                for seat, m in moves.items()
                if (
                    m.interrupt is None
                    and seat in self.alive
                    and self.role[seat] == "doctor"
                )
                for seat_target in [self._parse_alive_target(self._normalize_target(m))]
                if seat_target is not None
            ]
            if kills:
                tally = Counter(kills)
                top = tally.most_common()
                if len(top) == 1 or top[0][1] > top[1][1]:
                    victim = top[0][0]
                else:
                    tied_votes = top[0][1]
                    tied = [seat for seat, count in top if count == tied_votes]
                    victim = self.rng.choice(tied)
                if protects and victim in protects:
                    victim = None
            if victim is not None and victim in self.alive:
                self._eliminate_player(victim)
                self.death_reason[victim] = "night"
                self.history.append(
                    f"Night {self.day}: {self._name(victim)} was eliminated."
                )
        await ctx.record_event(
            "night_outcome", {"victim": victim, "history": list(self.history)}
        )

        for seat, move in moves.items():
            if move.interrupt is not None:
                continue
            target = self._parse_seat(self._normalize_target(move))
            if (
                self.role.get(seat) == "detective"
                and target is not None
                and target in eligible
            ):
                alignment = "mafia" if self.role.get(target) == "mafia" else "town"
                finding = f"{self._name(target)} is **{alignment.upper()}**"
                self.investigations.setdefault(seat, []).append(finding)
                reveal = LayoutView()
                container = Container()
                message_lead(
                    container,
                    finding,
                    emoji=ctx.emoji,
                    prefix_emoji="detective",
                )
                reveal.add_container(container)
                # A failed DM must not name the detective in the thread.
                # Peek keeps the same result when the DM never arrives.
                await ctx.send_private(seat, reveal, announce_failure=False)
                await ctx.record_event(
                    "detective_reveal",
                    {"detective": seat, "target": target, "alignment": alignment},
                )

    async def _day(self, ctx: GameContext) -> None:
        self._phase = "day"
        day_view = self._day_view(ctx)
        votes = await ctx.request_inputs(
            day_view, actors=set(self.alive), sources={"vote"}, until="all"
        )
        tally: Counter[int] = Counter()
        skips = 0
        for move in votes.values():
            if move.interrupt is not None:
                continue
            target = self._normalize_target(move)
            # The ballot stays on the day result. It does not count once they have left.
            if move.actor_seat not in self.alive:
                continue
            if target == "skip":
                skips += 1
                continue
            seat_target = self._parse_alive_target(target)
            if seat_target is not None:
                tally[seat_target] += 1
        lynched = None
        if self._winner() is None and tally:
            # Skip is a ballot option. The top player is lynched only with
            # strictly more votes than Skip and than every other player.
            top = tally.most_common()
            runner_up = max(skips, top[1][1] if len(top) > 1 else 0)
            if top[0][1] > runner_up:
                lynched = top[0][0]
                self._eliminate_player(lynched)
                self.death_reason[lynched] = "day"
                self.history.append(
                    f"Day {self.day}: {self._name(lynched)} was lynched."
                )
        await ctx.record_event(
            "day_outcome",
            {
                "lynched": lynched,
                "history": list(self.history),
                "votes": {seat: m.args.get("target") for seat, m in votes.items()},
            },
        )

    def _public_view_replay(
        self,
        ctx: GameContext,
        *,
        lead: str | None = None,
        prefix_emoji: str | None = None,
        alive: set[int] | None = None,
        history: list[str] | None = None,
    ) -> LayoutView:
        view = LayoutView()
        container = Container()
        message_lead(container, lead, emoji=ctx.emoji, prefix_emoji=prefix_emoji)
        if self._setup_note:
            container.add_text(TextDisplay(markdown_content=self._setup_note))
        container.add_text(TextDisplay(markdown_content=self._alive_roster(ctx, alive)))
        history_block = self._history_block(ctx, history)
        if history_block:
            container.add_separator()
            container.add_text(TextDisplay(markdown_content=history_block))

        view.add_container(container)
        return view

    def _public_view(
        self,
        ctx: GameContext,
        *,
        lead: str | None = None,
        prefix_emoji: str | None = None,
        alive: set[int] | None = None,
        history: list[str] | None = None,
    ) -> LayoutView:
        view = self._public_view_replay(
            ctx, lead=lead, prefix_emoji=prefix_emoji, alive=alive, history=history
        )
        container = view.containers[0]
        row = ActionRow()
        row.add_button(
            Button(
                source="peek",
                label="Peek Role",
                emoji="peek",
                style=ButtonStyle.SECONDARY,
                query=True,
            )
        )
        if self._phase == "night" and self._night_views:
            row.add_button(
                Button(
                    source="night_act",
                    label="Night Action",
                    emoji="configure",
                    style=ButtonStyle.PRIMARY,
                    query=True,
                )
            )
        container.add_action_row(row)
        return view

    def _day_view_replay(self, ctx: GameContext) -> LayoutView:
        view = LayoutView()
        container = Container()
        message_lead(
            container,
            "Discussion and vote — cast your ballot below.",
            emoji=ctx.emoji,
            prefix_emoji="loading",
        )
        if self._setup_note:
            container.add_text(TextDisplay(markdown_content=self._setup_note))
        container.add_text(TextDisplay(markdown_content=self._alive_roster(ctx)))
        history_block = self._history_block(ctx)
        if history_block:
            container.add_separator()
            container.add_text(TextDisplay(markdown_content=history_block))

        view.add_container(container)
        return view

    def _day_view(self, ctx: GameContext) -> LayoutView:
        view = self._day_view_replay(ctx)
        container = view.containers[0]
        row = ActionRow()
        shown = sorted(self.alive)
        choices = [
            SelectChoice(label=self._choice_label(s, shown), value=str(s))
            for s in shown
        ]
        choices.append(SelectChoice(label="Skip", value="skip"))
        container.add_text(
            TextDisplay(
                markdown_content=(
                    "-# A player is lynched only with more votes than Skip and "
                    "than anyone else. A tie means no lynch."
                )
            )
        )
        row.add_select(
            Select(source="vote", placeholder="Cast your vote", choices=choices)
        )
        container.add_action_row(row)

        row2 = ActionRow()
        row2.add_button(
            Button(
                source="peek",
                label="Peek Role",
                emoji="peek",
                style=ButtonStyle.SECONDARY,
                query=True,
            )
        )
        container.add_action_row(row2)
        return view

    def _winner(self) -> str | None:
        mafia_alive = sum(1 for s in self.alive if self.role[s] == "mafia")
        town_alive = sum(1 for s in self.alive if self.role[s] != "mafia")
        if mafia_alive == 0:
            return "town"
        if mafia_alive >= town_alive:
            return "mafia"
        return None

    def _finish(self, winner: str) -> GameOutcome:
        results = {}
        for player in self.players:
            if self.role[player.seat] == "mafia":
                results[player.seat] = Result.WIN if winner == "mafia" else Result.LOSS
            else:
                results[player.seat] = Result.WIN if winner == "town" else Result.LOSS
        role_map = {player.seat: self.role[player.seat] for player in self.players}

        mafia_mentions = [str(p) for p in self.players if self.role[p.seat] == "mafia"]
        if winner == "mafia":
            description = f"Mafia won (parity reached) ({', '.join(mafia_mentions)})"
        else:
            description = "Town won (all Mafia eliminated)"

        player_descriptions = {}
        for player in self.players:
            role = self.role[player.seat]
            is_mafia = role == "mafia"
            if winner == "mafia":
                if is_mafia:
                    desc = (
                        "Won (survived)"
                        if player.seat in self.alive
                        else "Lynched by Town"
                        if self.death_reason.get(player.seat) == "day"
                        else "Eliminated"
                    )
                else:
                    if player.seat in self.alive:
                        desc = "Let mafia reach parity"
                    elif self.death_reason.get(player.seat) == "day":
                        desc = "Lynched by Town"
                    elif self.death_reason.get(player.seat) == "night":
                        desc = "Killed by Mafia"
                    else:
                        desc = "Eliminated"
            else:
                if is_mafia:
                    desc = (
                        "Lynched by Town"
                        if self.death_reason.get(player.seat) == "day"
                        else "Eliminated"
                    )
                else:
                    if player.seat in self.alive:
                        desc = "Won (survived)"
                    elif self.death_reason.get(player.seat) == "day":
                        desc = "Lynched by Town"
                    elif self.death_reason.get(player.seat) == "night":
                        desc = "Killed by Mafia"
                    else:
                        desc = "Eliminated"
            player_descriptions[player.seat] = desc

        for seat in self.forfeited:
            results[seat] = Result.LOSS
            player_descriptions[seat] = "Forfeited"

        return GameOutcome(
            results=results,
            summary={
                "winning_faction": winner,
                "roles": role_map,
            },
            description=description,
            player_descriptions=player_descriptions,
        )

    def active_seats(self) -> set[int]:
        return set(self.alive)

    def _eliminate_player(self, seat: int) -> None:
        self.alive.discard(seat)

    def remove_player(self, seat: int) -> None:
        # Anyone who leaves takes a loss, including a player already dead.
        self.forfeited.add(seat)
        if seat in self.alive:
            self.history.append(f"{self._name(seat)} left the game.")
        self.alive.discard(seat)

    def forfeit_end_outcome(
        self, forfeiter_seat: int, reason: str = "forfeit"
    ) -> GameOutcome:
        if len(self.alive) == 1 and forfeiter_seat in self.alive:
            winner = "mafia" if self.role.get(forfeiter_seat) == "mafia" else "town"
            outcome = self._finish(winner)
            outcome.summary["reason"] = reason
            return outcome
        self.alive.discard(forfeiter_seat)
        self.forfeited.add(forfeiter_seat)
        self.death_reason.setdefault(forfeiter_seat, "forfeit")
        winner = self._winner()
        undecided = winner is None
        if undecided:
            # Town still strictly outnumbers mafia. That side wins.
            winner = "town"
        # Same scoring as a finished game: dead town members share a town
        # win, and everyone who left (this forfeiter included) loses.
        outcome = self._finish(winner)
        if undecided:
            outcome.description = "Town won"
        outcome.summary["reason"] = reason
        return outcome

    async def bot_move(self, request: BotRequest) -> Move:
        source, args = await run_cpu(
            choose_mafia_move, self, request.difficulty, request.seat
        )
        return Move(actor_seat=request.seat, source=source, args=args)

    async def handle_query(self, seat: int, source: str, ctx: GameContext) -> bool:
        if source == "peek":
            role = self.role.get(seat, "unknown")
            instructions = next(
                (r.instructions for r in self.metadata.roles if r.key == role), ""
            )
            sections: list[tuple[str, str]] = []
            if role == "mafia":
                teammates = [
                    self._name(p.seat)
                    for p in self.players
                    if self.role.get(p.seat) == "mafia" and p.seat != seat
                ]
                if teammates:
                    sections.append(("Mafia teammates", ", ".join(teammates)))
            findings = self.investigations.get(seat) or []
            if findings:
                sections.append(("Investigations", "\n".join(findings)))
            view = query_panel(
                ctx,
                title=f"Your role: {role.title()}",
                prefix_emoji=self._ROLE_EMOJI.get(role, "user"),
                body=instructions or None,
                sections=sections or None,
            )
            await ctx.respond_query(view)
            return True
        if source == "night_act":
            view = self._night_views.get(seat)
            if view is None:
                notice = query_panel(
                    ctx,
                    title="No night action",
                    prefix_emoji="hmm",
                    body="You have no night action right now. Villagers can peek their role if DMs are closed.",
                )
                await ctx.respond_query(notice)
                return True
            await ctx.respond_query(view)
            return True
        return await super().handle_query(seat, source, ctx)
