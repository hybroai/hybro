"""``Approval``: the Questions a Step waits on."""

from __future__ import annotations

import secrets
from datetime import datetime

from approval.models import Answer, EndStatus, Question
from approval.protocols import QuestionRepository
from events import Change


class Approval:
    """Owns ``core_questions``.

    ``ask``, ``end`` and ``delete`` are writes inside a commit ``session`` opens;
    ``ask`` and ``end`` write the Question's Event with it. It never decides what
    follows a decision.
    """

    def __init__(self, questions: QuestionRepository) -> None:
        self._questions = questions

    async def ensure_indexes(self) -> None:
        await self._questions.ensure_indexes()

    async def ask(
        self,
        change: Change,
        *,
        session_id: str,
        step_id: str,
        text: str,
        at: datetime,
    ) -> Question:
        """Write the pending Question of a rule that says ask."""
        question = Question(
            question_id=secrets.token_hex(16),
            session_id=session_id,
            step_id=step_id,
            asked_by="rule",
            text=text,
            asked_at=at,
        )
        await self._questions.create(change, question)
        await self._event(change, question)
        return question

    async def end(
        self,
        change: Change,
        *,
        session_id: str,
        step_id: str,
        status: EndStatus,
        answer: Answer | None = None,
        question_id: str | None = None,
    ) -> None:
        """End the Step's pending Question; ``Lost`` when it has none, or when
        ``question_id`` names another."""
        question = await self._questions.end(
            change,
            session_id=session_id,
            step_id=step_id,
            status=status,
            answer=answer,
            question_id=question_id,
        )
        await self._event(change, question)

    async def delete(self, change: Change, session_id: str) -> None:
        await self._questions.delete(change, session_id)

    async def get(self, session_id: str, question_id: str) -> Question | None:
        return await self._questions.get(session_id, question_id)

    async def for_steps(
        self, session_id: str, step_ids: list[str]
    ) -> dict[str, list[Question]]:
        """The Questions of these Steps by step id, oldest first."""
        found: dict[str, list[Question]] = {}
        for question in await self._questions.for_steps(session_id, step_ids):
            found.setdefault(question.step_id, []).append(question)
        return found

    async def oldest_pending(self, session_id: str) -> Question | None:
        return await self._questions.oldest_pending(session_id)

    async def waiting_sessions(self, *, limit: int) -> list[str]:
        """The Sessions of the ``limit`` oldest pending Questions, each once, the
        one that waits longest first."""
        return await self._questions.waiting_sessions(limit=limit)

    @staticmethod
    async def _event(change: Change, question: Question) -> None:
        await change.event(
            record="question",
            record_id=question.question_id,
            state=question.status,
            data={},
            step_id=question.step_id,
            client_request_id=question.step_id,
        )


__all__ = ["Approval"]
