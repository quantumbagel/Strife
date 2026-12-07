from __future__ import annotations

from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol

from strife.engine.players import Move
from strife.engine.requests import SeatPrompt, TimeoutConsequence
from strife.presentation.components import LayoutView
from strife.presentation.emoji import EmojiResolver


@asynccontextmanager
async def noop_turn_deadline(seconds: float | None = None):
    yield


class GameContext(Protocol):
    emoji: EmojiResolver

    @property
    def started_at(self) -> datetime | None: ...

    @property
    def is_replay(self) -> bool: ...

    @property
    def turn_timeout_seconds(self) -> float | None:
        """Host's configured per-turn budget; None when the host has no clock."""
        ...

    def turn_deadline(
        self, seconds: float | None = None
    ) -> AbstractAsyncContextManager[None]:
        """Bound inner ``request_input(s)`` to one clock. ``seconds=None`` is the host turn timeout."""
        ...

    def paused_seconds(self, start: datetime, end: datetime) -> float:
        """Seconds of ``[start, end]`` the host had the match's clocks paused.

        Counts the ``outage`` rows logged before the move ``request_input(s)``
        last returned, so live play, catch-up and replay agree. Compare with
        ``Move.created_at`` stamps; naive datetimes are UTC.
        """
        ...

    def is_bot(self, seat: int) -> bool: ...

    async def update(self, view: LayoutView) -> None: ...

    async def request_input(
        self,
        view: LayoutView,
        *,
        actor: int,
        sources: set[str] | None = None,
        description: str | None = None,
        timeout_seconds: float | None = None,
        timeout_consequence: TimeoutConsequence | None = None,
        conceal_actors: bool = False,
    ) -> Move:
        """Wait for one seat.

        Hide which seats are being waited on from other players: the public
        header shows no names, turn warnings go by DM, and a timeout skips
        the seat's action privately (no strike, no takeover, no public notice).
        """
        ...

    async def request_inputs(
        self,
        view: LayoutView,
        *,
        actors: set[int],
        sources: set[str] | None = None,
        until: Literal["all", "any"] = "all",
        per_seat: Mapping[int, SeatPrompt] | None = None,
        description: str | None = None,
        timeout_seconds: float | None = None,
        timeout_consequence: TimeoutConsequence | None = None,
        conceal_actors: bool = False,
    ) -> dict[int, Move]:
        """Wait for several seats.

        Hide which seats are being waited on from other players: the public
        header shows no names, turn warnings go by DM, and a timeout skips
        the seat's action privately (no strike, no takeover, no public notice).
        """
        ...

    async def send_private(
        self, seat: int, view: LayoutView, *, announce_failure: bool = True
    ) -> None:
        """DM ``seat``. A failed DM posts a thread notice unless ``announce_failure`` is false."""
        ...

    async def record_event(self, source: str, arguments: dict[str, Any]) -> None: ...

    async def respond_query(self, view: LayoutView) -> None: ...


@dataclass
class ReplayFrame:
    index: int
    turn_label: str
    actor_seat: int | None
    view: LayoutView
    takeover_info: dict | None = None
    timestamp: datetime | None = None
