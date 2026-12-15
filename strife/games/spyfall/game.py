from __future__ import annotations

from typing import ClassVar

from strife.engine import BotRequest, Interrupt
from strife.engine.context import GameContext
from strife.engine.game import Game
from strife.engine.players import GameOutcome, Move, Result
from strife.engine.workers import run_cpu
from strife.games.spyfall.bot import choose_move
from strife.presentation.components import (
    ActionRow,
    Button,
    ButtonStyle,
    Container,
    LayoutView,
    Select,
    SelectChoice,
)
from strife.presentation.game_ui import game_container, query_panel
from strife.presentation.roster import member_line
from strife.presentation.style import add_body, add_meta, add_section, history_block


class Spyfall(Game):
    LOCATIONS: ClassVar[list[str]] = [
        "Airplane",
        "Bank",
        "Beach",
        "Casino",
        "Cathedral",
        "Circus Tent",
        "Embassy",
        "Hospital",
        "Hotel",
        "Military Base",
        "Movie Studio",
        "Ocean Liner",
        "Passenger Train",
        "Pirate Ship",
        "Polar Station",
        "Police Station",
        "Restaurant",
        "School",
        "Service Station",
        "Space Station",
        "Submarine",
        "Supermarket",
        "Theater",
        "University",
        "Zoo",
    ]

    def __init__(self, players, settings, rng):
        super().__init__(players, settings, rng)
        self.location = self.rng.choice(self.LOCATIONS)
        self.spy = self.rng.randint(0, len(players) - 1)
        self.alive = {p.seat for p in players}
        self.forfeited: set[int] = set()

        # State tracking
        self.accused_player: int | None = None
        self.accuser: int | None = None
        self.votes: dict[int, str] = {}
        self.history: list[str] = []
        self.turn = 1
        self.max_turns = 5
        self._passes: set[int] = set()
        self._accused_seats: set[int] = set()
        self._notice: str | None = None
        self._final_winner: str | None = None

    def active_seats(self) -> set[int]:
        return set(self.alive)

    def _winner_after_removal(self) -> str | None:
        if self.spy not in self.alive:
            return "villagers"
        if not (self.alive - {self.spy}):
            return "spy"
        return None

    def remove_player(self, seat: int) -> None:
        self._drop_seat(seat)

    def _drop_seat(self, seat: int) -> None:
        if seat not in self.alive:
            return
        self.alive.discard(seat)
        self.forfeited.add(seat)
        self._passes.discard(seat)
        # Only the accused leaving cancels a vote. If the accuser leaves, the
        # vote goes on: the accuser has no implicit guilty ballot and votes
        # like everyone else, so a ballot they already cast still stands, and
        # if they leave before voting they are simply no longer a voter.
        if self.accused_player == seat:
            self.accused_player = None
            self.accuser = None
            self.votes = {}
        self.history.append(f"{self._name(seat)} left the game.")

    def _name(self, seat: int) -> str:
        return self.players[seat].mention

    def _discussion_round_done(self) -> bool:
        return self.alive <= self._passes

    def _end_discussion_round(self) -> None:
        self.turn += 1
        self._passes.clear()

    def _discussion_actors(self, ctx: GameContext) -> set[int]:
        """Seats asked in the next discussion window.

        A bot that already passed sits out the rest of the round. In a mixed
        window the host lets a bot answer after a short head start, and bots
        only ever pass again, so keeping them in would close (and re-open) the
        window every few seconds: the round clock could never run out and
        human form picks would be wiped each time. Humans who passed stay in
        so they can still accuse or, as the spy, guess.

        Replays ask for every alive seat: logs from before this rule can hold
        repeat passes by a bot, and a superset matches both kinds of log.
        """
        if ctx.is_replay:
            return set(self.alive)
        return {
            seat
            for seat in self.alive
            if not (seat in self._passes and self.players[seat].is_bot)
        }

    def _private_view(self, ctx: GameContext, seat: int) -> LayoutView:
        if seat == self.spy:
            return query_panel(
                ctx,
                title="You are the spy",
                prefix_emoji="private",
                body="Blend in. You have one guess at the location. A wrong guess loses the game.",
            )
        return query_panel(
            ctx,
            title="You are a villager",
            prefix_emoji="private",
            body=f"Secret location: **{self.location}**\nFind the spy without giving it away.",
        )

    async def play(self, ctx: GameContext) -> GameOutcome:
        # 1. Setup secret PMs
        await ctx.record_event(
            "setup",
            {
                "location": self.location,
                "spy": self.spy,
            },
        )

        for p in self.players:
            await ctx.send_private(p.seat, self._private_view(ctx, p.seat))

        # 2. Main Gameplay Loop
        winner_faction = None
        while winner_faction is None and self.turn <= self.max_turns:
            pending_accusation: tuple[int, int] | None = None
            # One clock for the whole discussion round. Passes, invalid
            # submits and removals re-ask under the same deadline, so the
            # round ends when everyone has passed or time runs out. An
            # accusation vote runs outside it; the round then resumes with a
            # fresh clock.
            async with ctx.turn_deadline():
                while True:
                    # A seat can leave between prompts (a standalone forfeit
                    # row), not only as an answer to one.
                    winner_faction = self._winner_after_removal()
                    if winner_faction is not None:
                        break
                    if self._discussion_round_done():
                        # The last seat yet to pass left the game.
                        self._end_discussion_round()
                        break
                    view = self._discussion_view(ctx)
                    actors = self._discussion_actors(ctx)
                    moves = await ctx.request_inputs(
                        view,
                        actors=actors,
                        sources={"accuse", "guess_location", "pass"},
                        until="any",
                    )
                    if not moves:
                        self._end_discussion_round()
                        break
                    actor_seat, move = next(iter(moves.items()))

                    if move.interrupt is Interrupt.FORFEIT:
                        continue

                    if move.source == "pass":
                        self._passes.add(actor_seat)
                        if self._discussion_round_done():
                            self._end_discussion_round()
                            break
                        continue

                    elif move.source == "guess_location":
                        if actor_seat != self.spy:
                            self._notice = "Only the spy can guess the location."
                            continue

                        guess = move.args.get("location")
                        if not guess:
                            self._notice = "Choose a location first."
                            continue
                        guess = str(guess)
                        if guess == self.location:
                            winner_faction = "spy"
                            self.history.append(
                                f"Spy guessed the location correctly: {guess}!"
                            )
                        else:
                            winner_faction = "villagers"
                            self.history.append(
                                f"Spy guessed the wrong location: {guess}! The location was {self.location}."
                            )

                        await ctx.record_event(
                            "spy_guess",
                            {
                                "spy": actor_seat,
                                "location": guess,
                                "correct": (guess == self.location),
                                "history": list(self.history),
                            },
                        )
                        break

                    elif move.source == "accuse":
                        if actor_seat in self._accused_seats:
                            self._notice = (
                                "You can only accuse one player per game. "
                                "You have already made an accusation."
                            )
                            continue
                        raw_target = move.args.get("target")
                        try:
                            target = int(raw_target) if raw_target is not None else None
                        except TypeError, ValueError:
                            target = None
                        if target is None:
                            self._notice = "Choose a player to accuse first."
                            continue
                        if target == actor_seat:
                            self._notice = "You cannot accuse yourself."
                            continue
                        if target not in self.alive:
                            self._notice = "That player is no longer in the game."
                            continue

                        self.accused_player = target
                        self.accuser = actor_seat
                        self.votes = {}
                        self._accused_seats.add(actor_seat)

                        await ctx.record_event(
                            "accusation_start",
                            {
                                "accuser": actor_seat,
                                "accused": target,
                            },
                        )
                        pending_accusation = (actor_seat, target)
                        break

            if not self.alive or winner_faction is not None:
                break
            if pending_accusation is None:
                continue

            actor_seat, target = pending_accusation
            vote_moves: dict[int, Move] = {}
            # The accused can leave before the vote opens (their removal is
            # applied at accusation_start). Then there is nothing to vote on.
            if self.accused_player is not None:
                voting_view = self._voting_view(ctx)
                # Wait for all other alive players to vote
                voters = set(self.alive) - {target}

                vote_moves = await ctx.request_inputs(
                    voting_view,
                    actors=voters,
                    sources={"vote_guilty", "vote_innocent"},
                    until="all",
                )

            winner_faction = self._winner_after_removal()
            if winner_faction is not None:
                break
            if self.accused_player is None:
                # The accused left; the accuser keeps their accusation.
                self._accused_seats.discard(actor_seat)
                await ctx.record_event(
                    "accusation_resolve",
                    {
                        "accused": target,
                        "unanimous": False,
                        "cancelled": True,
                        "votes": {},
                        "history": list(self.history),
                    },
                )
                continue

            guilty_count = 0
            for v_seat, v_move in vote_moves.items():
                # A forfeit or a system timeout is not a ballot.
                if v_move.interrupt is not None:
                    continue
                val = "guilty" if v_move.source == "vote_guilty" else "innocent"
                self.votes[v_seat] = val
                if val == "guilty":
                    guilty_count += 1

            voters = set(self.alive) - {target}
            # A player who voted and then left is no longer in `voters`, but
            # that ballot still stands. Unanimous means every remaining voter
            # voted guilty and nobody, including someone who then left, voted
            # innocent.
            unanimous = voters <= set(self.votes) and guilty_count == len(self.votes)
            if unanimous:
                if target == self.spy:
                    winner_faction = "villagers"
                    self.history.append(
                        f"{self._name(target)} was unanimously accused and was the Spy!"
                    )
                else:
                    winner_faction = "spy"
                    self.history.append(
                        f"{self._name(target)} was unanimously accused but was innocent! The real spy was {self._name(self.spy)}."
                    )

                await ctx.record_event(
                    "accusation_resolve",
                    {
                        "accused": target,
                        "unanimous": True,
                        "votes": dict(self.votes),
                        "history": list(self.history),
                    },
                )
                break
            else:
                self.history.append(
                    f"Accusation of {self._name(target)} failed ({guilty_count}/{len(voters)} guilty votes)."
                )
                await ctx.record_event(
                    "accusation_resolve",
                    {
                        "accused": target,
                        "unanimous": False,
                        "votes": dict(self.votes),
                        "history": list(self.history),
                    },
                )
                self.accused_player = None
                self.accuser = None

        # If turn limit reached without resolution, Spy wins by default
        if winner_faction is None:
            winner_faction = "spy"
            self.history.append(
                f"Timer/turn limit reached! The villagers failed to find the Spy. The Spy was {self._name(self.spy)}."
            )
            await ctx.record_event(
                "limit_reached",
                {
                    "history": list(self.history),
                },
            )

        return self._faction_outcome(winner_faction)

    def _faction_outcome(self, winner_faction: str) -> GameOutcome:
        results = {}
        player_descriptions = {}
        for p in self.players:
            is_spy_player = p.seat == self.spy
            if winner_faction == "spy":
                results[p.seat] = Result.WIN if is_spy_player else Result.LOSS
                player_descriptions[p.seat] = (
                    "Won as Spy!" if is_spy_player else "Lost to the Spy!"
                )
            else:
                results[p.seat] = Result.LOSS if is_spy_player else Result.WIN
                player_descriptions[p.seat] = (
                    "Lost as Spy!" if is_spy_player else "Found the Spy!"
                )

        for seat in self.forfeited:
            results[seat] = Result.LOSS
            player_descriptions[seat] = "Forfeited"

        return GameOutcome(
            results=results,
            summary={
                "winner_faction": winner_faction,
                "spy": self.spy,
                "location": self.location,
                "history": list(self.history),
            },
            description=f"The {winner_faction} won!",
            player_descriptions=player_descriptions,
        )

    def forfeit_end_outcome(
        self, forfeiter_seat: int, reason: str = "forfeit"
    ) -> GameOutcome:
        if len(self.alive) == 1 and forfeiter_seat in self.alive:
            faction = "spy" if forfeiter_seat == self.spy else "villagers"
            return self._faction_outcome(faction)
        self._drop_seat(forfeiter_seat)
        winner = self._winner_after_removal()
        if winner is None:
            # Both sides are still in. Same result as the round limit.
            winner = "spy"
        outcome = self._faction_outcome(winner)
        outcome.summary["reason"] = reason
        return outcome

    def render_replay(
        self, ctx: GameContext, live_view: LayoutView | None
    ) -> LayoutView | None:
        if self._final_winner is not None:
            view = self._result_view(ctx, self._final_winner, self.spy)
            if self.accused_player is not None:
                self._add_voters(view.containers[0])
            return view
        if self.accused_player is not None:
            view = self._voting_view_replay(ctx)
        else:
            view = self._discussion_view_replay(ctx)
        container = view.containers[0]
        add_section(
            container,
            "Revealed",
            (
                f"{ctx.emoji.get('learn', base=True)} **Location:** {self.location}\n"
                f"{ctx.emoji.get('game', base=True)} **Spy:** {self._name(self.spy)}"
            ),
        )
        return view

    def replay_label(self) -> str | None:
        if self.accused_player is not None:
            return "Accusation vote"
        return f"Round {self.turn}"

    def _discussion_view_replay(self, ctx: GameContext) -> LayoutView:
        container = game_container(
            ctx,
            lead=f"Round {self.turn} of {self.max_turns} · Discussion",
            prefix_emoji="timer",
        )

        roster_lines = [
            member_line(
                ctx.emoji,
                user_id=p.user_id,
                display_name=p.display_name,
                is_bot=p.is_bot,
            )
            for p in self.players
            if p.seat in self.alive
        ]
        add_section(container, "Players", " · ".join(roster_lines) or "_None_")
        add_section(container, "Locations", " · ".join(self.LOCATIONS))
        block = history_block(self.history, ctx.emoji, limit=5)
        if block:
            add_body(container, block)
        return LayoutView().add_container(container)

    def _discussion_view(self, ctx: GameContext) -> LayoutView:
        view = self._discussion_view_replay(ctx)
        container = view.containers[0]
        add_body(
            container,
            "Ask questions. Select another player and press **Accuse**, or **Pass** for now.\n"
            "Only the spy can choose a location and press **Guess Location**.",
        )
        add_meta(
            container,
            f"One accusation each per game · {len(self._passes)}/{len(self.alive)} passed · "
            "The round ends when all pass or time runs out.",
        )
        if self._notice:
            add_body(container, self._notice)
            self._notice = None
        other_choices = [
            SelectChoice(label=p.display_name, value=str(p.seat))
            for p in self.players
            if p.seat in self.alive
        ]
        if not other_choices:
            other_choices = [SelectChoice(label="No one to accuse", value="_")]
        row1 = ActionRow()
        row1.add_select(
            Select(
                source="target",
                placeholder="Choose a Player to Accuse",
                choices=other_choices,
                form=True,
            )
        )
        container.add_action_row(row1)

        loc_choices = [SelectChoice(label=loc, value=loc) for loc in self.LOCATIONS]
        row2 = ActionRow()
        row2.add_select(
            Select(
                source="location",
                placeholder="Choose a Location (Spy Only)",
                choices=loc_choices,
                form=True,
            )
        )
        container.add_action_row(row2)

        row3 = ActionRow()
        row3.add_button(
            Button(
                source="accuse",
                label="Accuse",
                style=ButtonStyle.DANGER,
            )
        )
        row3.add_button(
            Button(
                source="guess_location",
                label="Guess Location",
                style=ButtonStyle.SUCCESS,
            )
        )
        row3.add_button(
            Button(
                source="pass",
                label="Pass",
                style=ButtonStyle.SECONDARY,
            )
        )
        row3.add_button(
            Button(
                source="peek",
                label="Peek Role",
                emoji="peek",
                style=ButtonStyle.SECONDARY,
                query=True,
            )
        )
        container.add_action_row(row3)
        return view

    def _add_voters(self, container: Container) -> None:
        voters = []
        for p in self.players:
            if p.seat == self.accused_player or p.seat not in self.alive:
                continue
            vote = self.votes.get(p.seat)
            voters.append(f"{p.mention}: **{vote.title()}**" if vote else p.mention)
        add_section(container, "Voters", "\n".join(voters) or "_None_")

    def _voting_view_replay(self, ctx: GameContext) -> LayoutView:
        container = game_container(
            ctx,
            lead=f"Round {self.turn} of {self.max_turns} · Accusation Vote",
            prefix_emoji="ban",
        )
        add_body(container, f"Is {self._name(self.accused_player)} the spy?")
        self._add_voters(container)
        return LayoutView().add_container(container)

    def _voting_view(self, ctx: GameContext) -> LayoutView:
        view = self._voting_view_replay(ctx)
        container = view.containers[0]
        add_body(
            container,
            "The accuser votes too. The accused sits out.\n"
            "Only a unanimous **Guilty** vote convicts.",
        )
        row = ActionRow()
        row.add_button(
            Button(
                source="vote_guilty",
                label="Guilty",
                style=ButtonStyle.DANGER,
            )
        )
        row.add_button(
            Button(
                source="vote_innocent",
                label="Innocent",
                style=ButtonStyle.SUCCESS,
            )
        )
        row.add_button(
            Button(
                source="peek",
                label="Peek Role",
                emoji="peek",
                style=ButtonStyle.SECONDARY,
                query=True,
            )
        )
        container.add_action_row(row)
        return view

    async def final_view(
        self, ctx: GameContext, outcome: GameOutcome
    ) -> LayoutView | None:
        summary = outcome.summary or {}
        self._final_winner = summary.get("winner_faction", "villagers")
        return self._result_view(ctx, self._final_winner, summary.get("spy", self.spy))

    def _result_view(self, ctx: GameContext, winner: str, spy: int) -> LayoutView:
        container = game_container(
            ctx, lead=f"The {winner} won!", prefix_emoji="success"
        )
        name = self._name(spy)
        add_body(container, f"The spy was {name}.\nLocation: **{self.location}**")
        # Keep the complete reveal in the event log, but don't repeat it on the card.
        events = self.history[-10:]
        if events:
            events[-1] = (
                events[-1]
                .removesuffix(f" The real spy was {name}.")
                .removesuffix(f" The Spy was {name}.")
                .removesuffix(f" The location was {self.location}.")
            )
        block = history_block(events, ctx.emoji, limit=10)
        if block:
            add_body(container, block)
        return LayoutView().add_container(container)

    async def bot_move(self, request: BotRequest) -> Move:
        return await run_cpu(choose_move, self, request)

    async def handle_query(self, seat: int, source: str, ctx: GameContext) -> bool:
        if source == "peek":
            await ctx.respond_query(self._private_view(ctx, seat))
            return True
        return await super().handle_query(seat, source, ctx)
