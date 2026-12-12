from __future__ import annotations

import heapq
import secrets
import time
from typing import Protocol


class PayloadCache(Protocol):
    def put(
        self, value: bytes, *, ttl: float = 604800, resource_id: int | None = None
    ) -> str: ...
    def get(self, token: str) -> bytes | None: ...
    def invalidate(self, resource_id: int) -> None: ...


class InMemoryPayloadCache:
    _DEFAULT_TTL = 604800.0  # 7 days; teardown should invalidate sooner
    _MAX_ENTRIES = 4096

    def __init__(self, *, max_entries: int = _MAX_ENTRIES) -> None:
        self._store: dict[str, tuple[bytes, float, int | None]] = {}
        self._by_resource: dict[int, set[str]] = {}
        self._expiry: list[tuple[float, int, str]] = []
        self._serial = 0
        self._max_entries = max(1, max_entries)

    def put(
        self, value: bytes, *, ttl: float | None = None, resource_id: int | None = None
    ) -> str:
        now = time.monotonic()
        self._expire(now, reserve=1)
        token = secrets.token_urlsafe(16)[:16]
        expires = now + (self._DEFAULT_TTL if ttl is None else ttl)
        self._store[token] = (value, expires, resource_id)
        if resource_id is not None:
            self._by_resource.setdefault(resource_id, set()).add(token)
        self._serial += 1
        heapq.heappush(self._expiry, (expires, self._serial, token))
        return token

    def get(self, token: str) -> bytes | None:
        self._expire(time.monotonic())
        entry = self._store.get(token)
        return None if entry is None else entry[0]

    def invalidate(self, resource_id: int) -> None:
        for token in self._by_resource.pop(resource_id, ()):
            del self._store[token]
        # Lazy deletion keeps teardown proportional to this match, but must
        # not let dead heap nodes grow without bound under high match churn.
        if len(self._expiry) > 2 * len(self._store) + 32:
            self._expiry = [item for item in self._expiry if item[2] in self._store]
            heapq.heapify(self._expiry)

    def _expire(self, now: float, *, reserve: int = 0) -> None:
        # Earliest deadline first, insertion order for ties (including custom TTLs).
        while self._expiry and (
            self._expiry[0][0] < now or len(self._store) + reserve > self._max_entries
        ):
            _, _, token = heapq.heappop(self._expiry)
            entry = self._store.pop(token, None)
            if entry is not None and (rid := entry[2]) is not None:
                tokens = self._by_resource[rid]
                tokens.remove(token)
                if not tokens:
                    del self._by_resource[rid]
