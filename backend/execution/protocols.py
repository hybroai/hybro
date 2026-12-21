"""What ``execution`` calls, and what it offers the other core modules."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from a2a_adapter.step_call import CallProgress
from events import Change
from execution.models import AgentCall, CallOutcome


class CallEnded(Protocol):
    """Told the task of each call whose agent names one before its reply, and the
    outcome of each call ``Execution.start`` ran to its end, or to its agent's
    question."""

    async def task_named(self, call: AgentCall, progress: CallProgress) -> bool:
        """Store what the call has reached; False when the write failed and may be
        tried again."""
        ...

    async def call_ended(self, call: AgentCall, outcome: CallOutcome) -> None: ...


class AgentCallRepository(Protocol):
    """``core_agent_calls``; every write is part of a commit."""

    async def ensure_indexes(self) -> None: ...

    async def create(self, change: Change, call: AgentCall) -> None: ...

    async def keep_task(
        self, change: Change, call_id: str, progress: CallProgress
    ) -> None: ...

    async def pause(
        self, change: Change, call_id: str, outcome: CallOutcome
    ) -> None: ...

    async def resume(self, change: Change, call_id: str) -> AgentCall: ...

    async def end(
        self, change: Change, call_id: str, outcome: CallOutcome
    ) -> AgentCall: ...

    async def delete(self, change: Change, session_id: str) -> list[AgentCall]: ...

    async def times(
        self, call_ids: list[str]
    ) -> dict[str, tuple[datetime | None, datetime | None]]: ...

    async def unended(self, *, after: str, limit: int) -> list[AgentCall]: ...


__all__ = ["AgentCallRepository", "CallEnded"]
