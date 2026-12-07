from __future__ import annotations

from datetime import UTC, datetime

from strife.engine.log import PAUSE_SOURCE, LogEntryKind
from strife.engine.players import Move

# ``PAUSE_SOURCE`` is the system row the host logs when a gateway outage ends:
# the match's clocks were paused from ``args["down"]`` to ``args["up"]``
# (ISO-8601, UTC). The row sits where the outage ended in the log.


def pause_args(down: datetime, up: datetime) -> dict[str, str]:
    return {"down": _utc(down).isoformat(), "up": _utc(up).isoformat()}


def is_pause(move: Move) -> bool:
    return move.kind == LogEntryKind.SYSTEM and move.source == PAUSE_SOURCE


def _utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


class PauseLog:
    """Pauses a context has walked past in the log, in log order.

    Live play, catch-up, replay and ``MockContext`` feed it the same rows at
    the same log positions, so ``seconds`` answers the same everywhere.
    """

    def __init__(self) -> None:
        self._spans: list[tuple[datetime, datetime]] = []

    def note(self, move: Move) -> None:
        if not is_pause(move):
            return
        try:
            down = _utc(datetime.fromisoformat(str(move.args["down"])))
            up = _utc(datetime.fromisoformat(str(move.args["up"])))
        except KeyError, TypeError, ValueError:
            return
        if up > down:
            self._spans.append((down, up))

    def seconds(self, start: datetime, end: datetime) -> float:
        """Paused seconds inside ``[start, end]``. Naive datetimes are UTC."""
        start, end = _utc(start), _utc(end)
        total = 0.0
        for down, up in self._spans:
            overlap = (min(end, up) - max(start, down)).total_seconds()
            if overlap > 0:
                total += overlap
        return total
