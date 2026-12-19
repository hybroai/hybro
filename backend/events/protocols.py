"""What the other core modules call on the event log."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Protocol

from events.log import Change, Event


class EventWaiter(Protocol):
    closed: bool

    async def wait(self, timeout: float) -> bool: ...


class EventLog(Protocol):
    """One transaction per state change, and the Session's ordered Events."""

    async def commit[T](
        self, session_id: str, write: Callable[[Change], Awaitable[T]]
    ) -> T: ...

    async def read(self, session_id: str, *, after: int, limit: int) -> list[Event]: ...

    async def last_seq(self, session_id: str) -> int: ...

    def waiter(self, session_id: str) -> AbstractAsyncContextManager[EventWaiter]: ...


__all__ = ["EventLog", "EventWaiter"]
