"""The leader election a background job asks before each cycle."""

from __future__ import annotations

from typing import Protocol


class LeaderGate(Protocol):
    async def try_acquire(self, name: str, ttl_seconds: int) -> bool: ...

    async def release(self, name: str) -> None: ...
