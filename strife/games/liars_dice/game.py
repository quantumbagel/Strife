from __future__ import annotations

from strife.engine import BotRequest, Interrupt
from strife.engine.context import GameContext
from strife.engine.game import Game
from strife.engine.players import GameOutcome, Move, Result, select_value
from strife.engine.workers import run_cpu
from strife.games.liars_dice.bot import choose_move
from strife.presentation.components import (
    ActionRow,
    Button,
    ButtonStyle,
    Container,
    LayoutView,
    Select,
    SelectChoice,
    walk_interactive,
)
from strife.presentation.game_ui import message_lead, query_panel
from strife.presentation.roster import member_line
from strife.presentation.style import (
    add_body,
    add_divider,
    add_meta,
    add_section,
    history_block,
)

# Discord caps a string select at 25 options.
_MAX_SELECT_OPTIONS = 25
_PAGE_PREFIX = "page:"
_FACE_NAMES = ("one", "two", "three", "four", "five", "six")


def _bid_text(quantity: int, face: int) -> str:
    name = _FACE_NAMES[face - 1]
    if quantity != 1:
        name += "es" if face == 6 else "s"
    return f"{quantity} {name}"


def _dice_text(count: int) -> str:
    return "1 die" if count == 1 else f"{count} dice"


class LiarsDice(Game):
    def __init__(self, players, settings, rng):
        super().__init__(players, settings, rng)
        # Starting dice count for each player
        start_dice = settings.get("dice_count", 5)
        self.dice_counts: dict[int, int] = {p.seat: start_dice for p in players}
        self.hands: dict[int, list[int]] = {}
        self.current_bid: tuple[int, int] | None = None
        self.last_bidder: int | None = None
        self.current = self.rng.randint(0, len(players) - 1)
        self.alive: set[int] = {p.seat for p in players}
        self.history: list[str] = []
        self._notice: str | None = None
        self.last_reveal: dict | None = None
        # The bid the acting seat is building. Starts at the minimum legal
        # raise each turn and changes only through logged ``quantity``/``value``
        # moves, so replays rebuild the same picks.
        self._draft_quantity: int | None = None
        self._draft_value: int | None = None
        self._quantity_page = 0

    def active_seats(self) -> set[int]:
        return set(self.alive)

    def _total_alive_dice(self) -> int:
        return sum(self.dice_counts[s] for s in self.alive)

    def _dice_in_play(self) -> int:
        """Dice a bid can count this round: every hand rolled, leavers included.

        Matches ``_count_matching_dice``. Before the first roll there are no
        hands yet, so it is the alive total.
        """
        if self.hands:
            return sum(len(hand) for hand in self.hands.values())
        return self._total_alive_dice()

    def _legal_face_values(self) -> list[int]:
        val_start = 1 if not self.settings.get("wild_ones", True) else 2
        return list(range(val_start, 7))

    def _is_max_bid(self) -> bool:
        if self.current_bid is None:
            return False
        total_dice = self._dice_in_play()
        curr_q, curr_v = self.current_bid
        return curr_q >= total_dice and curr_v == 6

    def _is_legal_bid(self, quantity: int, value: int) -> bool:
        if not 1 <= quantity <= self._dice_in_play():
            return False
        if value not in self._legal_face_values():
            return False
        if self.current_bid is None:
            return True
        curr_q, curr_v = self.current_bid
        return quantity > curr_q or (quantity == curr_q and value > curr_v)

    def _bid_quantities(self) -> list[int]:
        """Every quantity that is a legal raise with at least one face."""
        faces = self._legal_face_values()
        return [
            quantity
            for quantity in range(1, self._dice_in_play() + 1)
            if any(self._is_legal_bid(quantity, face) for face in faces)
        ]

    def _bid_values(self, quantity: int | None = None) -> list[int]:
        """Faces that make a legal raise at ``quantity`` (any quantity if None)."""
        quantities = (
            [quantity]
            if quantity is not None
            else list(range(1, self._dice_in_play() + 1))
        )
        return [
            face
            for face in self._legal_face_values()
            if any(self._is_legal_bid(qty, face) for qty in quantities)
        ]

    def _quantity_pages(self) -> list[list[int]]:
        """Legal quantities split so each page fits one select with paging rows."""
        quantities = self._bid_quantities()
        if len(quantities) <= _MAX_SELECT_OPTIONS:
            return [quantities]
        size = _MAX_SELECT_OPTIONS - 2
        return [quantities[i : i + size] for i in range(0, len(quantities), size)]

    def _reset_draft(self) -> None:
        """Start the turn on the minimum legal raise (nothing at the max bid)."""
        self._draft_quantity = None
        self._draft_value = None
        self._quantity_page = 0
        quantities = self._bid_quantities()
        if quantities:
            self._draft_quantity = quantities[0]
            self._draft_value = self._bid_values(quantities[0])[0]

    def _draft_is_legal(self) -> bool:
        return (
            self._draft_quantity is not None
            and self._draft_value is not None
            and self._is_legal_bid(self._draft_quantity, self._draft_value)
        )

    def _apply_pick(self, move: Move) -> None:
        """Store a quantity/face pick (or turn a quantity page). Notice if stale."""
        raw = select_value(move, move.source)
        if move.source == "quantity" and str(raw).startswith(_PAGE_PREFIX):
            try:
                page = int(str(raw)[len(_PAGE_PREFIX) :])
            except ValueError:
                page = -1
            if 0 <= page < len(self._quantity_pages()):
                self._quantity_page = page
            else:
                self._notice = "Choose a quantity from the list."
            return
        try:
            pick = int(raw)
        except TypeError, ValueError:
            self._notice = "Choose both quantity and value."
            return
        if move.source == "quantity":
            if pick not in self._bid_quantities():
                self._notice = "That quantity is not a legal raise."
                return
            self._draft_quantity = pick
            if self._draft_value not in self._bid_values(pick):
                # e.g. a 2 picked at a higher quantity, then back to the same
                # quantity: Submit stays off until a face that beats it is picked.
                self._draft_value = None
        else:
            if pick not in self._bid_values(self._draft_quantity):
                self._notice = "That die value is not a legal raise."
                return
            self._draft_value = pick

    def _validate_bid(self, quantity: int, value: int) -> tuple[bool, str | None]:
        total_dice = self._dice_in_play()
        legal_faces = self._legal_face_values()
        if quantity < 1 or quantity > total_dice:
            return False, f"Quantity must be between 1 and {total_dice}."
        if value not in legal_faces:
            return (
                False,
                f"Die value must be one of: {', '.join(map(str, legal_faces))}.",
            )
        if self.current_bid is not None:
            curr_q, curr_v = self.current_bid
            if quantity < curr_q or (quantity == curr_q and value <= curr_v):
                return False, "Bid must be higher than the current bid."
        return True, None

    def _count_matching_dice(self, bid_v: int) -> int:
        """Dice rolled this round, including a player who has since left.

        The bid was about the table as rolled. Leaving removes someone from
        later rounds; it does not take their dice out of this one.
        """
        wilds = self.settings.get("wild_ones", True)
        return sum(
            hand.count(bid_v) + (hand.count(1) if wilds and bid_v != 1 else 0)
            for hand in self.hands.values()
        )

    def _next_player(self, current: int) -> int:
        if not self.alive:
            return current
        n = len(self.players)
        seat = (current + 1) % n
        while seat not in self.alive:
            seat = (seat + 1) % n
        return seat

    def _can_challenge(self) -> bool:
        return (
            self.current_bid is not None
            and self.last_bidder is not None
            and self.last_bidder in self.alive
        )

    def _bidder_has_left(self) -> bool:
        return self.last_bidder is not None and self.last_bidder not in self.alive

    def _void_bid_round(self) -> None:
        """The bidder left, so this bid is not resolved and the dice are re-rolled."""
        if self.last_bidder is not None and self.alive:
            self.current = self._next_player(self.last_bidder)

    def _minimum_opening_bid(self) -> tuple[int, int]:
        return (1, self._legal_face_values()[0])

    def remove_player(self, seat: int) -> None:
        if seat not in self.alive:
            return
        self.alive.discard(seat)
        # This round's roll stays. Leaving drops the player from later rounds.
        self.history.append(f"{self.players[seat].mention} left the game.")

    def forfeit_end_outcome(
        self, forfeiter_seat: int, reason: str = "forfeit"
    ) -> GameOutcome:
        contenders = set(self.alive)
        contenders.discard(forfeiter_seat)
        if len(contenders) <= 1:
            return super().forfeit_end_outcome(forfeiter_seat, reason=reason)
        # Several players are still in. One of them won; the rest lost.
        winner = max(
            contenders,
            key=lambda seat: (self.dice_counts.get(seat, 0), -seat),
        )
        forfeiter_label = "Timed out" if reason == "timeout" else "Forfeited"
        results: dict[int, Result] = {}
        player_descriptions: dict[int, str] = {}
        for player in self.players:
            seat = player.seat
            if seat == winner:
                results[seat] = Result.WIN
                player_descriptions[seat] = "Won the game!"
            elif seat == forfeiter_seat:
                results[seat] = Result.LOSS
                player_descriptions[seat] = forfeiter_label
            elif seat in contenders:
                results[seat] = Result.LOSS
                player_descriptions[seat] = "Lost"
            else:
                results[seat] = Result.LOSS
                player_descriptions[seat] = "Eliminated"
        return GameOutcome(
            results=results,
            summary={"winner": winner, "reason": reason, "forfeiter": forfeiter_seat},
            description=f"{self.players[winner].mention} won.",
            player_descriptions=player_descriptions,
        )

    def _reveal_text(
        self,
        ctx: GameContext,
        *,
        hands: dict[int, list[int]],
        bid: tuple[int, int],
        actual_count: int,
    ) -> str:
        bid_q, bid_v = bid
        result = "Bid too high" if actual_count < bid_q else "Bid held"
        actual = f"{actual_count} {'match' if actual_count == 1 else 'matches'}"
        if self.settings.get("wild_ones", True):
            wilds = sum(hand.count(1) for hand in hands.values())
            actual += f" ({wilds} wild)"
        lines = [
            f"**{result}:** {_bid_text(bid_q, bid_v)} · Actual: {actual}",
            "**All dice revealed**",
        ]
        for seat in sorted(hands):
            lines.append(
                f"{self.players[seat].mention_for(ctx.emoji)}: "
                f"{self._format_hand(ctx, hands[seat])}"
            )
        return "\n".join(lines)

    def _add_last_round(self, container: Container, ctx: GameContext) -> None:
        if not self.last_reveal:
            return
        bid = self.last_reveal["bid"]
        add_divider(container)
        add_section(
            container,
            "Last round",
            self._reveal_text(
                ctx,
                hands=self.last_reveal["hands"],
                bid=(int(bid[0]), int(bid[1])),
                actual_count=int(self.last_reveal["actual_count"]),
            ),
        )

    async def _apply_bid(
        self,
        ctx: GameContext,
        seat: int,
        quantity: int,
        value: int,
    ) -> None:
        self.current_bid = (quantity, value)
        self.last_bidder = seat
        self.current = self._next_player(seat)
        await ctx.record_event(
            "bid",
            {
                "player": seat,
                "quantity": quantity,
                "value": value,
            },
        )

    async def _resolve_challenge(self, ctx: GameContext, challenger: int) -> None:
        if not self._can_challenge():
            return
        assert self.current_bid is not None and self.last_bidder is not None
        bidder = self.last_bidder
        bid_q, bid_v = self.current_bid
        captured_hands = {
            reveal_seat: list(hand) for reveal_seat, hand in sorted(self.hands.items())
        }
        actual_count = self._count_matching_dice(bid_v)
        is_liar = actual_count < bid_q
        loser = bidder if is_liar else challenger
        winner = challenger if is_liar else bidder

        challenger_name = self.players[challenger].mention
        bidder_name = self.players[bidder].mention
        loser_name = self.players[loser].mention
        winner_name = self.players[winner].mention

        self.history.append(
            f"{challenger_name} called liar on {bidder_name}'s bid of "
            f"{bid_q}x{bid_v}. Actual: {actual_count}."
        )

        self.dice_counts[loser] -= 1
        verdict = f"{winner_name} was correct. {loser_name} loses 1 die."
        if self.dice_counts[loser] == 0:
            self.alive.discard(loser)
            self.hands.pop(loser, None)
            verdict += f" {loser_name} is eliminated."
            self.history.append(f"{loser_name} was eliminated.")
        else:
            self.history.append(
                f"{loser_name} lost 1 die (remaining: {self.dice_counts[loser]})."
            )

        self.last_reveal = {
            "verdict": is_liar,
            "hands": captured_hands,
            "bid": (bid_q, bid_v),
            "actual_count": actual_count,
        }

        await ctx.record_event(
            "challenge_resolve",
            {
                "challenger": challenger,
                "bidder": bidder,
                "bid": [bid_q, bid_v],
                "actual_count": actual_count,
                "loser": loser,
                "verdict": verdict,
                "is_liar": is_liar,
                "hands": {seat: list(hand) for seat, hand in captured_hands.items()},
                "history": list(self.history),
            },
        )

        outcome_view = LayoutView()
        outcome_container = Container()
        message_lead(
            outcome_container,
            "Challenge succeeded" if is_liar else "Challenge failed",
            emoji=ctx.emoji,
            prefix_emoji="success" if is_liar else "error",
        )
        loss = "loses 1 die" if self.dice_counts[loser] else "is eliminated"
        add_body(
            outcome_container,
            f"{challenger_name} called liar on {bidder_name}.\n{loser_name} {loss}.",
        )
        add_body(
            outcome_container,
            self._reveal_text(
                ctx,
                hands=captured_hands,
                bid=(bid_q, bid_v),
                actual_count=actual_count,
            ),
        )
        outcome_view.add_container(outcome_container)
        await ctx.update(outcome_view)

        self.current = loser if loser in self.alive else self._next_player(loser)
        self.current_bid = None
        self.last_bidder = None

    async def _timeout_or_pass(
        self, ctx: GameContext, seat: int, timed_out: bool
    ) -> bool:
        """Apply a host-injected timeout/pass. True means the bidding round is over."""
        name = self.players[seat].mention
        reason = "timed out" if timed_out else "auto-passed"
        if self.last_bidder is not None and self.last_bidder not in self.alive:
            self.current = self._next_player(self.last_bidder)
            return True
        if self._can_challenge():
            self.history.append(f"{name} {reason}.")
            await self._resolve_challenge(ctx, challenger=seat)
            return True
        quantity, value = self._minimum_opening_bid()
        self.history.append(f"{name} {reason} and bid {quantity}x{value}.")
        await self._apply_bid(ctx, seat, quantity, value)
        return False

    def _die_emoji(self, ctx: GameContext, val: int) -> str:
        fallback = {1: "⚀", 2: "⚁", 3: "⚂", 4: "⚃", 5: "⚄", 6: "⚅"}.get(val, "?")
        return ctx.emoji.get(f"die_{val}") or fallback

    def _format_hand(self, ctx: GameContext, hand: list[int]) -> str:
        values = sorted(hand)
        faces = [self._die_emoji(ctx, v) for v in values]
        roll = " ".join(faces)
        # Discord displays fallback die glyphs at text size, too small to count pips.
        if any(face in "⚀⚁⚂⚃⚄⚅" for face in faces):
            return f"`{' '.join(map(str, values))}`  {roll}"
        return roll

    def _wild_rule(self) -> str:
        if self.settings.get("wild_ones", True):
            return "1s are wild · Bid on faces 2–6"
        return "No wilds · Bid on faces 1–6"

    def _private_view(self, ctx: GameContext, seat: int) -> LayoutView:
        hand = self.hands.get(seat)
        return query_panel(
            ctx,
            title="Your dice",
            prefix_emoji="game",
            body=(
                f"Your rolled hand: {self._format_hand(ctx, hand)}\n-# {self._wild_rule()}"
                if hand
                else "You have no dice left in this round."
            ),
        )

    def _action_status(self, ctx: GameContext, seat: int) -> str:
        name = self.players[seat].mention_for(ctx.emoji)
        if self._is_max_bid():
            return f"{name} to act · Call Liar!"
        if self._can_challenge():
            return f"{name} to bid or call liar"
        return f"{name} to bid first"

    async def play(self, ctx: GameContext) -> GameOutcome:
        while len(self.alive) > 1:
            # 1. Roll dice for all alive players
            self.hands = {
                seat: sorted(
                    self.rng.randint(1, 6) for _ in range(self.dice_counts[seat])
                )
                for seat in self.alive
            }

            await ctx.record_event(
                "round_start",
                {
                    "hands": {seat: list(hand) for seat, hand in self.hands.items()},
                    "dice_counts": {
                        seat: self.dice_counts[seat] for seat in self.alive
                    },
                },
            )

            # Send private hands
            for seat in self.alive:
                await ctx.send_private(seat, self._private_view(ctx, seat))

            self.current_bid = None
            self.last_bidder = None
            if self.current not in self.alive:
                self.current = self._next_player(self.current)

            # 2. Bidding loop
            while True:
                if len(self.alive) <= 1:
                    break
                if self.last_bidder is not None and self.last_bidder not in self.alive:
                    self.current = self._next_player(self.last_bidder)
                    break
                if self.current not in self.alive:
                    self.current = self._next_player(self.current)
                    continue

                seat = self.current
                round_over = False
                self._reset_draft()
                async with ctx.turn_deadline():
                    while True:
                        view = self._round_view(ctx)
                        self._notice = None

                        sources = {"bid", "challenge", "quantity", "value"}
                        move = await ctx.request_input(
                            view, actor=seat, sources=sources
                        )

                        if move.interrupt is Interrupt.FORFEIT:
                            forfeiter = (
                                move.actor_seat if move.actor_seat is not None else seat
                            )
                            was_last_bidder = self.last_bidder == forfeiter
                            if len(self.alive) <= 1:
                                round_over = True
                            elif was_last_bidder or (
                                self.last_bidder is not None
                                and self.last_bidder not in self.alive
                            ):
                                self.current = self._next_player(forfeiter)
                                round_over = True
                            elif seat not in self.alive:
                                self.current = self._next_player(forfeiter)
                            break

                        if move.interrupt is Interrupt.TIMEOUT or move.source == "pass":
                            if await self._timeout_or_pass(
                                ctx, seat, timed_out=move.interrupt is Interrupt.TIMEOUT
                            ):
                                round_over = True
                            break

                        if move.source == "challenge":
                            if not self._can_challenge():
                                # Re-asking leaves Call Liar enabled and a bot
                                # in this seat challenges on every prompt.
                                if self._bidder_has_left():
                                    self._void_bid_round()
                                    round_over = True
                                    break
                                continue
                            await self._resolve_challenge(ctx, challenger=seat)
                            round_over = True
                            break

                        elif move.source in ("quantity", "value"):
                            # A menu pick: remember it and redraw the menus.
                            # Only Submit or Call Liar act on the bid itself.
                            if self._is_max_bid():
                                self._notice = (
                                    "The bid is already at the maximum. Call Liar!"
                                )
                                continue
                            self._apply_pick(move)
                            continue

                        elif move.source == "bid":
                            if self._bidder_has_left():
                                self._void_bid_round()
                                round_over = True
                                break
                            if self._is_max_bid():
                                self._notice = (
                                    "The bid is already at the maximum. Call Liar!"
                                )
                                continue

                            # Submit carries the picked bid as its payload, so
                            # the logged move names the bid (as bots' moves do).
                            quantity = move.args.get("quantity")
                            value = move.args.get("value")
                            if quantity is None or value is None:
                                self._notice = "Choose both quantity and value."
                                continue
                            try:
                                quantity = int(quantity)
                                value = int(value)
                            except TypeError, ValueError:
                                self._notice = "Choose both quantity and value."
                                continue

                            is_valid, reason = self._validate_bid(quantity, value)
                            if not is_valid:
                                self._notice = (
                                    reason
                                    or "That bid is not higher than the current bid."
                                )
                                continue

                            await self._apply_bid(ctx, seat, quantity, value)
                            break
                if round_over:
                    break

        # Match over. The last two can both go inside play() (one loses their
        # last die, the other leaves at challenge_resolve); nobody wins that.
        if not self.alive:
            return GameOutcome(
                results={p.seat: Result.LOSS for p in self.players},
                summary={"winner": None, "history": list(self.history)},
                description="No one remains.",
                player_descriptions={p.seat: "Eliminated" for p in self.players},
            )

        # Game over, final player wins
        final_winner = next(iter(self.alive))
        winner_mention = str(self.players[final_winner])
        results = {
            p.seat: Result.WIN if p.seat == final_winner else Result.LOSS
            for p in self.players
        }
        player_descriptions = {
            p.seat: "Won the game!" if p.seat == final_winner else "Eliminated"
            for p in self.players
        }

        return GameOutcome(
            results=results,
            summary={"winner": final_winner, "history": list(self.history)},
            description=f"{winner_mention} won!",
            player_descriptions=player_descriptions,
        )

    def _roster_lines(self, ctx: GameContext, *, reveal: bool) -> list[str]:
        roster_lines = []
        for p in self.players:
            name = member_line(
                ctx.emoji,
                user_id=p.user_id,
                display_name=p.display_name,
                is_bot=p.is_bot,
                bot_difficulty=p.bot_difficulty,
            )
            if p.seat in self.alive:
                hand = self.hands.get(p.seat)
                if reveal and hand:
                    dice = self._format_hand(ctx, hand)
                else:
                    dice = _dice_text(self.dice_counts[p.seat])
            elif p.seat in self.hands:
                hand = self.hands[p.seat]
                roll = self._format_hand(ctx, hand) if reveal else _dice_text(len(hand))
                dice = f"Left · {roll} in play"
            else:
                dice = "Out"
            roster_lines.append(f"{name} · {dice}")
        return roster_lines

    def _bid_summary(self, ctx: GameContext, quantities: list[int]) -> str:
        lines = []
        if self.current_bid is not None and self.last_bidder is not None:
            bidder = self.players[self.last_bidder].mention_for(ctx.emoji)
            lines.append(
                f"**Current bid:** at least {_bid_text(*self.current_bid)} by {bidder}"
            )
        if self._is_max_bid():
            lines.append("**Max bid** · No higher bid is possible.")
        elif quantities and self._draft_quantity is not None:
            minimum = quantities[0]
            lowest = (minimum, self._bid_values(minimum)[0])
            quantity, face = self._draft_quantity, self._draft_value
            selected = (
                _bid_text(quantity, face)
                if face is not None
                else f"{_dice_text(quantity)} · Choose a higher face"
            )
            if (quantity, face) == lowest:
                lines.append(f"**Selected bid:** {selected} (minimum)")
            else:
                lines.append(
                    f"**Selected bid:** {selected} · Minimum: {_bid_text(*lowest)}"
                )
        return "\n".join(lines)

    def _finished_view(self, ctx: GameContext, winner_seat: int | None) -> LayoutView:
        view = LayoutView()
        container = Container()
        if winner_seat is not None:
            lead = f"{self.players[winner_seat].mention_for(ctx.emoji)} wins the match!"
        else:
            lead = "No one remains"
        message_lead(
            container,
            lead,
            emoji=ctx.emoji,
            prefix_emoji="success" if winner_seat is not None else "error",
        )
        self._add_last_round(container, ctx)
        block = history_block(self.history, ctx.emoji, limit=4)
        if block:
            add_body(container, block)
        view.add_container(container)
        return view

    def render_replay(
        self, ctx: GameContext, live_view: LayoutView | None
    ) -> LayoutView | None:
        # A challenge update is already a public reveal, not another bidding turn.
        if live_view is not None and not walk_interactive(live_view):
            return live_view
        if len(self.alive) <= 1:
            return self._finished_view(ctx, next(iter(self.alive), None))
        return self._round_view(ctx, replay=True)

    def replay_label(self) -> str | None:
        if self.current_bid is not None:
            q, v = self.current_bid
            return f"Bid {q}×{v}"
        return "Bidding"

    def _round_view(
        self,
        ctx: GameContext,
        *,
        lead: str | None = None,
        prefix_emoji: str | None = None,
        replay: bool = False,
    ) -> LayoutView:
        container = Container()
        message_lead(
            container,
            lead or self._action_status(ctx, self.current),
            emoji=ctx.emoji,
            prefix_emoji=prefix_emoji,
        )
        if self._notice:
            add_body(container, f"{ctx.emoji.get('error', base=True)} {self._notice}")
        pages = self._quantity_pages()
        if summary := self._bid_summary(ctx, pages[0]):
            add_body(container, summary)
        add_meta(
            container,
            f"{_dice_text(self._dice_in_play())} in play · {self._wild_rule()}",
        )
        if not replay:
            self._add_bid_controls(container, pages)
        add_divider(container)
        add_section(
            container,
            "Revealed hands" if replay else "Players",
            "\n".join(self._roster_lines(ctx, reveal=replay)),
        )
        # Replay already has a separate reveal frame for the previous round.
        if not replay:
            if self.history:
                add_meta(container, f"Latest: {self.history[-1]}")
            self._add_last_round(container, ctx)
        return LayoutView().add_container(container)

    def _add_bid_controls(self, container: Container, pages: list[list[int]]) -> None:
        at_max_bid = self._is_max_bid()
        # Picks are real moves: each one redraws the board, so the face menu
        # only offers faces that beat the current bid at the picked quantity.
        page = max(0, min(self._quantity_page, len(pages) - 1))
        quantity_choices = self._quantity_choices(pages, page)
        # Unicode dice (⚀–⚅) are text symbols, not valid Discord option emoji.
        value_choices = [
            SelectChoice(
                label=f"Face: {v}",
                value=str(v),
                default=v == self._draft_value,
            )
            for v in self._bid_values(self._draft_quantity)
        ]

        if quantity_choices:
            placeholder = "Choose quantity"
            if len(pages) > 1:
                current_range = f"{pages[page][0]}–{pages[page][-1]}"
                placeholder += f" · {current_range}"
                ranges = [f"Quantity menu: {current_range}"]
                ranges.extend(
                    c.label
                    for c in quantity_choices
                    if c.value.startswith(_PAGE_PREFIX)
                )
                add_meta(container, " · ".join(ranges))
            row1 = ActionRow()
            row1.add_select(
                Select(
                    source="quantity",
                    placeholder=placeholder,
                    choices=quantity_choices,
                    disabled=at_max_bid,
                )
            )
            container.add_action_row(row1)

        if value_choices:
            row2 = ActionRow()
            row2.add_select(
                Select(
                    source="value",
                    placeholder="Choose a face",
                    choices=value_choices,
                    disabled=at_max_bid,
                )
            )
            container.add_action_row(row2)

        ready = not at_max_bid and self._draft_is_legal()
        row3 = ActionRow()
        row3.add_button(
            Button(
                source="bid",
                label="Submit Bid",
                style=ButtonStyle.PRIMARY,
                disabled=not ready,
                payload=(
                    {"quantity": self._draft_quantity, "value": self._draft_value}
                    if ready
                    else None
                ),
            )
        )
        row3.add_button(
            Button(
                source="challenge",
                label="Call Liar!",
                style=ButtonStyle.DANGER,
                disabled=not self._can_challenge(),
            )
        )
        row3.add_button(
            Button(
                source="peek",
                label="Peek Dice",
                emoji="peek",
                style=ButtonStyle.SECONDARY,
                query=True,
            )
        )
        container.add_action_row(row3)

    def _quantity_choices(
        self, pages: list[list[int]], page: int
    ) -> list[SelectChoice]:
        """One page of legal quantities, with Lower/Higher rows past 25 options."""
        choices: list[SelectChoice] = []
        if page > 0:
            lower = pages[page - 1]
            choices.append(
                SelectChoice(
                    label=f"Lower: {lower[0]}–{lower[-1]}",
                    value=f"{_PAGE_PREFIX}{page - 1}",
                )
            )
        choices.extend(
            SelectChoice(
                label=f"Quantity: {_dice_text(q)}",
                value=str(q),
                default=q == self._draft_quantity,
            )
            for q in pages[page]
        )
        if page + 1 < len(pages):
            higher = pages[page + 1]
            choices.append(
                SelectChoice(
                    label=f"Higher: {higher[0]}–{higher[-1]}",
                    value=f"{_PAGE_PREFIX}{page + 1}",
                )
            )
        return choices

    async def final_view(
        self, ctx: GameContext, outcome: GameOutcome
    ) -> LayoutView | None:
        summary = outcome.summary or {}
        winner = summary.get("winner")
        return self._finished_view(ctx, winner if isinstance(winner, int) else None)

    async def bot_move(self, request: BotRequest) -> Move:
        return await run_cpu(choose_move, self, request.difficulty, request.seat)

    async def handle_query(self, seat: int, source: str, ctx: GameContext) -> bool:
        if source == "peek":
            await ctx.respond_query(self._private_view(ctx, seat))
            return True
        return await super().handle_query(seat, source, ctx)
