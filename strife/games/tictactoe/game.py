from __future__ import annotations

from strife.engine import (
    BotRequest,
    BotSpec,
    GameContext,
    GameOutcome,
    Move,
    OptionType,
    PlayerCount,
    PlayerOrder,
    Result,
    SettingOption,
    TurnBasedGame,
    game_metadata_from,
    run_cpu,
)
from strife.games.tictactoe.bot import choose_move
from strife.presentation.components import (
    ActionRow,
    Button,
    ButtonStyle,
    Container,
    LayoutView,
)
from strife.presentation.game_ui import action_status, message_lead
from strife.presentation.style import add_meta


@game_metadata_from(
    key="tictactoe",
    name="Tic-Tac-Toe",
    summary="Classic 3x3. Get three in a row.",
    description="Two players alternate placing X and O on a 3x3 grid; first to align three wins.",
    tags=("classic", "strategy", "2p"),
    author="Strife",
    author_link=None,
    source_link=None,
    how_to_play_link="https://en.wikipedia.org/wiki/Tic-tac-toe",
    time_estimate="2m",
    difficulty=2,
    player_count=PlayerCount(fixed=2),
    player_order=PlayerOrder.RANDOM,
    bots=(
        BotSpec("easy", "Random legal move"),
        BotSpec("medium", "Win/block heuristic"),
        BotSpec("hard", "Optimal minimax (never loses)"),
    ),
    settings=(
        SettingOption(
            key="first_move",
            title="First Move",
            description="Who plays X (moves first)",
            type=OptionType.CHOICE,
            default="random",
            choices=("random", "creator"),
            emoji="first_move",
            choice_emojis=(("random", "restart"), ("creator", "creator")),
        ),
    ),
)
class TicTacToe(TurnBasedGame):
    def __init__(self, players, settings, rng):
        super().__init__(players, settings, rng)
        self.marks: dict[int, str] = {}
        self._opening_seat: int | None = None
        self.reset()

    def reset(self) -> None:
        self.board: list[int | None] = [None] * 9
        self._last_cell: int | None = None
        if self._opening_seat is None:
            self._opening_seat = self._starting_seat()
        first_mover = self._opening_seat
        self.current = first_mover
        other = 1 - first_mover
        self.marks = {first_mover: "x", other: "o"}

    def _idx(self, col: int, row: int) -> int:
        return row * 3 + col

    def _starting_seat(self) -> int:
        mode = self.setting("first_move", "random")
        if mode == "creator":
            creator_id = self.settings.get("creator_id")
            if creator_id is not None:
                for player in self.players:
                    if player.user_id == creator_id:
                        return player.seat
            return 0
        return self.rng.randint(0, 1)

    def _turn_number(self) -> int:
        return sum(1 for v in self.board if v is not None) + 1

    def replay_label(self) -> str | None:
        return f"Move {self._turn_number()}"

    def _action_status(self, ctx: GameContext, seat: int) -> str:
        return action_status(ctx, self.players[seat], prefix_emoji=self.marks[seat])

    def _turn_hint(self, ctx: GameContext) -> str:
        if self._last_cell is None:
            return "Choose an empty square. Three in a row wins."
        position = (
            "top left",
            "top middle",
            "top right",
            "middle left",
            "center",
            "middle right",
            "bottom left",
            "bottom middle",
            "bottom right",
        )[self._last_cell]
        seat = self.board[self._last_cell]
        mark = ctx.emoji.get(self.marks[seat])
        return f"Move {self._turn_number()} · Last: {mark} {position}"

    def _final_status(self, outcome: GameOutcome) -> tuple[str, str]:
        summary = outcome.summary or {}
        reason = summary.get("reason")
        if reason in {"forfeit", "timeout"}:
            description = str(outcome.description or "").strip()
            if description:
                if description[-1] not in ".!?":
                    description += "."
                return description, "error"
            if reason == "timeout":
                return "Timed out.", "error"
            return "Forfeited.", "error"
        winner_seat = summary.get("winner")
        if isinstance(winner_seat, int):
            winner_label = self.players[winner_seat].mention
            return f"{winner_label} won!", "success"
        if all(v is not None for v in self.board):
            return "Draw — the board is full.", "hmm"
        return "Game over.", "error"

    def apply_move(self, move: Move) -> None:
        if not move.source.startswith("tile_") or move.actor_seat is None:
            return
        col, row = int(move.source[5]), int(move.source[6])
        self._last_cell = self._idx(col, row)
        self.board[self._last_cell] = move.actor_seat
        self.current = 1 - move.actor_seat

    def on_timeout(self, move: Move) -> None:
        self.current = 1 - self.current

    async def play(self, ctx: GameContext) -> GameOutcome:
        while True:
            seat = self.current
            empties = {
                f"tile_{c}{r}"
                for r in range(3)
                for c in range(3)
                if self.board[self._idx(c, r)] is None
            }
            move = await self.take_turn(ctx, empties)
            if not move.source.startswith("tile_"):
                continue
            line = self._winning_line(seat)
            if line is not None:
                winner_mention = str(self.players[seat])
                return GameOutcome(
                    results={seat: Result.WIN, 1 - seat: Result.LOSS},
                    summary={"winner": seat, "line": line},
                    description=f"{winner_mention} won",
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
        status, status_emoji = self._final_status(outcome)
        highlight = self._highlight(summary)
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
        interactive = controls and not ctx.is_replay
        view = LayoutView()
        container = Container()
        message_lead(container, lead, emoji=ctx.emoji, prefix_emoji=prefix_emoji)
        if interactive:
            add_meta(container, self._turn_hint(ctx))
        for row in range(3):
            action = ActionRow()
            for col in range(3):
                idx = self._idx(col, row)
                occupant = self.board[idx]
                if occupant is None:
                    action.add_button(
                        Button(
                            source=f"tile_{col}{row}",
                            label="\u200b",
                            style=ButtonStyle.SECONDARY,
                            disabled=not interactive,
                        )
                    )
                else:
                    style = (
                        ButtonStyle.SUCCESS
                        if highlight and idx in highlight
                        else ButtonStyle.PRIMARY
                    )
                    action.add_button(
                        Button(
                            source=f"tile_{col}{row}",
                            label="\u200b",
                            emoji=self.marks[occupant],
                            style=style,
                            disabled=True,
                        )
                    )
            container.add_action_row(action)
        view.add_container(container)
        return view

    def _lines(self) -> list[list[int]]:
        return [
            [0, 1, 2],
            [3, 4, 5],
            [6, 7, 8],
            [0, 3, 6],
            [1, 4, 7],
            [2, 5, 8],
            [0, 4, 8],
            [2, 4, 6],
        ]

    def _completed_lines(
        self, seat: int, board: list[int | None] | None = None
    ) -> list[list[int]]:
        cells = self.board if board is None else board
        return [line for line in self._lines() if all(cells[i] == seat for i in line)]

    def _winning_line(
        self, seat: int, board: list[int | None] | None = None
    ) -> list[int] | None:
        found = self._completed_lines(seat, board)
        return found[0] if found else None

    def _highlight(self, summary: dict) -> list[int] | None:
        stored = summary.get("line")
        winner = summary.get("winner")
        if not isinstance(winner, int) or not isinstance(stored, list):
            return None
        cells = [idx for line in self._completed_lines(winner) for idx in line]
        if not cells:
            return list(stored)
        return list(dict.fromkeys(cells))

    async def bot_move(self, request: BotRequest) -> Move:
        col, row = await run_cpu(choose_move, self, request.difficulty, request.seat)
        return Move(actor_seat=request.seat, source=f"tile_{col}{row}", args={})
