"""``SessionService``: open, send, the reads, the stream, the owner's answer, a
Step's end, cancel, close, delete and the start pass, over ``core_sessions`` and
``core_steps``.

Every state change is one ``EventLog.commit``: one conditional write per
record and one Event per changed record. A request id never runs twice while
its Session exists: the send commit inserts the Step under the unique
``(client_id, step_id)``, and only the commit that inserted it starts its call.
The owner's rules are asked once, before that commit: it stores a running Step
with its call, a denied one, or one that waits with a Question. A Step waits
exactly while its Question is pending. An answer, a cancel, a close, a delete and
a result race for one commit: the first wins, and the others find their condition
``Lost``. A call is stopped only after the commit that ended it.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime
from typing import Any

from pymongo.errors import DuplicateKeyError, PyMongoError

from approval import Approval, Question, call_question, visible_text
from client.models import ClientIdentity
from client.protocols import ClientRegistry
from common.dto.agent import AgentInfo
from common.dto.question import Decision, QuestionAnswer
from common.errors import AppError
from common.observability import events as E
from common.observability import get_logger, log_id
from common.protocols import AgentNetworkTargetResolver
from common.utils.agent_card_skills import agent_card_skills
from events import Change, EventLog, Lost
from execution import (
    AgentCall,
    CallError,
    CallOutcome,
    Execution,
    canceled,
    interrupted,
    message_id,
)
from models.session import (
    RECEIPT_TIP,
    SessionAgent,
    SessionClient,
    SessionClosed,
    SessionClosedEvent,
    SessionDeleted,
    SessionHistoryEntry,
    SessionListResponse,
    SessionMessageRequest,
    SessionMessageResponse,
    SessionOpened,
    SessionOpenRequest,
    SessionOwnerRecord,
    SessionQuestionAnswered,
    SessionReceiptStatus,
    SessionStatus,
    SessionStep,
    SessionStepEnded,
    SessionStepError,
    SessionStepEvent,
    SessionStepItem,
    SessionStepQuestion,
    SessionSteps,
    SessionStepStatus,
    SessionSummary,
    SessionWaitingQuestion,
)
from session.models import SessionRecord, StepRecord, StepState, StepSummary
from session.protocols import (
    CallerCheck,
    CallRules,
    SessionRepository,
    StepRepository,
)
from session.state import Released, released_state, session_state
from session.stream import StepEventStream, StreamSlots

logger = get_logger(__name__)

READ_PAGE = 200
LIST_LIMIT = 100
TITLE_MAX = 120
FINGERPRINT_CONFLICT_ERROR = (
    "The client_request_id was already used for a different request"
)
_RECEIPT_MESSAGES: dict[SessionReceiptStatus, str] = {
    "created": "Created.",
    "accepted": "Received.",
}
# Piece 5 removes the field from the models; until then it is ignored.
AGENT_QUESTIONS = "client"
_STEP_STATES: dict[str, StepState] = {
    "allow": "running",
    "deny": "denied",
    "ask": "waiting_on_owner",
}
_ANSWERS: dict[Decision, str] = {"approve": "Approve", "refuse": "Reject"}
_DENIED = CallError("denied_by_rule", "The owner's check rule denied the agent call.")
_EXPIRED = CallError("question_expired", "The owner did not answer in time.")
_REFUSED = CallError("refused_by_owner", "The owner refused the agent call.")
_STORE_UNAVAILABLE = "The step store is unavailable; retry."
_FILES_UNAVAILABLE = "Files are unavailable in this build."


def _error(code: str, message: str) -> AppError:
    return AppError(message, code=code)


class _AgentRefused(AppError):
    """The lookup refuses a Step to this agent."""


def _ms(at: datetime) -> datetime:
    """``at`` as MongoDB stores it, so an Event's frame equals a later read."""
    return at.replace(microsecond=at.microsecond // 1000 * 1000)


def _title(text: str | None) -> str | None:
    """The owner-facing name: the text on one line, cut to 120 characters."""
    line = " ".join((text or "").split())
    if len(line) <= TITLE_MAX:
        return line or None
    return line[: TITLE_MAX - 1].rstrip() + "…"


def _opening_label(label: str | None, client: ClientIdentity) -> str | None:
    """The label a new Session keeps; required without a client token."""
    label = (label or "").strip() or None
    if label is None and not client.has_token:
        raise _error(
            "invalid_request",
            "client_label is required to open a session without a client token",
        )
    return label


def _fingerprint(request: SessionMessageRequest) -> str:
    fields: dict[str, Any] = {
        "text": request.text,
        "agent_id": request.agent_id,
        "subnet_id": request.subnet_id,
        "skill_id": request.skill_id,
        "time_limit_seconds": request.time_limit_seconds,
        "files": list(request.files or []),
    }
    if request.session_id is not None:
        fields["session_id"] = request.session_id
    canonical = json.dumps(fields, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def time_limit(step_seconds: int | None, owner_seconds: float) -> float:
    """The seconds a Step's call may take: the smaller of the Step's own limit
    and the owner's, and the owner's when the Step has none."""
    if step_seconds is None:
        return owner_seconds
    return min(step_seconds, owner_seconds)


async def _resolve_agent(
    resolver: AgentNetworkTargetResolver, agent_id: str, subnet_id: str | None
) -> AgentInfo:
    try:
        return await resolver.resolve_target(agent_id, subnet_id)
    except AppError as exc:
        if exc.code == "NOT_FOUND":
            entity = exc.details.get("entity_type")
            code = "subnet_not_found" if entity == "AgentGroup" else "agent_not_found"
        elif exc.code == "CONFLICT":
            code = "agent_unavailable"
        elif exc.code == "VALIDATION":
            code = "invalid_request"
        elif exc.code == "FORBIDDEN":
            code = "forbidden"
        else:
            raise
        raise _AgentRefused(exc.message, code=code) from exc


def _skill_name(agent: AgentInfo, skill_id: str | None) -> str | None:
    """The registry card's label of the skill the Step names, or of the first."""
    skills = agent_card_skills(
        agent.raw_card or {},
        agent_id=agent.agent_id,
        registry_name=agent.name,
        registry_description=agent.description,
    ).skills
    if skill_id is None:
        return skills[0].name if skills else None
    return next((s.name for s in skills if s.skill_id == skill_id), None)


def _released(step: StepRecord | StepSummary) -> Released:
    return released_state(step.state, step.error_code, step.rule_id)


def _step_error(step: StepRecord) -> SessionStepError | None:
    if step.error is None or step.state in ("canceled", "denied"):
        # The Step's state and reason say who canceled or denied it.
        return None
    return SessionStepError(
        code=step.error["code"],
        message=step.error.get("message"),
        agent_code=step.error.get("agent_code"),
        agent_message=step.error.get("agent_message"),
    )


def _replied_at(step: StepRecord) -> datetime | None:
    return step.finished_at if step.state == "done" else None


def _open_frame(step: StepRecord, at: datetime) -> dict[str, Any]:
    """The frame of a Step that has not ended, as it reads since ``at``."""
    state, reason = _released(step)
    return SessionStepEvent(
        session_id=step.session_id,
        step_id=step.step_id,
        client_request_id=step.step_id,
        state=state,
        reason=reason,
        at=at,
    ).model_dump(mode="json")


def _ended_frame(step: StepRecord) -> dict[str, Any]:
    state, reason = _released(step)
    return SessionStepEnded(
        session_id=step.session_id,
        step_id=step.step_id,
        client_request_id=step.step_id,
        state=state,
        reason=reason,
        at=step.finished_at,
        text=step.prompt,
        agent_id=step.agent_id,
        agent_name=step.agent_name,
        reply=step.result,
        sent_at=step.sent_at,
        replied_at=_replied_at(step),
        error=_step_error(step),
    ).model_dump(mode="json")


def _agents(steps: Sequence[StepRecord | StepSummary]) -> list[SessionAgent]:
    """The Steps' distinct agents in order of first use."""
    seen: dict[str, SessionAgent] = {}
    for step in steps:
        if step.agent_id not in seen:
            seen[step.agent_id] = SessionAgent(
                agent_id=step.agent_id, name=step.agent_name
            )
    return list(seen.values())


def _paused_agent(steps: Sequence[StepSummary]) -> str | None:
    """The agent of the oldest Step that waits for the owner."""
    return next((s.agent_id for s in steps if s.state == "waiting_on_owner"), None)


def _owner_question(question: Question) -> SessionStepQuestion:
    answer = _ANSWERS[question.answer] if question.answer is not None else None
    return SessionStepQuestion(
        question_id=question.question_id,
        asked_by="system",
        prompt_type="approval",
        asked_at=question.asked_at,
        items=[SessionStepItem(text=question.text)],
        outcome=question.status,
        resolved_at=question.ended_at,
        answers=[SessionStepItem(text=answer)] if answer is not None else [],
        answered_by=question.answered_by,
    )


def _state(
    record: SessionRecord, steps: Sequence[StepRecord | StepSummary]
) -> Released:
    return session_state(record.status, [_released(step) for step in steps])


@asynccontextmanager
async def _reading(session_id: str, read: str) -> AsyncIterator[None]:
    """A failed store read answers 503 ``step_store_unavailable``, logged."""
    try:
        yield
    except PyMongoError as exc:
        logger.emit(
            E.STEP_READ_FAILED, exc=exc, session_id=log_id(session_id), read=read
        )
        raise _error("step_store_unavailable", _STORE_UNAVAILABLE) from None


class SessionService:
    def __init__(
        self,
        *,
        sessions: SessionRepository,
        steps: StepRepository,
        events: EventLog,
        execution: Execution,
        approval: Approval,
        rules: CallRules,
        clients: ClientRegistry,
        time_limit_seconds: float,
        slots: StreamSlots | None = None,
    ) -> None:
        self._sessions = sessions
        self._steps = steps
        self._events = events
        self._execution = execution
        self._approval = approval
        self._rules = rules
        self._clients = clients
        self._time_limit_seconds = time_limit_seconds
        self._slots = slots or StreamSlots()

    # -- the client ----------------------------------------------------------

    async def open(
        self, request: SessionOpenRequest, *, client: ClientIdentity
    ) -> SessionOpened:
        request_id = request.client_request_id
        async with _reading("new", "open"):
            existing = await self._sessions.get_opened(client.client_id, request_id)
        if existing is not None:
            async with _reading(existing.session_id, "open"):
                return await self._opened(existing, request_id)
        label = _opening_label(request.client_label, client)
        session_id = secrets.token_hex(16)

        async def write(change: Change) -> SessionRecord:
            at = _ms(change.at)
            record = SessionRecord(
                session_id=session_id,
                client_id=client.client_id,
                client_label=label,
                title=_title(request.title),
                status="open",
                opened_at=at,
                last_activity_at=at,
                open_request_id=request_id,
            )
            await self._sessions.create(change, record)
            await change.event(
                record="session",
                record_id=session_id,
                state="open",
                data={},
                client_request_id=request_id,
            )
            return record

        try:
            record = await self._events.commit(session_id, write)
        except DuplicateKeyError:
            async with _reading(session_id, "open"):
                record = await self._sessions.get_opened(client.client_id, request_id)
            if record is None:
                raise self._dropped(session_id, "open", "failed") from None
        except Exception as exc:
            raise self._dropped(session_id, "open", "failed", exc) from None
        async with _reading(record.session_id, "open"):
            return await self._opened(record, request_id)

    async def send(
        self,
        request: SessionMessageRequest,
        *,
        client: ClientIdentity,
        resolver: AgentNetworkTargetResolver,
    ) -> SessionMessageResponse:
        if request.files:
            raise _error("request_rejected", _FILES_UNAVAILABLE)
        step_id = request.client_request_id
        fingerprint = _fingerprint(request)
        prior = await self._prior(request, client, fingerprint)
        if prior is not None:
            return prior
        new = request.session_id is None
        label = _opening_label(request.client_label, client) if new else None
        session_id = request.session_id or secrets.token_hex(16)
        # The agent registry is in the same store.
        async with _reading(session_id, "agent_resolve"):
            agent = await _resolve_agent(resolver, request.agent_id, request.subnet_id)
        async with _reading(session_id, "rules"):
            decision = await self._rules.check_agent_call(agent.agent_id)
        state = _STEP_STATES[decision.answer]
        skill_name = _skill_name(agent, request.skill_id)
        call_id = secrets.token_hex(16)
        title = _title(request.text)

        async def write(
            change: Change,
        ) -> tuple[SessionRecord, StepRecord, AgentCall | Question | None]:
            at = _ms(change.at)
            if new:
                record = SessionRecord(
                    session_id=session_id,
                    client_id=client.client_id,
                    client_label=label,
                    title=title,
                    status="open",
                    opened_at=at,
                    last_activity_at=at,
                )
                await self._sessions.create(change, record)
                await change.event(
                    record="session",
                    record_id=session_id,
                    state="open",
                    data={},
                    client_request_id=step_id,
                )
            else:
                record = await self._sessions.touch(
                    change, session_id, at=at, require_open=True, title=title
                )
            step = StepRecord(
                session_id=session_id,
                step_id=step_id,
                client_id=client.client_id,
                opened_session=new,
                prompt=request.text,
                agent_id=agent.agent_id,
                agent_name=agent.name,
                subnet_id=request.subnet_id,
                skill_id=request.skill_id,
                skill_name=skill_name,
                time_limit_seconds=request.time_limit_seconds,
                fingerprint=fingerprint,
                state=state,
                sent_at=at,
                call_id=call_id if state == "running" else None,
                seq=0,
                rule_id=None if state == "running" else decision.rule_id,
            )
            return record, *await self._create_step(change, step, agent)

        try:
            record, step, opened = await self._events.commit(session_id, write)
        except DuplicateKeyError:
            self._execution.forget(call_id)
            return await self._sent_first(session_id, step_id, client, fingerprint)
        except Lost:
            self._execution.forget(call_id)
            raise _error("session_closed", "The session is closed") from None
        except Exception as exc:
            self._execution.forget(call_id)
            raise self._dropped(session_id, "send", "failed", exc) from None
        if isinstance(opened, Question):
            self._approval.watch(opened)
        if isinstance(opened, AgentCall):
            self._execution.start(opened, step.prompt, time_limit=self._limit(step))
        return self._receipt(record, step)

    async def _sent_first(
        self, session_id: str, step_id: str, client: ClientIdentity, fingerprint: str
    ) -> SessionMessageResponse:
        """The receipt of the send with this request id that committed first."""
        async with _reading(session_id, "send"):
            stored = await self._steps.get_for_client(client.client_id, step_id)
            if stored is not None:
                return await self._retried(stored, fingerprint)
        raise self._dropped(session_id, "send", "failed")

    async def check(self, session_id: str, *, client: ClientIdentity) -> SessionStatus:
        async with _reading(session_id, "check"):
            return await self._check(session_id, client)

    async def step(
        self, session_id: str, step_id: str, *, client: ClientIdentity
    ) -> SessionStepStatus:
        async with _reading(session_id, "step"):
            return await self._step(session_id, step_id, client)

    async def _check(self, session_id: str, client: ClientIdentity) -> SessionStatus:
        record = await self._owned(session_id, client)
        steps = await self._all_steps(session_id)
        state, reason = _state(record, steps)
        return SessionStatus(
            session_id=session_id,
            state=state,
            reason=reason,
            agent_questions=AGENT_QUESTIONS,
            agents=_agents(steps),
            created_at=record.opened_at,
            updated_at=record.last_activity_at,
            history=[self._history_entry(step) for step in steps],
        )

    async def _step(
        self, session_id: str, step_id: str, client: ClientIdentity
    ) -> SessionStepStatus:
        await self._owned(session_id, client)
        step = await self._steps.get(session_id, step_id)
        if step is None:
            raise _error("step_not_found", "Step not found")
        state, reason = _released(step)
        return SessionStepStatus(
            step_id=step.step_id,
            text=step.prompt,
            agent_id=step.agent_id,
            agent_name=step.agent_name,
            state=state,
            reason=reason,
            reply=step.result,
            sent_at=step.sent_at,
            replied_at=_replied_at(step),
            error=_step_error(step),
        )

    async def follow(
        self,
        session_id: str,
        *,
        client: ClientIdentity,
        after: int,
        still_current: CallerCheck,
    ) -> StepEventStream:
        async with _reading(session_id, "follow"):
            # In this order a close between the two reads is in the second.
            last_seq = await self._events.last_seq(session_id)
            record = await self._owned(session_id, client)
        if after > last_seq:
            raise _error(
                "cursor_ahead", "The cursor is past the end of this session's events"
            )
        if not self._slots.acquire():
            logger.emit(
                E.SESSION_EVENTS_STREAM_REFUSED,
                reason="stream_limit",
                client_id=log_id(client.client_id),
            )
            raise _error("stream_limit", "Too many open event streams; retry shortly.")
        return StepEventStream(
            events=self._events,
            slots=self._slots,
            session_id=session_id,
            client_id=client.client_id,
            after=after,
            session_closed=record.status == "closed",
            still_current=still_current,
        )

    async def cancel_step(
        self, session_id: str, step_id: str, *, client: ClientIdentity
    ) -> SessionStepStatus:
        """Cancel a Step that has not ended, stop its call, and return the Step;
        an ended Step is returned as it reads."""
        async with _reading(session_id, "cancel"):
            await self._owned(session_id, client)
            step = await self._steps.get(session_id, step_id)
        if step is None:
            raise _error("step_not_found", "Step not found")
        if step.finished_at is None:
            outcome = canceled("client_canceled")

            async def write(change: Change) -> str | None:
                # Read again: an approval may have started the call since.
                for _, call_id in await self._steps.unended(
                    change, session_id, step_id=step_id
                ):
                    await self._end(
                        change, session_id, outcome, step_id=step_id, call_id=call_id
                    )
                    return call_id
                raise Lost

            try:
                call_id = await self._events.commit(session_id, write)
            except Lost:
                self._dropped(session_id, "cancel", "lost", step_id=step_id)
            except Exception as exc:
                raise self._dropped(
                    session_id, "cancel", "failed", exc, step_id=step_id
                ) from None
            else:
                self._stop_calls([call_id])
        return await self.step(session_id, step_id, client=client)

    async def close(self, session_id: str, *, client: ClientIdentity) -> SessionClosed:
        async with _reading(session_id, "close"):
            record = await self._owned(session_id, client)
        return await self._close(record)

    async def delete(
        self, session_id: str, *, client: ClientIdentity
    ) -> SessionDeleted:
        """Delete the Session and every record of it, then stop its calls."""
        async with _reading(session_id, "delete"):
            await self._owned(session_id, client)

        async def write(change: Change) -> list[str | None]:
            unended = await self._steps.unended(change, session_id)
            await self._sessions.delete(change, session_id)
            await self._steps.delete(change, session_id)
            await self._execution.delete(change, session_id)
            await self._approval.delete(change, session_id)
            await change.delete_log()
            return [call_id for _step_id, call_id in unended]

        try:
            call_ids = await self._events.commit(session_id, write)
        except Lost:
            # Another delete committed first.
            self._dropped(session_id, "delete", "lost")
            raise _error("session_not_found", "Session not found") from None
        except Exception as exc:
            raise self._dropped(session_id, "delete", "failed", exc) from None
        self._stop_calls(call_ids)
        return SessionDeleted(session_id=session_id)

    # -- the owner -----------------------------------------------------------

    async def list_for_owner(
        self, *, client_ids: list[str] | None = None
    ) -> SessionListResponse:
        """The Sessions that wait for the owner and are not among the newest,
        from the 100 oldest pending Questions, then the 100 Sessions of latest
        activity; ``has_more`` when more match than those."""
        async with _reading("all", "owner_list"):
            return await self._list_for_owner(client_ids)

    async def record_for_owner(self, session_id: str) -> SessionOwnerRecord:
        async with _reading(session_id, "owner_record"):
            return await self._record_for_owner(session_id)

    async def steps_for_owner(
        self, session_id: str, *, limit: int | None, since: str | None
    ) -> SessionSteps:
        async with _reading(session_id, "owner_steps"):
            return await self._steps_for_owner(session_id, limit, since)

    async def close_for_owner(self, session_id: str) -> SessionClosed:
        async with _reading(session_id, "owner_close"):
            record = await self._any(session_id)
        return await self._close(record)

    async def _list_for_owner(
        self, client_ids: list[str] | None
    ) -> SessionListResponse:
        if client_ids is not None:
            client_ids = list(dict.fromkeys(client_ids))
        page = await self._sessions.newest(limit=LIST_LIMIT + 1, client_ids=client_ids)
        newest = page[:LIST_LIMIT]
        listed = {record.session_id for record in newest}
        waiting = [
            session_id
            for session_id in await self._approval.waiting_sessions(limit=LIST_LIMIT)
            if session_id not in listed
        ]
        records = [
            *await self._sessions.by_ids(waiting, client_ids=client_ids),
            *newest,
        ]
        clients = await self._client_names(records)
        sessions = []
        for record in records:
            steps = await self._summaries(record.session_id)
            state, _reason = _state(record, steps)
            sessions.append(
                SessionSummary(
                    session_id=record.session_id,
                    client=clients[record.client_id],
                    client_label=record.client_label,
                    title=record.title,
                    agents=_agents(steps),
                    state=state,
                    paused_agent_id=_paused_agent(steps),
                    conversation_id=None,
                    opened_at=record.opened_at,
                    last_activity_at=record.last_activity_at,
                    closed_at=record.closed_at,
                )
            )
        return SessionListResponse(sessions=sessions, has_more=len(page) > LIST_LIMIT)

    async def _record_for_owner(self, session_id: str) -> SessionOwnerRecord:
        record = await self._any(session_id)
        steps = await self._summaries(session_id)
        state, reason = _state(record, steps)
        clients = await self._client_names([record])
        question = await self._waiting_question(session_id)
        return SessionOwnerRecord(
            session_id=session_id,
            client=clients[record.client_id],
            client_label=record.client_label,
            title=record.title,
            state=state,
            reason=reason,
            agent_questions=AGENT_QUESTIONS,
            paused_agent_id=_paused_agent(steps),
            waiting_question=question,
            agents=_agents(steps),
            status=record.status,
            conversation_id=None,
            opened_at=record.opened_at,
            last_activity_at=record.last_activity_at,
            closed_at=record.closed_at,
        )

    async def _waiting_question(self, session_id: str) -> SessionWaitingQuestion | None:
        """The Session's oldest pending Question, with its Step's whole prompt."""
        question = await self._approval.oldest_pending(session_id)
        if question is None:
            return None
        step = await self._steps.get(session_id, question.step_id)
        if step is None:
            # A delete came between the two reads.
            return None
        return SessionWaitingQuestion(
            question_id=question.question_id,
            step_id=question.step_id,
            asked_at=question.asked_at,
            text=f"{question.text}\n\n{visible_text(step.prompt)}",
        )

    async def _steps_for_owner(
        self, session_id: str, limit: int | None, since: str | None
    ) -> SessionSteps:
        await self._any(session_id)
        if since is not None:
            anchor = await self._steps.get(session_id, since)
            if anchor is None:
                raise _error("step_not_found", "Step not found")
            steps = await self._all_steps(session_id, after_seq=anchor.seq - 1)
        elif limit is not None:
            steps = await self._steps.newest(session_id, limit=limit)
        else:
            steps = await self._all_steps(session_id)
        times = await self._execution.times(
            [step.call_id for step in steps if step.call_id is not None]
        )
        questions = await self._approval.for_steps(
            session_id, [step.step_id for step in steps]
        )
        return SessionSteps(
            session_id=session_id,
            steps=[
                self._owner_step(
                    step, times.get(step.call_id), questions.get(step.step_id, [])
                )
                for step in steps
            ],
            total_steps=await self._steps.count(session_id),
        )

    # -- the owner's answer ----------------------------------------------------

    async def answer_question(
        self,
        session_id: str,
        question_id: str,
        answer: Decision,
        *,
        resolver: AgentNetworkTargetResolver,
    ) -> SessionQuestionAnswered:
        """Approve or reject the agent call a rule asked about."""
        async with _reading(session_id, "answer"):
            await self._any(session_id)
            question = await self._approval.get(session_id, question_id)
            if question is None:
                raise _error("question_not_found", "Question not found")
            step = await self._steps.get(session_id, question.step_id)
        if question.status != "pending" or step is None:
            raise self._not_pending()
        if answer == "approve":
            await self._approve(question, step, resolver)
        else:
            await self._settle(question, answer, "denied", _REFUSED)
        return SessionQuestionAnswered(
            session_id=session_id, question_id=question_id, answer=answer
        )

    async def _approve(
        self, question: Question, step: StepRecord, resolver: AgentNetworkTargetResolver
    ) -> None:
        """Start the Step's call. The agent is looked up again, since it may have
        changed; a lookup that refuses fails the Step."""
        try:
            async with _reading(step.session_id, "agent_resolve"):
                agent = await _resolve_agent(resolver, step.agent_id, step.subnet_id)
        except _AgentRefused as exc:
            error = CallError(exc.code, exc.message)
            await self._settle(question, "approve", "failed", error)
            return
        call_id = secrets.token_hex(16)

        async def write(change: Change) -> tuple[StepRecord, AgentCall]:
            at = _ms(change.at)
            await self._approval.answer(
                change, question, QuestionAnswer(decision="approve")
            )
            running = await self._steps.start(
                change, step.session_id, step.step_id, call_id=call_id
            )
            await self._step_event(change, running, at)
            call = await self._create_call(change, running, call_id, agent)
            await self._sessions.touch(change, step.session_id, at=at)
            return running, call

        try:
            running, call = await self._answered(question, write)
        except AppError:
            self._execution.forget(call_id)
            raise
        self._execution.start(call, running.prompt, time_limit=self._limit(running))

    async def _answered[T](
        self, question: Question, write: Callable[[Change], Awaitable[T]]
    ) -> T:
        """Commit an answer; 409 when another write ended the Question first."""
        ids = {"step_id": question.step_id}
        try:
            return await self._events.commit(question.session_id, write)
        except Lost:
            self._dropped(question.session_id, "answer", "lost", **ids)
            raise self._not_pending() from None
        except Exception as exc:
            raise self._dropped(
                question.session_id, "answer", "failed", exc, **ids
            ) from None

    async def _settle(
        self, question: Question, answer: Decision, state: StepState, error: CallError
    ) -> None:
        """Commit an answer that ends the Step, with no call."""

        async def write(change: Change) -> None:
            await self._approval.answer(
                change, question, QuestionAnswer(decision=answer)
            )
            await self._end_uncalled(
                change, question.session_id, question.step_id, state, error
            )

        await self._answered(question, write)

    async def _end_uncalled(
        self,
        change: Change,
        session_id: str,
        step_id: str,
        state: StepState,
        error: CallError,
    ) -> None:
        """End a Step whose Question this commit ended, and which has no call."""
        step = await self._steps.end(
            change,
            session_id,
            step_id,
            call_id=None,
            state=state,
            result=None,
            error=error.to_doc(),
            at=_ms(change.at),
        )
        await self._step_ended(change, step)

    @staticmethod
    def _not_pending() -> AppError:
        return _error("question_not_pending", "The question is no longer pending")

    # -- a Step's end and the start pass ---------------------------------------

    async def call_ended(self, call: AgentCall, outcome: CallOutcome) -> None:
        """The call's end and its Step's, in one commit; one that does not succeed
        is dropped and logged. A lost condition means that a cancel, a close or a
        delete came first. After a failed commit the records stay running until
        one of those, or the next start pass."""
        ids = {"step_id": call.step_id, "call_id": call.call_id}
        try:
            await self._events.commit(
                call.session_id,
                lambda change: self._end(change, call.session_id, outcome, **ids),
            )
        except Lost:
            self._dropped(call.session_id, "end", "lost", **ids)
        except Exception as exc:
            self._dropped(call.session_id, "end", "failed", exc, **ids)

    async def question_expired(
        self, *, session_id: str, step_id: str, question_id: str
    ) -> None:
        """The end of an unanswered Question and of its Step, in one commit. After
        a failed one the Question stays pending until something else ends it, or
        the next start."""

        async def write(change: Change) -> None:
            await self._approval.end(
                change,
                session_id=session_id,
                step_id=step_id,
                status="expired",
                question_id=question_id,
            )
            await self._end_uncalled(change, session_id, step_id, "failed", _EXPIRED)

        try:
            await self._events.commit(session_id, write)
        except Lost:
            # Its timer outlives a Question that was answered, canceled or deleted.
            return
        except Exception as exc:
            self._dropped(session_id, "expire", "failed", exc, step_id=step_id)

    async def start_pass(self) -> None:
        """Fail every call left running by the last process ``interrupted``,
        with its Step. A failed commit stops the start."""
        count = 0
        async for call in self._execution.unended():
            outcome = interrupted()
            ids = {"step_id": call.step_id, "call_id": call.call_id}
            try:
                await self._events.commit(
                    call.session_id,
                    lambda change, call=call, outcome=outcome, ids=ids: self._end(
                        change,
                        call.session_id,
                        outcome,
                        **ids,
                        step_may_have_ended=True,
                    ),
                )
            except Lost:
                self._dropped(call.session_id, "start_pass", "lost", **ids)
                continue
            except Exception as exc:
                # The start stops; the call stays running for the next one.
                self._dropped(call.session_id, "start_pass", "failed", exc, **ids)
                raise
            count += 1
        logger.emit(E.STEP_START_PASS_FINISHED, interrupted=count)

    async def _end(
        self,
        change: Change,
        session_id: str,
        outcome: CallOutcome,
        *,
        step_id: str,
        call_id: str | None,
        step_may_have_ended: bool = False,
    ) -> None:
        """End a Step and what it has open: its running call, or, with no call,
        its pending Question, which is canceled. ``Lost`` when either has ended
        or is gone."""
        if call_id is None:
            await self._approval.end(
                change, session_id=session_id, step_id=step_id, status="canceled"
            )
        else:
            await self._execution.end(change, call_id, outcome)
            await change.event(
                record="call",
                record_id=call_id,
                state=outcome.state,
                data={},
                step_id=step_id,
                client_request_id=step_id,
            )
        try:
            step = await self._steps.end(
                change,
                session_id,
                step_id,
                call_id=call_id,
                state=outcome.state,
                result=outcome.reply,
                error=outcome.error.to_doc() if outcome.error else None,
                at=_ms(change.at),
            )
        except Lost:
            if not step_may_have_ended:
                raise
            # The start pass still ends a call whose Step another writer ended.
            return
        await self._step_ended(change, step)

    async def _close(self, record: SessionRecord) -> SessionClosed:
        """End every Step that has not ended and then the Session, then stop the
        calls. A closed Session answers the same again."""
        session_id = record.session_id
        if record.status == "closed":
            return SessionClosed(session_id=session_id, status="closed")
        outcome = canceled("session_closed")

        async def write(change: Change) -> list[str | None]:
            unended = await self._steps.unended(change, session_id)
            for step_id, call_id in unended:
                await self._end(
                    change, session_id, outcome, step_id=step_id, call_id=call_id
                )
            closed = await self._sessions.close(change, session_id, at=_ms(change.at))
            await change.event(
                record="session",
                record_id=session_id,
                state="closed",
                data=SessionClosedEvent(
                    session_id=session_id, closed_at=closed.closed_at
                ).model_dump(mode="json"),
            )
            return [call_id for _step_id, call_id in unended]

        try:
            call_ids = await self._events.commit(session_id, write)
        except Lost:
            # Another close or a delete committed first.
            self._dropped(session_id, "close", "lost")
            async with _reading(session_id, "close"):
                stored = await self._any(session_id)
            return SessionClosed(session_id=session_id, status=stored.status)
        except Exception as exc:
            raise self._dropped(session_id, "close", "failed", exc) from None
        self._stop_calls(call_ids)
        return SessionClosed(session_id=session_id, status="closed")

    # -- helpers ---------------------------------------------------------------

    def _limit(self, step: StepRecord) -> float:
        return time_limit(step.time_limit_seconds, self._time_limit_seconds)

    def _stop_calls(self, call_ids: Iterable[str | None]) -> None:
        for call_id in call_ids:
            if call_id is not None:
                self._execution.stop_call(call_id)

    async def _create_step(
        self, change: Change, step: StepRecord, agent: AgentInfo
    ) -> tuple[StepRecord, AgentCall | Question | None]:
        """Write a new Step with its Event and what its state needs: a running
        one its call, a waiting one its Question, a denied one its end."""
        at = step.sent_at
        if step.state == "denied":
            step = replace(step, error=_DENIED.to_doc(), finished_at=at)
        step = replace(step, seq=await self._step_event(change, step, at))
        await self._steps.create(change, step)
        if step.state == "waiting_on_owner":
            return step, await self._approval.ask(
                change,
                session_id=step.session_id,
                step_id=step.step_id,
                text=call_question(
                    agent.name, agent.agent_id, step.skill_name, step.skill_id
                ),
                at=at,
            )
        if step.call_id is None:
            return step, None
        return step, await self._create_call(change, step, step.call_id, agent)

    async def _create_call(
        self, change: Change, step: StepRecord, call_id: str, agent: AgentInfo
    ) -> AgentCall:
        """Write the running Step's call and its Event."""
        call = AgentCall(
            call_id=call_id,
            session_id=step.session_id,
            step_id=step.step_id,
            agent_id=agent.agent_id,
            agent_url=agent.url,
            skill_id=step.skill_id,
            message_id=message_id(call_id),
            started_at=_ms(change.at),
        )
        await self._execution.create(change, call)
        await change.event(
            record="call",
            record_id=call_id,
            state="running",
            data={},
            step_id=step.step_id,
            client_request_id=step.step_id,
        )
        return call

    @staticmethod
    async def _step_event(change: Change, step: StepRecord, at: datetime) -> int:
        """The Step's Event: the frame its client's stream sends."""
        ended = step.finished_at is not None
        return await change.event(
            record="step",
            record_id=step.step_id,
            state=step.state,
            data=_ended_frame(step) if ended else _open_frame(step, at),
            step_id=step.step_id,
            client_request_id=step.step_id,
        )

    async def _step_ended(self, change: Change, step: StepRecord) -> None:
        at = _ms(change.at)
        await self._step_event(change, step, at)
        await self._sessions.touch(change, step.session_id, at=at)

    def _dropped(
        self,
        session_id: str,
        change: str,
        why: str,
        exc: BaseException | None = None,
        **ids: str,
    ) -> AppError:
        """Log a write that was not applied; the 503 for a failed one. ``ids``
        are the ``step_id`` and ``call_id`` of a write on one Step."""
        logger.emit(
            E.STEP_WRITE_DROPPED,
            exc=exc,
            session_id=log_id(session_id),
            change=change,
            why=why,
            **{name: log_id(value) for name, value in ids.items()},
        )
        return _error("step_store_unavailable", _STORE_UNAVAILABLE)

    async def _owned(self, session_id: str, client: ClientIdentity) -> SessionRecord:
        record = await self._sessions.get(session_id)
        if record is None or record.client_id != client.client_id:
            raise _error("session_not_found", "Session not found")
        return record

    async def _any(self, session_id: str) -> SessionRecord:
        record = await self._sessions.get(session_id)
        if record is None:
            raise _error("session_not_found", "Session not found")
        return record

    async def _all_steps(
        self, session_id: str, *, after_seq: int = 0
    ) -> list[StepRecord]:
        """Every Step after ``after_seq``, oldest first, read in pages."""
        steps: list[StepRecord] = []
        while True:
            page = await self._steps.page(
                session_id, after_seq=after_seq, limit=READ_PAGE
            )
            steps.extend(page)
            if len(page) < READ_PAGE:
                return steps
            after_seq = page[-1].seq

    async def _summaries(self, session_id: str) -> list[StepSummary]:
        """Every Step's summary, oldest first, read in pages."""
        summaries: list[StepSummary] = []
        after_seq = 0
        while True:
            page = await self._steps.summaries(
                session_id, after_seq=after_seq, limit=READ_PAGE
            )
            summaries.extend(page)
            if len(page) < READ_PAGE:
                return summaries
            after_seq = page[-1].seq

    async def _prior(
        self,
        request: SessionMessageRequest,
        client: ClientIdentity,
        fingerprint: str,
    ) -> SessionMessageResponse | None:
        """The stored Step's receipt for a retried request id; else ``None``
        once the Session the send names is the caller's."""
        async with _reading(request.session_id or "new", "send"):
            stored = await self._steps.get_for_client(
                client.client_id, request.client_request_id
            )
            if stored is not None:
                return await self._retried(stored, fingerprint)
            if request.session_id is not None:
                await self._owned(request.session_id, client)
        return None

    async def _retried(
        self, stored: StepRecord, fingerprint: str
    ) -> SessionMessageResponse:
        if stored.fingerprint != fingerprint:
            raise _error("request_conflict", FINGERPRINT_CONFLICT_ERROR)
        record = await self._sessions.get(stored.session_id)
        if record is None:
            raise _error("session_not_found", "Session not found")
        return self._receipt(record, stored)

    def _receipt(
        self, record: SessionRecord, step: StepRecord
    ) -> SessionMessageResponse:
        status: SessionReceiptStatus = "created" if step.opened_session else "accepted"
        state, _reason = _released(step)
        return SessionMessageResponse(
            session_id=record.session_id,
            client_request_id=step.step_id,
            step_id=step.step_id,
            agent_id=step.agent_id,
            status=status,
            state=state,
            message=f"{_RECEIPT_MESSAGES[status]} {RECEIPT_TIP}",
            created_at=record.opened_at,
            updated_at=record.last_activity_at,
        )

    async def _opened(self, record: SessionRecord, request_id: str) -> SessionOpened:
        state, _reason = _state(record, await self._all_steps(record.session_id))
        return SessionOpened(
            session_id=record.session_id,
            client_request_id=request_id,
            agent_questions=AGENT_QUESTIONS,
            state=state,
            created_at=record.opened_at,
            updated_at=record.last_activity_at,
        )

    @staticmethod
    def _history_entry(step: StepRecord) -> SessionHistoryEntry:
        state, reason = _released(step)
        return SessionHistoryEntry(
            client_request_id=step.step_id,
            step_id=step.step_id,
            text=step.prompt,
            sent_at=step.sent_at,
            agent_id=step.agent_id,
            agent_name=step.agent_name,
            state=state,
            reason=reason,
            reply=step.result,
            replied_at=_replied_at(step),
            error=_step_error(step),
        )

    @staticmethod
    def _owner_step(
        step: StepRecord,
        times: tuple[datetime | None, datetime | None] | None,
        questions: Sequence[Question],
    ) -> SessionStep:
        state, reason = _released(step)
        started_at, ended_at = times or (None, None)
        duration_ms = (
            int((ended_at - started_at).total_seconds() * 1000)
            if started_at is not None and ended_at is not None
            else None
        )
        return SessionStep(
            step_id=step.step_id,
            client_id=step.client_id,
            prompt=step.prompt,
            agent_id=step.agent_id,
            agent_name=step.agent_name,
            skill=step.skill_name,
            state=state,
            reason=reason,
            result=step.result,
            sent_at=step.sent_at,
            started_at=started_at,
            finished_at=step.finished_at,
            duration_ms=duration_ms,
            questions=[_owner_question(question) for question in questions],
        )

    async def _client_names(
        self, records: Sequence[SessionRecord]
    ) -> dict[str, SessionClient]:
        ids = list(dict.fromkeys(record.client_id for record in records))
        known = await self._clients.identities(ids)
        return {
            client_id: (
                SessionClient(
                    client_id=identity.client_id,
                    name=identity.name,
                    has_token=identity.has_token,
                )
                if (identity := known.get(client_id)) is not None
                # Clients are never deleted; show an unknown id as it is.
                else SessionClient(client_id=client_id, name=client_id, has_token=False)
            )
            for client_id in ids
        }


__all__ = ["FINGERPRINT_CONFLICT_ERROR", "READ_PAGE", "SessionService"]
