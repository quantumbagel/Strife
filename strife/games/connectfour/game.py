from __future__ import annotations

from strife.engine import (
    BotRequest,
    GameContext,
    GameOutcome,
    Move,
    Result,
    TurnBasedGame,
    run_cpu,
)
from strife.games.connectfour.bot import choose_move
from strife.presentation.components import (
    ActionRow,
    Button,
    ButtonStyle,
    Container,
    LayoutView,
)
from strife.presentation.game_ui import action_status, message_lead
from strife.presentation.style import add_body, add_meta


class ConnectFour(TurnBasedGame):
    def __init__(self, players, settings, rng):
        super().__init__(players, settings, rng)
        self._opening_seat = self._starting_seat()
        self.reset()

    def reset(self) -> None:
        self.board: list[int | None] = [None] * 42
        self._last_column: int | None = None
        self.current = self._opening_seat

    def _idx(self, col: int, row: int) -> int:
        return row * 7 + col

    def _starting_seat(self) -> int:
        return self.rng.randint(0, 1)

    def _turn_number(self) -> int:
        return sum(1 for v in self.board if v is not None) + 1

    def replay_label(self) -> str | None:
        return f"Move {self._turn_number()}"

    def _action_status(self, ctx: GameContext, seat: int) -> str:
        return action_status(
            ctx, self.players[seat], prefix_emoji="red" if seat == 0 else "yellow"
        )

    def _final_status(self, winner_seat: int | None) -> tuple[str, str]:
        if winner_seat is not None:
            winner_label = self.players[winner_seat].mention
            return f"{winner_label} won!", "success"
        if all(v is not None for v in self.board):
            return "Draw — the board is full.", "hmm"
        return "Game over.", "error"

    def get_valid_moves(self, board: list[int | None] | None = None) -> list[int]:
        cells = self.board if board is None else board
        return [c for c in range(7) if cells[c] is None]

    def get_next_open_row(
        self, col: int, board: list[int | None] | None = None
    ) -> int | None:
        cells = self.board if board is None else board
        for r in range(5, -1, -1):
            if cells[r * 7 + col] is None:
                return r
        return None

    def _winning_line(
        self, seat: int, board: list[int | None] | None = None
    ) -> list[int] | None:
        cells = self.board if board is None else board
        for r in range(6):
            for c in range(4):
                indices = [r * 7 + c + i for i in range(4)]
                if all(cells[idx] == seat for idx in indices):
                    return indices

        for c in range(7):
            for r in range(3):
                indices = [(r + i) * 7 + c for i in range(4)]
                if all(cells[idx] == seat for idx in indices):
                    return indices

        for r in range(3):
            for c in range(4):
                indices = [(r + i) * 7 + (c + i) for i in range(4)]
                if all(cells[idx] == seat for idx in indices):
                    return indices

        for r in range(3, 6):
            for c in range(4):
                indices = [(r - i) * 7 + (c + i) for i in range(4)]
                if all(cells[idx] == seat for idx in indices):
                    return indices

        return None

    def _check_win_at(self, idx: int, seat: int) -> list[int] | None:
        board = list(self.board)
        board[idx] = seat
        return self._winning_line(seat, board)

    def _check_win_for_player(self, seat: int) -> list[int] | None:
        return self._winning_line(seat)

    def apply_move(self, move: Move) -> None:
        if not move.source.startswith("col_") or move.actor_seat is None:
            return
        col = int(move.source.split("_")[1])
        row = self.get_next_open_row(col)
        if row is not None:
            self.board[row * 7 + col] = move.actor_seat
            self._last_column = col
            self.current = 1 - move.actor_seat

    def on_timeout(self, move: Move) -> None:
        self.current = 1 - self.current

    async def play(self, ctx: GameContext) -> GameOutcome:
        while True:
            seat = self.current
            sources = {f"col_{c}" for c in self.get_valid_moves()}
            move = await self.take_turn(ctx, sources)
            if not move.source.startswith("col_"):
                continue
            line = self._winning_line(seat)
            if line is not None:
                winner_mention = str(self.players[seat])
                return GameOutcome(
                    results={seat: Result.WIN, 1 - seat: Result.LOSS},
                    summary={"winner": seat, "line": line},
                    description=f"{winner_mention} won!",
                    player_descriptions={seat: "Won", 1 - seat: "Lost"},
                )

            if all(v is not None for v in self.board):
                return GameOutcome(
                    results={0: Result.DRAW, 1: Result.DRAW},
                    summary={"winner": None},
                    description="Draw",
                    player_descriptions={0: "Draw", 1: "Draw"},
                )

    async def final_view(
        self, ctx: GameContext, outcome: GameOutcome
    ) -> LayoutView | None:
        summary = outcome.summary or {}
        winner_seat = summary.get("winner")
        line = summary.get("line")
        status, status_emoji = self._final_status(
            winner_seat if isinstance(winner_seat, int) else None
        )
        highlight = line if isinstance(line, list) else None
        if highlight and winner_seat in (0, 1):
            status = (
                f"{ctx.emoji.get('red' if winner_seat == 0 else 'yellow')} {status}"
            )
        elif summary.get("reason") in {"forfeit", "timeout"}:
            if winner_seat in (0, 1):
                status = (
                    f"{self.players[winner_seat].mention} won by {summary['reason']}."
                )
            elif outcome.description:
                status = outcome.description
        return self._board_view(
            ctx,
            lead=status,
            prefix_emoji=status_emoji,
            highlight=highlight,
            controls=False,
        )

    def render(
        self,
        ctx: GameContext,
        *,
        lead: str | None = None,
        prefix_emoji: str | None = None,
    ) -> LayoutView:
        if lead is None:
            lead = self._action_status(ctx, self.current)
        return self._board_view(ctx, lead=lead, prefix_emoji=prefix_emoji)

    def _board_view(
        self,
        ctx: GameContext,
        *,
        lead: str | None = None,
        prefix_emoji: str | None = None,
        highlight: list[int] | None = None,
        controls: bool = True,
    ) -> LayoutView:
        view = LayoutView()
        container = Container()
        message_lead(container, lead, emoji=ctx.emoji, prefix_emoji=prefix_emoji)

        interactive = controls and not ctx.is_replay
        if interactive:
            hint = (
                "Choose a column to drop your disc."
                if self._last_column is None
                else f"Move {self._turn_number()} · Last drop: column {self._last_column + 1}"
            )
            add_meta(container, hint)
            # The buttons span two rows; map them to the seven columns explicitly.
            add_body(container, "1️⃣ 2️⃣ 3️⃣ 4️⃣ 5️⃣ 6️⃣ 7️⃣")

        discs = {
            0: ctx.emoji.get("red"),
            1: ctx.emoji.get("yellow"),
            None: ctx.emoji.get("empty"),
        }
        cells = [discs[seat] for seat in self.board]
        # Replace, never prepend: every row must remain exactly seven cells wide.
        for idx in highlight or ():
            if 0 <= idx < len(cells) and self.board[idx] is not None:
                cells[idx] = ctx.emoji.get("success", base=True)
        add_body(
            container,
            "\n".join(" ".join(cells[start : start + 7]) for start in range(0, 42, 7)),
        )

        if interactive:
            valid_cols = self.get_valid_moves()
            for columns in (range(4), range(4, 7)):
                row = ActionRow()
                for col in columns:
                    row.add_button(
                        Button(
                            source=f"col_{col}",
                            label=str(col + 1),
                            style=ButtonStyle.SECONDARY,
                            disabled=col not in valid_cols,
                        )
                    )
                container.add_action_row(row)

        view.add_container(container)
        return view

    async def bot_move(self, request: BotRequest) -> Move:
        col = await run_cpu(choose_move, self, request.difficulty, request.seat)
        return Move(actor_seat=request.seat, source=f"col_{col}", args={})
