"""What the API Gateway calls on ``session``, and the ports it owns."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol

from common.dto.question import Decision
from common.protocols import PreparedFileStream
from events import Change
from models.session import (
    ClientSessionList,
    SessionClosed,
    SessionDeleted,
    SessionFile,
    SessionListResponse,
    SessionMessageRequest,
    SessionMessageResponse,
    SessionOpened,
    SessionOpenRequest,
    SessionOwnerRecord,
    SessionQuestionAnswer,
    SessionQuestionAnswered,
    SessionStatus,
    SessionSteps,
    SessionStepStatus,
    SessionUsage,
)
from session.models import (
    OpenStep,
    SessionFilter,
    SessionRecord,
    StepRecord,
    StepState,
    StepSummary,
)

# The SSE ``retry`` the stream sends first, in milliseconds.
RETRY_MS = 3000


class CallerCheck(Protocol):
    """Whether the stream's caller is still current; asked at each keep-alive."""

    async def __call__(self) -> bool: ...


class CallDecision(Protocol):
    """What the owner's rules say about one agent call; ``rule_id`` is None when
    no rule matched."""

    @property
    def answer(self) -> Literal["allow", "deny", "ask"]: ...

    @property
    def rule_id(self) -> str | None: ...


class CallRules(Protocol):
    """The owner's check rules, asked once before a Step is stored."""

    async def check_agent_call(self, agent_id: str) -> CallDecision: ...


class AgentCallCounter(Protocol):
    """The totals of an agent's calls."""

    async def increment_agent_call_count(
        self, agent_id: str, *, success: bool
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class ClientFrame:
    """One frame of the stream; ``event`` None is a keep-alive comment."""

    event: str | None
    data: dict[str, Any] | None = None
    id: int | None = None


class SessionEventStream(Protocol):
    client_id: str

    def frames(self) -> AsyncIterator[ClientFrame]: ...

    def close(self) -> None: ...


class SessionAccess(Protocol):
    """The Client API, bound to one client for one request."""

    async def open(self, request: SessionOpenRequest) -> SessionOpened: ...

    async def send(self, request: SessionMessageRequest) -> SessionMessageResponse: ...

    async def add_file(
        self,
        session_id: str,
        *,
        name: str | None,
        mime_type: str | None,
        content: bytes,
    ) -> SessionFile: ...

    async def read_file(
        self, session_id: str, file_id: str, *, chunk_size: int
    ) -> tuple[SessionFile, PreparedFileStream]: ...

    async def list_sessions(self) -> ClientSessionList: ...

    async def check(self, session_id: str) -> SessionStatus: ...

    async def step(self, session_id: str, step_id: str) -> SessionStepStatus: ...

    async def follow(
        self, session_id: str, *, after: int, still_current: CallerCheck
    ) -> SessionEventStream: ...

    async def answer(
        self, session_id: str, question_id: str, answer: SessionQuestionAnswer
    ) -> SessionQuestionAnswered: ...

    async def cancel_step(self, session_id: str, step_id: str) -> SessionStepStatus: ...

    async def close(self, session_id: str) -> SessionClosed: ...

    async def delete(self, session_id: str) -> SessionDeleted: ...


class OwnerSessionAccess(Protocol):
    """The owner's views in the Panel, the answer to a rule's question, and the
    close and delete of any Session."""

    async def list_sessions(
        self,
        *,
        client_ids: list[str] | None,
        agent_ids: list[str] | None,
        rule_id: str | None,
        active_since: datetime | None,
        failed: bool,
        before: str | None,
    ) -> SessionListResponse: ...

    async def usage(self, *, time_zone: str) -> SessionUsage: ...

    async def get_record(self, session_id: str) -> SessionOwnerRecord: ...

    async def get_steps(
        self, session_id: str, *, limit: int | None, since: str | None
    ) -> SessionSteps: ...

    async def answer_question(
        self, session_id: str, question_id: str, answer: Decision
    ) -> SessionQuestionAnswered: ...

    async def close(self, session_id: str) -> SessionClosed: ...

    async def delete(self, session_id: str) -> SessionDeleted: ...


class SessionRepository(Protocol):
    """``core_sessions``; every write is part of a commit."""

    async def ensure_indexes(self) -> None: ...

    async def create(self, change: Change, record: SessionRecord) -> None: ...

    async def touch(
        self,
        change: Change,
        session_id: str,
        *,
        at: datetime,
        require_open: bool = False,
        title: str | None = None,
    ) -> SessionRecord: ...

    async def close(
        self, change: Change, session_id: str, *, at: datetime
    ) -> SessionRecord: ...

    async def delete(self, change: Change, session_id: str) -> None: ...

    async def get(self, session_id: str) -> SessionRecord | None: ...

    async def get_opened(
        self, client_id: str, open_request_id: str
    ) -> SessionRecord | None: ...

    async def newest(
        self,
        where: SessionFilter,
        *,
        limit: int,
        before: tuple[datetime, str] | None = None,
    ) -> list[SessionRecord]: ...

    async def oldest(
        self,
        where: SessionFilter,
        *,
        limit: int,
        after: tuple[datetime, str] | None = None,
    ) -> list[SessionRecord]: ...

    async def by_ids(
        self, session_ids: list[str], where: SessionFilter = ...
    ) -> list[SessionRecord]: ...

    async def count(self, where: SessionFilter) -> int: ...


class StepRepository(Protocol):
    """``core_steps``; every write is part of a commit."""

    async def ensure_indexes(self) -> None: ...

    async def create(self, change: Change, step: StepRecord) -> None: ...

    async def end(
        self,
        change: Change,
        session_id: str,
        step: OpenStep,
        *,
        state: StepState,
        result: str | None,
        reply_files: list[dict[str, Any]],
        error: dict[str, Any] | None,
        at: datetime,
    ) -> StepRecord: ...

    async def start(
        self, change: Change, session_id: str, step_id: str, *, call_id: str
    ) -> StepRecord: ...

    async def pause(
        self, change: Change, session_id: str, step_id: str, *, call_id: str
    ) -> StepRecord: ...

    async def unended(
        self, change: Change, session_id: str, *, step_id: str | None = None
    ) -> list[OpenStep]: ...

    async def delete(self, change: Change, session_id: str) -> None: ...

    async def get(self, session_id: str, step_id: str) -> StepRecord | None: ...

    async def get_for_client(
        self, client_id: str, step_id: str
    ) -> StepRecord | None: ...

    async def page(
        self, session_id: str, *, after_seq: int, limit: int
    ) -> list[StepRecord]: ...

    async def session_ids(
        self, *, agent_ids: list[str] | None, rule_id: str | None
    ) -> frozenset[str] | None: ...

    async def summaries(
        self, session_ids: Sequence[str]
    ) -> dict[str, list[StepSummary]]: ...

    async def newest(self, session_id: str, *, limit: int) -> list[StepRecord]: ...

    async def count(self, session_id: str) -> int: ...


__all__ = [
    "RETRY_MS",
    "AgentCallCounter",
    "CallDecision",
    "CallRules",
    "CallerCheck",
    "ClientFrame",
    "OwnerSessionAccess",
    "SessionAccess",
    "SessionEventStream",
    "SessionRepository",
    "StepRepository",
]
