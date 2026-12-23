"""What ``approval`` calls, and the port it owns."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from approval.models import AnsweredBy, EndStatus, Question
from common.dto.question import QuestionAnswer
from events import Change


class QuestionExpired(Protocol):
    """Told that a Question reached its limit. It may have ended before."""

    async def question_expired(
        self, *, session_id: str, step_id: str, question_id: str
    ) -> None: ...


class QuestionRepository(Protocol):
    """``core_questions``; every write is part of a commit."""

    async def ensure_indexes(self) -> None: ...

    async def create(self, change: Change, question: Question) -> None: ...

    async def end(
        self,
        change: Change,
        *,
        session_id: str,
        step_id: str,
        status: EndStatus,
        question_id: str | None,
        answer: QuestionAnswer | None = None,
        answered_by: AnsweredBy | None = None,
    ) -> Question: ...

    async def delete(self, change: Change, session_id: str) -> None: ...

    async def get(self, session_id: str, question_id: str) -> Question | None: ...

    async def for_steps(
        self, session_id: str, step_ids: list[str]
    ) -> list[Question]: ...

    async def pending_from_agent(
        self, session_id: str, step_ids: list[str]
    ) -> list[Question]: ...

    async def count_from_agent(
        self, change: Change, session_id: str, step_id: str
    ) -> int: ...

    async def oldest_pending(self, session_id: str) -> Question | None: ...

    async def waiting_sessions(
        self, *, limit: int, seen: Sequence[str]
    ) -> list[str]: ...

    async def expiring(self, *, after: str, limit: int) -> list[Question]: ...


__all__ = ["QuestionExpired", "QuestionRepository"]
