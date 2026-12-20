"""What ``execution`` calls, and what it offers the other core modules."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from events import Change
from execution.models import AgentCall, CallOutcome


class CallEnded(Protocol):
    """Told the outcome of each call ``Execution.start`` ran to its end."""

    async def call_ended(self, call: AgentCall, outcome: CallOutcome) -> None: ...


class AgentCallRepository(Protocol):
    """``core_agent_calls``; every write is part of a commit."""

    async def ensure_indexes(self) -> None: ...

    async def create(self, change: Change, call: AgentCall) -> None: ...

    async def end(self, change: Change, call_id: str, outcome: CallOutcome) -> None: ...

    async def delete(self, change: Change, session_id: str) -> None: ...

    async def times(
        self, call_ids: list[str]
    ) -> dict[str, tuple[datetime | None, datetime | None]]: ...

    async def unended(self, *, after: str, limit: int) -> list[AgentCall]: ...


__all__ = ["AgentCallRepository", "CallEnded"]
