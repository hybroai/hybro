"""``Approval``: the Questions a Step waits for, and their time limit."""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Literal

from approval.models import Question
from approval.protocols import QuestionExpired, QuestionRepository
from common.dto.question import AgentQuestion, QuestionAnswer
from common.utils.time import utcnow
from events import Change

PENDING_PAGE = 100
# A timer looks at the clock this often: a machine that slept does not count its
# sleep, and the limit is a time of day.
TIMER_SECONDS = 60.0


class Approval:
    """Owns ``core_questions``.

    ``ask``, ``ask_client``, ``answer``, ``end`` and ``delete`` are writes inside a
    commit ``session`` opens; all but the delete write the Question's Event with it.
    It never decides what follows an answer.

    A Question with a limit has one timer task from its commit (``watch``) or
    from the start (``start``), which tells ``QuestionExpired`` at the limit.
    ``unwatch`` follows a commit that ended the Question before; a timer that stays
    all the same finds nothing to expire.
    """

    def __init__(
        self, questions: QuestionRepository, *, deadline_hours: float | None
    ) -> None:
        """``deadline_hours`` is how long an ask waits; None is no limit."""
        self._questions = questions
        self._deadline = (
            None if deadline_hours is None else timedelta(hours=deadline_hours)
        )
        self._expired: QuestionExpired | None = None
        # Each timer's Session and Step until its limit, then None.
        self._timers: dict[asyncio.Task[None], tuple[str, str] | None] = {}
        self._stopped = False

    def bind(self, expired: QuestionExpired) -> None:
        self._expired = expired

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
        """Write the pending Question of a rule that says ask; ``watch`` follows
        the commit."""
        return await self._create(
            change,
            Question(
                question_id=secrets.token_hex(16),
                session_id=session_id,
                step_id=step_id,
                asked_by="rule",
                text=text,
                asked_at=at,
                expires_at=self._expires_at(at),
            ),
        )

    async def ask_client(
        self,
        change: Change,
        *,
        session_id: str,
        step_id: str,
        question: AgentQuestion,
        at: datetime,
    ) -> Question:
        """Write the pending Question of an agent; ``watch`` follows the commit."""
        return await self._create(
            change,
            Question(
                question_id=secrets.token_hex(16),
                session_id=session_id,
                step_id=step_id,
                asked_by="agent",
                text=question.text,
                asked_at=at,
                expires_at=self._expires_at(at),
                kind=question.kind,
                items=question.items,
                interaction_id=question.interaction_id,
                decision_ids=question.decision_ids,
            ),
        )

    def _expires_at(self, at: datetime) -> datetime | None:
        return None if self._deadline is None else at + self._deadline

    async def _create(self, change: Change, question: Question) -> Question:
        await self._questions.create(change, question)
        await self._event(change, question)
        return question

    async def answer(
        self, change: Change, question: Question, answer: QuestionAnswer
    ) -> None:
        """Keep the answer of the one who may give it; ``Lost`` when the Question
        is no longer pending. Of a sign-in's answer, which may be a password or a
        code, the record keeps only that it was given."""
        ended = await self._questions.end(
            change,
            session_id=question.session_id,
            step_id=question.step_id,
            status="answered",
            question_id=question.question_id,
            answer=None if question.kind == "sign_in" else answer,
            answered_by="owner" if question.asked_by == "rule" else "client",
        )
        await self._event(change, ended)

    async def end(
        self,
        change: Change,
        *,
        session_id: str,
        step_id: str,
        status: Literal["canceled", "expired"],
        question_id: str | None = None,
    ) -> None:
        """End the Step's pending Question with no answer; ``Lost`` when it has
        none, or when ``question_id`` names another."""
        ended = await self._questions.end(
            change,
            session_id=session_id,
            step_id=step_id,
            status=status,
            question_id=question_id,
        )
        await self._event(change, ended)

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

    async def pending_from_agent(
        self, session_id: str, step_ids: list[str]
    ) -> dict[str, Question]:
        """The agent's question each of these Steps waits for, by step id."""
        pending = await self._questions.pending_from_agent(session_id, step_ids)
        return {question.step_id: question for question in pending}

    async def count_from_agent(
        self, change: Change, session_id: str, step_id: str
    ) -> int:
        """How many questions the agent has asked in this Step."""
        return await self._questions.count_from_agent(change, session_id, step_id)

    async def oldest_pending(self, session_id: str) -> Question | None:
        """The check rule's question that waits longest for the owner."""
        return await self._questions.oldest_pending(session_id)

    async def waiting_sessions(
        self, *, limit: int, seen: Sequence[str] = ()
    ) -> list[str]:
        """The Sessions of the ``limit`` check rules' questions that wait longest
        for the owner, each once, the longest wait first, without those in ``seen``."""
        return await self._questions.waiting_sessions(limit=limit, seen=seen)

    # -- the time limit --------------------------------------------------------

    async def start(self) -> None:
        """Watch every pending Question; one past its limit expires now."""
        after = ""
        while True:
            page = await self._questions.expiring(after=after, limit=PENDING_PAGE)
            for question in page:
                self.watch(question)
            if len(page) < PENDING_PAGE:
                return
            after = page[-1].question_id

    def watch(self, question: Question) -> None:
        """Expire a stored Question at its limit."""
        if self._expired is None:
            raise RuntimeError("Approval.watch before bind")
        if question.expires_at is None or self._stopped:
            # After a stop the next start watches it.
            return
        timer = asyncio.create_task(
            self._expire(
                self._expired,
                question.expires_at,
                session_id=question.session_id,
                step_id=question.step_id,
                question_id=question.question_id,
            )
        )
        self._timers[timer] = question.session_id, question.step_id
        timer.add_done_callback(self._timers.pop)

    def unwatch(self, session_id: str, step_id: str | None = None) -> None:
        """Drop the timers of a Step, or of the whole Session, whose Questions a
        commit ended. One at its limit goes on: it may have committed first."""
        for timer, of in self._timers.items():
            if of is not None and of[0] == session_id and step_id in (None, of[1]):
                timer.cancel()

    async def _expire(
        self,
        expired: QuestionExpired,
        expires_at: datetime,
        *,
        session_id: str,
        step_id: str,
        question_id: str,
    ) -> None:
        while (left := (expires_at - utcnow()).total_seconds()) > 0:
            await asyncio.sleep(min(left, TIMER_SECONDS))
        self._timers[asyncio.current_task()] = None  # type: ignore[index]
        await expired.question_expired(
            session_id=session_id, step_id=step_id, question_id=question_id
        )

    async def stop(self) -> None:
        """Cancel the timers, and start no other; the Questions stay pending."""
        self._stopped = True
        timers = list(self._timers)
        for timer in timers:
            timer.cancel()
        await asyncio.gather(*timers, return_exceptions=True)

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
