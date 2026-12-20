"""``Approval``: the Questions a Step waits on, and their time limit."""

from __future__ import annotations

import asyncio
import secrets
from datetime import datetime, timedelta

from approval.models import Answer, EndStatus, Question
from approval.protocols import QuestionExpired, QuestionRepository
from common.utils.time import utcnow
from events import Change

PENDING_PAGE = 100
# A timer looks at the clock this often: a machine that slept does not count its
# sleep, and the limit is a time of day.
TIMER_SECONDS = 60.0


class Approval:
    """Owns ``core_questions``.

    ``ask``, ``end`` and ``delete`` are writes inside a commit ``session`` opens;
    ``ask`` and ``end`` write the Question's Event with it. It never decides what
    follows a decision.

    A Question with a limit has one timer task from its commit (``watch``) or
    from the start (``start``), which tells ``QuestionExpired`` at the limit. The
    timer stays when the Question ends before: it then finds nothing to expire.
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
        self._timers: set[asyncio.Task[None]] = set()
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
        question = Question(
            question_id=secrets.token_hex(16),
            session_id=session_id,
            step_id=step_id,
            asked_by="rule",
            text=text,
            asked_at=at,
            expires_at=None if self._deadline is None else at + self._deadline,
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
            self._expire(question, question.expires_at, self._expired)
        )
        self._timers.add(timer)
        timer.add_done_callback(self._timers.discard)

    @staticmethod
    async def _expire(
        question: Question, expires_at: datetime, expired: QuestionExpired
    ) -> None:
        while (left := (expires_at - utcnow()).total_seconds()) > 0:
            await asyncio.sleep(min(left, TIMER_SECONDS))
        await expired.question_expired(question)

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
