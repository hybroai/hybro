"""``SessionService``: open, send, files, the reads, the stream, the client's and the
owner's answers, a Step's pause and end, cancel, close, delete and the start pass,
over ``core_sessions`` and ``core_steps``.

Every state change is one ``EventLog.commit``: one conditional write per
record and one Event per changed record. A request id never runs twice while
its Session exists: the send commit inserts the Step under the unique
``(client_id, step_id)``, and only the commit that inserted it starts its call.
The owner's rules are asked once, before that commit: it stores a running Step
with its call, a denied one, or one that waits with a Question. A Step waits
exactly while its Question is pending: for the owner before its call, or for the
client when the call's agent asks. An answer, a cancel, a close, a delete, an
expiry and a result race for one commit: the first wins, and the others find their
condition ``Lost``. A call is stopped, and its agent told, only after the commit
that ended it. A File's bytes are written before the commit that records it, and
deleted when that commit raised ``Lost``; after any other failure the commit may
have been stored, so they stay.
"""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pymongo.errors import DuplicateKeyError, PyMongoError

from approval import Approval, Question, call_question, visible_text
from client.protocols import ClientIdentity, ClientRegistry
from common.dto.agent import AgentInfo
from common.dto.hitl import HITLAnswer, HITLQuestionSpec
from common.dto.question import Decision, QuestionAnswer
from common.errors import AppError
from common.observability import events as E
from common.observability import get_logger, log_id, log_ids
from common.protocols import AgentNetworkTargetResolver, PreparedFileStream
from common.utils.agent_card_skills import agent_card_skills
from common.utils.time import utcnow
from events import Change, EventLog, Lost
from execution import (
    AgentCall,
    CallError,
    CallOutcome,
    CallProgress,
    Execution,
    answer_message,
    canceled,
    interrupted,
    message_id,
)
from files import Files, FileStoreUnavailable
from models.session import (
    MAX_SESSION_FILE_BYTES,
    MAX_STEP_FILES_BYTES,
    RECEIPT_TIP,
    ClientSessionList,
    ClientSessionSummary,
    SessionAgent,
    SessionClient,
    SessionClientChoice,
    SessionClientItem,
    SessionClosed,
    SessionClosedEvent,
    SessionDeleted,
    SessionFile,
    SessionHistoryEntry,
    SessionListResponse,
    SessionMessageRequest,
    SessionMessageResponse,
    SessionOpened,
    SessionOpenRequest,
    SessionOwnerRecord,
    SessionQuestion,
    SessionQuestionAnswer,
    SessionQuestionAnswered,
    SessionReceiptStatus,
    SessionState,
    SessionStatus,
    SessionStep,
    SessionStepEvent,
    SessionStepItem,
    SessionStepQuestion,
    SessionSteps,
    SessionStepStatus,
    SessionSummary,
    SessionSummaryStep,
    SessionUsage,
    SessionWaitingQuestion,
)
from session.answers import read_answer
from session.models import (
    OpenStep,
    SessionFilter,
    SessionRecord,
    StepRecord,
    StepState,
    StepSummary,
)
from session.protocols import (
    AgentCallCounter,
    CallerCheck,
    CallRules,
    SessionRepository,
    StepRepository,
)
from session.state import Released, session_state
from session.steps import (
    ended_frame,
    released,
    replied_at,
    request_fingerprint,
    step_error,
    whole_ms,
)
from session.stream import StepEventStream, StreamSlots
from session.usage import UsageCount, session_failed

logger = get_logger(__name__)

READ_PAGE = 200
LIST_LIMIT = 100
# The Sessions that the usage read holds at a time, with their Steps.
USAGE_CHUNK = 500
# A longer Session's row of the owner's list shows only some of its Steps.
ROW_STEPS_ALL = 10
ROW_STEPS_MAX = 20
CLIENT_LIST_LIMIT = 50
TITLE_MAX = 120
FINGERPRINT_CONFLICT_ERROR = (
    "The client_request_id was already used for a different request"
)
_RECEIPT_MESSAGES: dict[SessionReceiptStatus, str] = {
    "created": "Created.",
    "accepted": "Received.",
}
# No response is on its way in these states: the receipt says why instead of
# ``RECEIPT_TIP``. The last two only show on a retry.
_NO_RESPONSE_TIPS: dict[SessionState, str] = {
    "denied": "A check rule denied the agent call.",
    "waiting_on_owner": (
        "The agent call waits for the owner's decision. Query this session later "
        "(MCP check_session, or GET /sessions/{session_id})."
    ),
    "rejected": "The owner rejected the agent call.",
    "closed": "The session was closed before the agent answered.",
}
_STEP_STATES: dict[str, StepState] = {
    "allow": "running",
    "deny": "denied",
    "ask": "waiting_on_owner",
}
_ANSWERS: dict[Decision, str] = {"approve": "Approve", "refuse": "Reject"}
_DENIED = CallError("denied_by_rule", "The owner's check rule denied the agent call.")
# By what the Step waited for.
_EXPIRED = {
    "waiting_on_owner": CallError(
        "question_expired", "The owner did not answer in time."
    ),
    "waiting_on_client": CallError(
        "question_expired", "The client did not answer in time."
    ),
}
# The questions an agent may ask in one Step.
QUESTION_LIMIT = 20
_TOO_MANY_QUESTIONS = CallError(
    "question_limit_reached",
    f"The agent asked more than {QUESTION_LIMIT} questions in one Step.",
)
_REFUSED = CallError("refused_by_owner", "The owner refused the agent call.")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_STORE_UNAVAILABLE = "The step store is unavailable; retry."
_FILE_STORE_UNAVAILABLE = "The file store is unavailable."


def _error(code: str, message: str) -> AppError:
    return AppError(message, code=code)


class _AgentRefused(AppError):
    """The lookup refuses a Step to this agent."""


def _title(text: str | None) -> str | None:
    """The Session's name: the text on one line, cut to 120 characters."""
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


def _choice(value: str, label: str | None, text: str | None) -> SessionClientChoice:
    return SessionClientChoice(value=value, label=label, description=text)


def _item(item: HITLQuestionSpec) -> SessionClientItem:
    if item.choice_options is not None:
        choices = [
            _choice(o.value, o.label, o.description) for o in item.choice_options
        ]
    else:
        choices = [_choice(value, None, None) for value in item.choices or ()]
    return SessionClientItem(
        item_id=item.question_id,
        label=item.header,
        text=item.prompt,
        answer_kind=item.answer_kind.value,
        choices=choices,
        allow_other=item.allow_other,
        required=item.required,
    )


def _client_question(question: Question | None) -> SessionQuestion | None:
    """The agent's question as the Step's client reads it."""
    if question is None or question.kind is None:
        return None
    return SessionQuestion(
        question_id=question.question_id,
        kind=question.kind,
        text=question.text,
        items=[_item(item) for item in question.items],
        asked_at=question.asked_at,
        expires_at=question.expires_at,
    )


def _waited(questions: Iterable[Question]) -> timedelta:
    """How long a Step's call waited for the answers to its agent's questions. A
    check rule's question comes before the call."""
    return sum(
        (
            question.ended_at - question.asked_at
            for question in questions
            if question.asked_by == "agent" and question.ended_at is not None
        ),
        timedelta(),
    )


def _was_sent(call: AgentCall, outcome: CallOutcome) -> bool:
    """Whether a message of the call may have reached the agent."""
    if call.task_id is not None or outcome.task_id is not None:
        return True
    refused = (
        outcome.error is not None and outcome.error.code == "agent_address_refused"
    )
    return outcome.mode is not None and not refused


def _open_frame(
    step: StepRecord, at: datetime, question: Question | None
) -> dict[str, Any]:
    """The frame of a Step that has not ended, as it reads since ``at``."""
    state, reason = released(step)
    return SessionStepEvent(
        session_id=step.session_id,
        step_id=step.step_id,
        client_request_id=step.step_id,
        state=state,
        reason=reason,
        at=at,
        question=_client_question(question),
    ).model_dump(mode="json")


def _agents(steps: Sequence[StepRecord | StepSummary]) -> list[SessionAgent]:
    """The Steps' distinct agents in order of first use."""
    seen: dict[str, SessionAgent] = {}
    for step in steps:
        # A copied request that could not be read has none.
        if step.agent_id is not None and step.agent_id not in seen:
            seen[step.agent_id] = SessionAgent(
                agent_id=step.agent_id, name=step.agent_name
            )
    return list(seen.values())


def _paused_agent(steps: Sequence[StepSummary]) -> str | None:
    """The agent of the oldest Step that waits for the owner."""
    return next((s.agent_id for s in steps if s.state == "waiting_on_owner"), None)


def _answer_text(answer: HITLAnswer) -> str:
    """One item's answer as the owner reads it."""
    given = answer.model_dump(mode="json", exclude={"kind"}, exclude_none=True)
    values = given.pop("choices", [])
    for value in given.values():
        values.append(
            {True: "Yes", False: "No"}[value] if value in (True, False) else value
        )
    return ", ".join(values)


def _answers(question: Question) -> list[SessionStepItem]:
    if question.answer is not None:
        return [SessionStepItem(text=_ANSWERS[question.answer])]
    if question.answer_text is not None:
        return [SessionStepItem(text=question.answer_text)]
    asked = {item.question_id: item for item in question.items}
    return [
        SessionStepItem(
            label=asked[given.question_id].header or asked[given.question_id].prompt,
            text=_answer_text(given.answer),
        )
        for given in question.answer_items or ()
    ]


def _owner_question(question: Question, client_id: str | None) -> SessionStepQuestion:
    """A Question of a Step that ``client_id`` sent, the only client that may
    answer it."""
    items = [SessionStepItem(text=question.text)] if question.text else []
    return SessionStepQuestion(
        question_id=question.question_id,
        asked_by="system" if question.asked_by == "rule" else "agent",
        prompt_type=question.kind or "approval",
        asked_at=question.asked_at,
        items=items
        + [
            SessionStepItem(label=item.header, text=item.prompt)
            for item in question.items
        ],
        outcome=question.status,
        resolved_at=question.ended_at,
        answers=_answers(question),
        answered_by=question.answered_by,
        answered_by_client_id=client_id if question.answered_by == "client" else None,
    )


def _row_steps(steps: Sequence[StepSummary]) -> list[SessionSummaryStep]:
    """Every Step up to ``ROW_STEPS_ALL``; above that the first, the last two and the
    newest that did not complete, at most ``ROW_STEPS_MAX``."""
    rows = [
        SessionSummaryStep(
            step_id=step.step_id,
            number=number,
            agent_id=step.agent_id,
            state=state,
            reason=reason,
        )
        for number, step in enumerate(steps, 1)
        for state, reason in [released(step)]
    ]
    if len(rows) <= ROW_STEPS_ALL:
        return rows
    first, *between, before_last, last = rows
    missed = [row for row in between if row.state != "completed"]
    return [first, *missed[-(ROW_STEPS_MAX - 3) :], before_last, last]


def _cursor(record: SessionRecord) -> str:
    """The place of a row in the owner's list, which ``_after`` reads."""
    milliseconds = (record.last_activity_at - _EPOCH) // timedelta(milliseconds=1)
    return f"{milliseconds}.{record.session_id}"


def _after(cursor: str) -> tuple[datetime, str]:
    milliseconds, _, session_id = cursor.partition(".")
    return _EPOCH + timedelta(milliseconds=int(milliseconds)), session_id


def _state(
    record: SessionRecord, steps: Sequence[StepRecord | StepSummary]
) -> Released:
    return session_state(record.status, [released(step) for step in steps])


# A Step that a commit ended, as it was before, with its call if it had one.
type _Ended = tuple[OpenStep, AgentCall | None]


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
        files: Files,
        rules: CallRules,
        clients: ClientRegistry,
        counter: AgentCallCounter,
        slots: StreamSlots | None = None,
    ) -> None:
        self._sessions = sessions
        self._steps = steps
        self._events = events
        self._execution = execution
        self._approval = approval
        self._files = files
        self._rules = rules
        self._clients = clients
        self._counter = counter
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
            at = whole_ms(change.at)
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
        step_id = request.client_request_id
        prior = await self._prior(request, client)
        if prior is not None:
            return prior
        new = request.session_id is None
        label = _opening_label(request.client_label, client) if new else None
        session_id = request.session_id or secrets.token_hex(16)
        files = await self._named_files(session_id, request.files or [])
        # The agent registry is in the same store.
        async with _reading(session_id, "agent_resolve"):
            agent = await _resolve_agent(resolver, request.agent_id, request.subnet_id)
        async with _reading(session_id, "rules"):
            decision = await self._rules.check_agent_call(agent.agent_id)
        state = _STEP_STATES[decision.answer]
        skill_name = _skill_name(agent, request.skill_id)
        call_id = secrets.token_hex(16)
        title = _title(request.text)
        # Of the latest attempt: the commit may run more than once.
        call: AgentCall | None = None

        async def write(
            change: Change,
        ) -> tuple[SessionRecord, StepRecord, Question | None]:
            nonlocal call
            at = whole_ms(change.at)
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
                fingerprint=request_fingerprint(request),
                state=state,
                sent_at=at,
                call_id=call_id if state == "running" else None,
                seq=0,
                rule_id=None if state == "running" else decision.rule_id,
                files=files,
            )
            step, question, call = await self._create_step(change, step, agent)
            return record, step, question

        try:
            record, step, question = await self._events.commit(session_id, write)
        except DuplicateKeyError:
            self._forget(call)
            return await self._sent_first(session_id, request, client)
        except Lost:
            self._forget(call)
            raise self._closed() from None
        except Exception as exc:
            self._forget(call)
            raise self._dropped(session_id, "send", "failed", exc) from None
        if question is not None:
            self._approval.watch(question)
        if call is not None:
            self._execution.start(
                call, step.prompt, files=step.files, time_limit=step.time_limit_seconds
            )
        return self._receipt(record, step)

    async def _named_files(
        self, session_id: str, file_ids: list[str]
    ) -> tuple[SessionFile, ...]:
        """The Files a send points at. None can go before its commit: a File
        leaves only with its Session, and then the commit is ``Lost``."""
        async with _reading(session_id, "files"):
            files = await self._files.named(session_id, file_ids)
        if len(files) != len(file_ids):
            raise _error("file_not_found", "A file is not a file of this session")
        if sum(file.size_bytes for file in files) > MAX_STEP_FILES_BYTES:
            raise _error("files_too_large", "The files are over 25 MiB together")
        return tuple(files)

    async def _sent_first(
        self, session_id: str, request: SessionMessageRequest, client: ClientIdentity
    ) -> SessionMessageResponse:
        """The receipt of the send with this request id that committed first."""
        async with _reading(session_id, "send"):
            stored = await self._steps.get_for_client(
                client.client_id, request.client_request_id
            )
            if stored is not None:
                return await self._retried(stored, request)
        raise self._dropped(session_id, "send", "failed")

    async def add_file(
        self,
        session_id: str,
        *,
        name: str | None,
        mime_type: str | None,
        content: bytes,
        client: ClientIdentity,
    ) -> SessionFile:
        """Add a file to an open Session. A retry adds another one."""
        async with _reading(session_id, "add_file"):
            record = await self._owned(session_id, client)
        if record.status == "closed":
            raise self._closed()
        if len(content) > MAX_SESSION_FILE_BYTES:
            raise _error("file_too_large", "The file is over 5 MiB")
        try:
            file = await self._files.store(name, mime_type, content)
        except FileStoreUnavailable:
            raise _error("file_store_unavailable", _FILE_STORE_UNAVAILABLE) from None

        async def write(change: Change) -> None:
            await self._sessions.touch(
                change, session_id, at=whole_ms(change.at), require_open=True
            )
            await self._files.add(change, session_id=session_id, file=file)

        try:
            await self._events.commit(session_id, write)
        except Lost:
            # A close or a delete committed first.
            await self._files.drop([file.file_id])
            raise self._closed() from None
        except Exception as exc:
            raise self._dropped(
                session_id, "add_file", "failed", exc, kept=[file]
            ) from None
        return file

    async def read_file(
        self, session_id: str, file_id: str, *, chunk_size: int, client: ClientIdentity
    ) -> tuple[SessionFile, PreparedFileStream]:
        """A File of the client's Session, open or closed, and its bytes."""
        async with _reading(session_id, "read_file"):
            await self._owned(session_id, client)
            file = await self._files.get(session_id, file_id)
        try:
            stream = await self._files.open(file, chunk_size) if file else None
        except FileStoreUnavailable:
            raise _error("file_store_unavailable", _FILE_STORE_UNAVAILABLE) from None
        if file is None or stream is None:
            raise _error("file_not_found", "File not found")
        return file, stream

    async def list_for_client(self, *, client: ClientIdentity) -> ClientSessionList:
        """The client's 50 Sessions of latest activity, closed ones too."""
        async with _reading("all", "client_list"):
            page = await self._sessions.newest(
                SessionFilter(client_ids=[client.client_id]),
                limit=CLIENT_LIST_LIMIT + 1,
            )
            listed = page[:CLIENT_LIST_LIMIT]
            found = await self._steps.summaries([r.session_id for r in listed])
            sessions = []
            for record in listed:
                steps = found[record.session_id]
                state, _reason = _state(record, steps)
                sessions.append(
                    ClientSessionSummary(
                        session_id=record.session_id,
                        title=record.title,
                        state=state,
                        agents=_agents(steps),
                        created_at=record.opened_at,
                        updated_at=record.last_activity_at,
                    )
                )
        return ClientSessionList(
            sessions=sessions, has_more=len(page) > CLIENT_LIST_LIMIT
        )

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
        questions = await self._client_questions(steps)
        state, reason = _state(record, steps)
        return SessionStatus(
            session_id=session_id,
            title=record.title,
            state=state,
            reason=reason,
            agents=_agents(steps),
            created_at=record.opened_at,
            updated_at=record.last_activity_at,
            history=[
                self._history_entry(step, questions.get(step.step_id)) for step in steps
            ],
        )

    async def _client_questions(
        self, steps: Sequence[StepRecord]
    ) -> dict[str, Question]:
        """The question each of these Steps waits on its client for, by step id. One
        that was answered since the Step was read is left out."""
        waiting = [step for step in steps if step.state == "waiting_on_client"]
        if not waiting:
            return {}
        return await self._approval.pending_from_agent(
            waiting[0].session_id, [step.step_id for step in waiting]
        )

    async def _step(
        self, session_id: str, step_id: str, client: ClientIdentity
    ) -> SessionStepStatus:
        await self._owned(session_id, client)
        step = await self._steps.get(session_id, step_id)
        if step is None:
            raise _error("step_not_found", "Step not found")
        questions = await self._client_questions([step])
        state, reason = released(step)
        return SessionStepStatus(
            step_id=step.step_id,
            text=step.prompt,
            agent_id=step.agent_id,
            agent_name=step.agent_name,
            state=state,
            reason=reason,
            reply=step.result,
            reply_files=list(step.reply_files),
            sent_at=step.sent_at,
            replied_at=replied_at(step),
            error=step_error(step),
            question=_client_question(questions.get(step_id)),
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

            async def write(change: Change) -> _Ended:
                # Read again: an answer may have started the call since.
                current = await self._unended(change, session_id, step_id)
                return await self._end(change, session_id, current, outcome)

            try:
                ended = await self._events.commit(session_id, write)
            except Lost:
                self._dropped(session_id, "cancel", "lost", step_id=step_id)
            except Exception as exc:
                raise self._dropped(
                    session_id, "cancel", "failed", exc, step_id=step_id
                ) from None
            else:
                self._approval.unwatch(session_id, step_id)
                self._stop([ended])
        return await self.step(session_id, step_id, client=client)

    async def close(self, session_id: str, *, client: ClientIdentity) -> SessionClosed:
        async with _reading(session_id, "close"):
            record = await self._owned(session_id, client)
        return await self._close(record)

    async def delete(
        self, session_id: str, *, client: ClientIdentity
    ) -> SessionDeleted:
        async with _reading(session_id, "delete"):
            await self._owned(session_id, client)
        return await self._delete(session_id)

    async def _delete(self, session_id: str) -> SessionDeleted:
        """Delete the Session and every record of it, then stop its calls and
        delete its Files' bytes."""

        async def write(
            change: Change,
        ) -> tuple[list[OpenStep], list[AgentCall], list[str]]:
            unended = await self._steps.unended(change, session_id)
            await self._sessions.delete(change, session_id)
            await self._steps.delete(change, session_id)
            waiting = await self._execution.delete(change, session_id)
            await self._approval.delete(change, session_id)
            file_ids = await self._files.delete(change, session_id)
            await change.delete_log()
            return unended, waiting, file_ids

        try:
            unended, waiting, file_ids = await self._events.commit(session_id, write)
        except Lost:
            # Another delete committed first.
            self._dropped(session_id, "delete", "lost")
            raise _error("session_not_found", "Session not found") from None
        except Exception as exc:
            raise self._dropped(session_id, "delete", "failed", exc) from None
        self._approval.unwatch(session_id)
        self._stop((step, None) for step in unended)
        for call in waiting:
            self._execution.cancel_remote(call)
        self._files.drop_soon(file_ids)
        return SessionDeleted(session_id=session_id)

    # -- the owner -----------------------------------------------------------

    async def list_for_owner(
        self,
        *,
        client_ids: list[str] | None,
        agent_ids: list[str] | None,
        rule_id: str | None,
        active_since: datetime | None,
        failed: bool,
        before: str | None,
    ) -> SessionListResponse:
        """The at most 100 Sessions that wait longest for the owner and are not
        among the newest, then the 100 of latest activity, all of them fitting what is
        given. With ``failed`` only those the usage counts as failed, for which it
        reads every Session that fits the rest. ``has_more`` when more fit than those
        newest. With ``before``, the cursor of an earlier answer, only the next 100."""
        async with _reading("all", "owner_list"):
            where = SessionFilter(
                client_ids=client_ids,
                session_ids=await self._steps.session_ids(
                    agent_ids=agent_ids, rule_id=rule_id
                ),
                active_since=active_since,
            )
            if failed:
                kept = [
                    record.session_id
                    async for record, steps in self._with_steps(where)
                    if session_failed(steps)
                ]
                where = replace(where, session_ids=frozenset(kept))
            return await self._list_for_owner(where, before)

    async def _with_steps(
        self, where: SessionFilter
    ) -> AsyncIterator[tuple[SessionRecord, list[StepSummary]]]:
        """Every Session that fits, once, with all its Steps, oldest first."""
        # The last activity only rises. So a Session that changes meanwhile moves to a
        # later page: it may come twice, but is never missed.
        seen: set[str] = set()
        after = None
        more = True
        while more:
            page = await self._sessions.oldest(where, limit=USAGE_CHUNK, after=after)
            more = len(page) == USAGE_CHUNK
            found = await self._steps.summaries([r.session_id for r in page])
            for record in page:
                after = record.last_activity_at, record.session_id
                if record.session_id not in seen:
                    seen.add(record.session_id)
                    yield record, found[record.session_id]

    async def usage_for_owner(self, time_zone: str) -> SessionUsage:
        """What the Sessions of the last 30 days came to, by the days of this zone.
        It is not one snapshot: a Session that changes meanwhile may count as before
        or after."""
        count = UsageCount(ZoneInfo(time_zone), utcnow())
        async with _reading("all", "owner_usage"):
            where = SessionFilter(active_since=count.since)
            async for record, steps in self._with_steps(where):
                count.add(record, steps)
        return count.usage()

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

    async def delete_for_owner(self, session_id: str) -> SessionDeleted:
        async with _reading(session_id, "owner_delete"):
            await self._any(session_id)
        return await self._delete(session_id)

    async def _list_for_owner(
        self, where: SessionFilter, before: str | None
    ) -> SessionListResponse:
        page = await self._sessions.newest(
            where, limit=LIST_LIMIT + 1, before=_after(before) if before else None
        )
        records = newest = page[:LIST_LIMIT]
        has_more = len(page) > LIST_LIMIT
        # When all fit in the newest, none that waits is missing there.
        if before is None and has_more:
            listed = {record.session_id for record in newest}
            records = [*await self._waiting_for_owner(listed, where), *newest]
        clients = await self._client_names(records)
        found = await self._steps.summaries([r.session_id for r in records])
        sessions = []
        for record in records:
            steps = found[record.session_id]
            state, reason = _state(record, steps)
            sessions.append(
                SessionSummary(
                    session_id=record.session_id,
                    client=clients[record.client_id],
                    client_label=record.client_label,
                    title=record.title,
                    agents=_agents(steps),
                    state=state,
                    reason=reason,
                    paused_agent_id=_paused_agent(steps),
                    conversation_id=None,
                    opened_at=record.opened_at,
                    last_activity_at=record.last_activity_at,
                    closed_at=record.closed_at,
                    total_steps=len(steps),
                    steps=_row_steps(steps),
                )
            )
        return SessionListResponse(
            sessions=sessions,
            has_more=has_more,
            total=await self._sessions.count(where),
            next_cursor=_cursor(newest[-1]) if has_more else None,
        )

    async def _waiting_for_owner(
        self, listed: set[str], where: SessionFilter
    ) -> list[SessionRecord]:
        """The at most 100 Sessions that wait longest for the owner, without the
        ``listed``. It reads on past the Questions of one Session, and past those of
        Sessions that do not fit, which a Question does not say."""
        found: list[SessionRecord] = []
        seen = list(listed)
        while page := await self._approval.waiting_sessions(
            limit=LIST_LIMIT, seen=seen
        ):
            seen += page
            found += await self._sessions.by_ids(page, where)
            if len(found) >= LIST_LIMIT:
                break
        return found[:LIST_LIMIT]

    async def _record_for_owner(self, session_id: str) -> SessionOwnerRecord:
        record = await self._any(session_id)
        steps = (await self._steps.summaries([session_id]))[session_id]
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
            question, step = await self._pending(session_id, question_id, "rule")
        if answer == "approve":
            await self._approve(question, step, resolver)
        else:
            await self._settle(question, answer, "denied", _REFUSED)
        return SessionQuestionAnswered(
            session_id=session_id, question_id=question_id, answer=answer
        )

    async def _pending(
        self, session_id: str, question_id: str, asked_by: Literal["rule", "agent"]
    ) -> tuple[Question, StepRecord]:
        """A pending Question that ``asked_by`` asked, with its Step."""
        question = await self._approval.get(session_id, question_id)
        if question is None or question.asked_by != asked_by:
            raise _error("question_not_found", "Question not found")
        step = await self._steps.get(session_id, question.step_id)
        if question.status != "pending" or step is None:
            raise self._not_pending()
        return question, step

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
        # Of the latest attempt: the commit may run more than once.
        call: AgentCall | None = None

        async def write(change: Change) -> AgentCall:
            nonlocal call
            await self._approval.answer(
                change, question, QuestionAnswer(decision="approve")
            )
            running = await self._run(change, step, call_id)
            call = await self._create_call(change, running, call_id, agent)
            return call

        try:
            created = await self._answered(question, write)
        except AppError:
            self._forget(call)
            raise
        self._execution.start(
            created, step.prompt, files=step.files, time_limit=step.time_limit_seconds
        )

    async def _run(self, change: Change, step: StepRecord, call_id: str) -> StepRecord:
        """Run the Step whose Question this commit answered, with its Event."""
        at = whole_ms(change.at)
        running = await self._steps.start(
            change, step.session_id, step.step_id, call_id=call_id
        )
        await self._step_event(change, running, at)
        await self._sessions.touch(change, step.session_id, at=at)
        return running

    async def _answered[T](
        self, question: Question, write: Callable[[Change], Awaitable[T]]
    ) -> T:
        """Commit an answer; 409 when another write ended the Question first."""
        ids = {"step_id": question.step_id}
        try:
            answered = await self._events.commit(question.session_id, write)
        except Lost:
            self._dropped(question.session_id, "answer", "lost", **ids)
            raise self._not_pending() from None
        except Exception as exc:
            raise self._dropped(
                question.session_id, "answer", "failed", exc, **ids
            ) from None
        # Before the call goes on, which may ask again.
        self._approval.unwatch(question.session_id, question.step_id)
        return answered

    async def _settle(
        self, question: Question, answer: Decision, state: StepState, error: CallError
    ) -> None:
        """Commit an answer that ends the Step, with no call."""

        async def write(change: Change) -> None:
            await self._approval.answer(
                change, question, QuestionAnswer(decision=answer)
            )
            waiting = OpenStep(question.step_id, None, "waiting_on_owner")
            await self._end_step(
                change, question.session_id, waiting, state, error=error
            )

        await self._answered(question, write)

    @staticmethod
    def _not_pending() -> AppError:
        return _error("question_not_pending", "The question is no longer pending")

    # -- a Step's pause, its end and the start pass ----------------------------

    async def task_named(self, call: AgentCall, progress: CallProgress) -> bool:
        """Store the task ids the running call's agent named. No Event: no state
        changes. False when the write failed and may be tried again, not when a
        cancel, a close or a delete came first."""
        ids = {"step_id": call.step_id, "call_id": call.call_id}
        try:
            await self._events.commit(
                call.session_id,
                lambda change: self._execution.keep_task(
                    change, call.call_id, progress
                ),
            )
        except Lost:
            self._dropped(call.session_id, "task_id", "lost", **ids)
        except Exception as exc:
            self._dropped(call.session_id, "task_id", "failed", exc, **ids)
            return False
        return True

    async def call_ended(self, call: AgentCall, outcome: CallOutcome) -> None:
        """The call's end and its Step's, or their pause for the agent's question,
        in one commit; one that does not succeed is dropped and logged. A lost
        condition means that a cancel, a close or a delete came first. After a
        failed commit the records stay running until one of those, or the next
        start pass, and the agent is not told: that start reads the task's own end.
        The bytes of the returned files go only when it was lost: a
        failed commit may have been stored. An end that this commit stored counts
        for the agent's totals when the call was sent."""
        ids = {"step_id": call.step_id, "call_id": call.call_id}
        name = "pause" if outcome.state == "waiting" else "end"
        question: Question | None = None
        counts = False
        try:
            question = await self._events.commit(
                call.session_id, lambda change: self._call_ended(change, call, outcome)
            )
        except Lost:
            self._dropped(call.session_id, name, "lost", **ids)
            await self._files.drop([file.file_id for file in outcome.files])
        except Exception as exc:
            self._dropped(
                call.session_id, name, "failed", exc, kept=outcome.files, **ids
            )
            return
        else:
            counts = question is None and _was_sent(call, outcome)
        if question is not None:
            self._approval.watch(question)
        elif outcome.task_open:
            # The agent would go on, or wait for an answer that no one will give.
            # Also when a cancel, a close or a delete committed first: it found no
            # call to stop.
            self._execution.cancel_remote(replace(call, task_id=outcome.task_id))
        if counts:
            await self._count(call, outcome)

    async def _count(self, call: AgentCall, outcome: CallOutcome) -> None:
        """Add the ended call to its agent's totals; a failure is only logged."""
        try:
            await self._counter.increment_agent_call_count(
                call.agent_id, success=outcome.state == "done"
            )
        except Exception as exc:
            logger.emit(
                E.AGENT_CALL_COUNT_FAILED,
                exc=exc,
                agent_id=log_id(call.agent_id),
                state=outcome.state,
            )

    async def _call_ended(
        self, change: Change, call: AgentCall, outcome: CallOutcome
    ) -> Question | None:
        """End the call's Step, or let it wait for the Question returned."""
        session_id, step_id, call_id = call.session_id, call.step_id, call.call_id
        if outcome.question is not None:
            asked = await self._approval.count_from_agent(change, session_id, step_id)
            if asked >= QUESTION_LIMIT:
                outcome = replace(outcome, state="failed", error=_TOO_MANY_QUESTIONS)
        if outcome.question is None or outcome.state != "waiting":
            running = OpenStep(step_id, call_id, "running")
            await self._end(change, session_id, running, outcome)
            return None
        at = whole_ms(change.at)
        question = await self._approval.ask_client(
            change,
            session_id=session_id,
            step_id=step_id,
            question=outcome.question,
            at=at,
        )
        await self._execution.pause(change, call_id, outcome)
        await self._call_event(change, step_id, call_id, "waiting")
        waiting = await self._steps.pause(change, session_id, step_id, call_id=call_id)
        await self._step_event(change, waiting, at, question)
        await self._sessions.touch(change, session_id, at=at)
        return question

    async def answer(
        self,
        session_id: str,
        question_id: str,
        body: SessionQuestionAnswer,
        *,
        client: ClientIdentity,
    ) -> SessionQuestionAnswered:
        """Take the client's answer to its agent's question, and send it as the next
        message of the same task. It is sent only after the commit that takes it,
        and never twice."""
        async with _reading(session_id, "answer"):
            await self._owned(session_id, client)
            question, step = await self._pending(session_id, question_id, "agent")
        answer = read_answer(question, body)
        call_id = step.call_id
        if call_id is None:
            # The Step was read before its call; an agent's question has one.
            raise self._not_pending()
        # Of the latest attempt: the commit may run more than once.
        call: AgentCall | None = None

        async def write(change: Change) -> AgentCall:
            nonlocal call
            await self._approval.answer(change, question, answer)
            call = await self._execution.resume(change, call_id)
            await self._call_event(change, step.step_id, call_id, "running")
            await self._run(change, step, call_id)
            return call

        try:
            resumed = await self._answered(question, write)
        except AppError:
            self._forget(call)
            raise
        self._execution.start(
            resumed,
            answer_message(
                answer,
                question_id=question_id,
                interaction_id=question.interaction_id,
                decision_ids=question.decision_ids,
            ),
            time_limit=step.time_limit_seconds,
        )
        return SessionQuestionAnswered(
            session_id=session_id, question_id=question_id, answer=body.answer
        )

    async def question_expired(
        self, *, session_id: str, step_id: str, question_id: str
    ) -> None:
        """The end of an unanswered Question and of its Step, in one commit. After
        a failed one the Question stays pending until something else ends it, or
        the next start."""

        async def write(change: Change) -> _Ended:
            step = await self._unended(change, session_id, step_id)
            error = _EXPIRED.get(step.state)
            if error is None:
                # The Step runs: its Question was answered.
                raise Lost
            outcome = CallOutcome(state="failed", error=error)
            return await self._end(
                change, session_id, step, outcome, expired=question_id
            )

        try:
            ended = await self._events.commit(session_id, write)
        except Lost:
            # The Question was answered, canceled or deleted at its limit.
            return
        except Exception as exc:
            self._dropped(session_id, "expire", "failed", exc, step_id=step_id)
        else:
            self._stop([ended])

    async def start_pass(self) -> None:
        """Go on with every call the last process left running: follow the agent's
        task in the background, or fail the call ``interrupted``, with its Step, when
        its record names no task. A failed read or commit stops the start."""
        count = followed = 0
        async for call in self._execution.unended():
            if call.task_id is not None:
                step = await self._steps.get(call.session_id, call.step_id)
                limit = step.time_limit_seconds if step is not None else None
                self._execution.recover(call, time_limit=limit)
                followed += 1
                continue
            running = OpenStep(call.step_id, call.call_id, "running")
            ids = {"step_id": call.step_id, "call_id": call.call_id}
            try:
                await self._events.commit(
                    call.session_id,
                    lambda change, call=call, running=running: self._end(
                        change,
                        call.session_id,
                        running,
                        interrupted(),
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
        logger.emit(E.STEP_START_PASS_FINISHED, interrupted=count, followed=followed)

    async def _end(
        self,
        change: Change,
        session_id: str,
        step: OpenStep,
        outcome: CallOutcome,
        *,
        expired: str | None = None,
        step_may_have_ended: bool = False,
    ) -> _Ended:
        """End a Step and what it has open: the Question it waits for, canceled or,
        when ``expired`` names it, expired; and its call. ``Lost`` when one has
        ended or is gone. ``_stop`` follows the commit."""
        call: AgentCall | None = None
        if step.state != "running":
            await self._approval.end(
                change,
                session_id=session_id,
                step_id=step.step_id,
                status="canceled" if expired is None else "expired",
                question_id=expired,
            )
        if step.call_id is not None:
            call = await self._execution.end(change, step.call_id, outcome)
            await self._call_event(change, step.step_id, step.call_id, outcome.state)
        for file in outcome.files:
            await self._files.add(
                change, session_id=session_id, file=file, step_id=step.step_id
            )
        try:
            await self._end_step(
                change,
                session_id,
                step,
                outcome.state,
                result=outcome.reply,
                files=outcome.files,
                error=outcome.error,
            )
        except Lost:
            # The start pass still ends a call whose Step another writer ended.
            if not step_may_have_ended:
                raise
        return step, call

    async def _end_step(
        self,
        change: Change,
        session_id: str,
        step: OpenStep,
        state: StepState,
        *,
        result: str | None = None,
        files: Sequence[SessionFile] = (),
        error: CallError | None = None,
    ) -> None:
        at = whole_ms(change.at)
        ended = await self._steps.end(
            change,
            session_id,
            step,
            state=state,
            result=result,
            reply_files=[file.model_dump() for file in files],
            error=error.to_doc() if error is not None else None,
            at=at,
        )
        await self._step_event(change, ended, at)
        await self._sessions.touch(change, session_id, at=at)

    async def _unended(self, change: Change, session_id: str, step_id: str) -> OpenStep:
        """The Step as this commit finds it; ``Lost`` when it ended or is gone."""
        unended = await self._steps.unended(change, session_id, step_id=step_id)
        if not unended:
            raise Lost
        return unended[0]

    async def _close(self, record: SessionRecord) -> SessionClosed:
        """End every Step that has not ended and then the Session, then stop the
        calls. A closed Session answers the same again."""
        session_id = record.session_id
        if record.status == "closed":
            return SessionClosed(session_id=session_id, status="closed")
        outcome = canceled("session_closed")

        async def write(change: Change) -> list[_Ended]:
            ended = [
                await self._end(change, session_id, step, outcome)
                for step in await self._steps.unended(change, session_id)
            ]
            closed = await self._sessions.close(
                change, session_id, at=whole_ms(change.at)
            )
            await change.event(
                record="session",
                record_id=session_id,
                state="closed",
                data=SessionClosedEvent(
                    session_id=session_id, closed_at=closed.closed_at
                ).model_dump(mode="json"),
            )
            return ended

        try:
            ended = await self._events.commit(session_id, write)
        except Lost:
            # Another close or a delete committed first.
            self._dropped(session_id, "close", "lost")
            async with _reading(session_id, "close"):
                stored = await self._any(session_id)
            return SessionClosed(session_id=session_id, status=stored.status)
        except Exception as exc:
            raise self._dropped(session_id, "close", "failed", exc) from None
        self._approval.unwatch(session_id)
        self._stop(ended)
        return SessionClosed(session_id=session_id, status="closed")

    # -- helpers ---------------------------------------------------------------

    @staticmethod
    def _closed() -> AppError:
        return _error("session_closed", "The session is closed")

    def _stop(self, ended: Iterable[_Ended]) -> None:
        """Stop the running calls of Steps that a commit ended, and tell the agents
        of those that waited."""
        for step, call in ended:
            if step.state == "running" and step.call_id is not None:
                self._execution.stop_call(step.call_id)
            elif step.state == "waiting_on_client" and call is not None:
                self._execution.cancel_remote(call)

    def _forget(self, call: AgentCall | None) -> None:
        """Drop the call of a commit that did not succeed, if it got that far."""
        if call is not None:
            self._execution.forget(call)

    async def _create_step(
        self, change: Change, step: StepRecord, agent: AgentInfo
    ) -> tuple[StepRecord, Question | None, AgentCall | None]:
        """Write a new Step with its Event and what its state needs: a running
        one its call, a waiting one its Question, a denied one its end."""
        at = step.sent_at
        if step.state == "denied":
            step = replace(step, error=_DENIED.to_doc(), finished_at=at)
        step = replace(step, seq=await self._step_event(change, step, at))
        await self._steps.create(change, step)
        if step.state == "waiting_on_owner":
            question = await self._approval.ask(
                change,
                session_id=step.session_id,
                step_id=step.step_id,
                text=call_question(
                    agent.name,
                    agent.agent_id,
                    step.skill_name,
                    step.skill_id,
                    files=step.files,
                ),
                at=at,
            )
            return step, question, None
        if step.call_id is None:
            return step, None, None
        call = await self._create_call(change, step, step.call_id, agent)
        return step, None, call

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
            started_at=whole_ms(change.at),
            sent_at=whole_ms(change.at),
        )
        await self._call_event(change, step.step_id, call_id, "running")
        # Last: ``create`` keeps the call in memory, and only a returned call can
        # be forgotten again.
        await self._execution.create(change, call)
        return call

    @staticmethod
    async def _call_event(
        change: Change, step_id: str, call_id: str, state: str
    ) -> None:
        await change.event(
            record="call",
            record_id=call_id,
            state=state,
            data={},
            step_id=step_id,
            client_request_id=step_id,
        )

    @staticmethod
    async def _step_event(
        change: Change, step: StepRecord, at: datetime, question: Question | None = None
    ) -> int:
        """The Step's Event: the frame its client's stream sends."""
        ended = step.finished_at is not None
        return await change.event(
            record="step",
            record_id=step.step_id,
            state=step.state,
            data=ended_frame(step) if ended else _open_frame(step, at, question),
            step_id=step.step_id,
            client_request_id=step.step_id,
        )

    def _dropped(
        self,
        session_id: str,
        change: str,
        why: str,
        exc: BaseException | None = None,
        *,
        kept: Sequence[SessionFile] = (),
        **ids: str,
    ) -> AppError:
        """Log a write that was not applied; the 503 for a failed one. ``ids``
        are the ``step_id`` and ``call_id`` of a write on one Step, and ``kept``
        the Files whose bytes stay, since the write may have been stored."""
        fields: dict[str, Any] = {name: log_id(value) for name, value in ids.items()}
        if kept:
            fields["file_ids"] = log_ids(file.file_id for file in kept)
        logger.emit(
            E.STEP_WRITE_DROPPED,
            exc=exc,
            session_id=log_id(session_id),
            change=change,
            why=why,
            **fields,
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

    async def _prior(
        self, request: SessionMessageRequest, client: ClientIdentity
    ) -> SessionMessageResponse | None:
        """The stored Step's receipt for a retried request id; else ``None``
        once the Session the send names is the caller's."""
        async with _reading(request.session_id or "new", "send"):
            stored = await self._steps.get_for_client(
                client.client_id, request.client_request_id
            )
            if stored is not None:
                return await self._retried(stored, request)
            if request.session_id is not None:
                await self._owned(request.session_id, client)
        return None

    async def _retried(
        self, stored: StepRecord, request: SessionMessageRequest
    ) -> SessionMessageResponse:
        """The stored Step's receipt. The retry names its Session; it may leave it
        out when the Step opened it."""
        if request.session_id is None:
            same_session = stored.opened_session
        else:
            same_session = request.session_id == stored.session_id
        if not same_session or stored.fingerprint != request_fingerprint(request):
            raise _error("request_conflict", FINGERPRINT_CONFLICT_ERROR)
        record = await self._sessions.get(stored.session_id)
        if record is None:
            raise _error("session_not_found", "Session not found")
        return self._receipt(record, stored)

    def _receipt(
        self, record: SessionRecord, step: StepRecord
    ) -> SessionMessageResponse:
        status: SessionReceiptStatus = "created" if step.opened_session else "accepted"
        state, _reason = released(step)
        tip = _NO_RESPONSE_TIPS.get(state, RECEIPT_TIP)
        return SessionMessageResponse(
            session_id=record.session_id,
            client_request_id=step.step_id,
            step_id=step.step_id,
            agent_id=step.agent_id,
            status=status,
            state=state,
            message=f"{_RECEIPT_MESSAGES[status]} {tip}",
            created_at=record.opened_at,
            updated_at=record.last_activity_at,
        )

    async def _opened(self, record: SessionRecord, request_id: str) -> SessionOpened:
        state, _reason = _state(record, await self._all_steps(record.session_id))
        return SessionOpened(
            session_id=record.session_id,
            client_request_id=request_id,
            state=state,
            created_at=record.opened_at,
            updated_at=record.last_activity_at,
        )

    @staticmethod
    def _history_entry(
        step: StepRecord, question: Question | None
    ) -> SessionHistoryEntry:
        state, reason = released(step)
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
            reply_files=list(step.reply_files),
            replied_at=replied_at(step),
            error=step_error(step),
            question=_client_question(question),
        )

    @staticmethod
    def _owner_step(
        step: StepRecord,
        times: tuple[datetime | None, datetime | None] | None,
        questions: Sequence[Question],
    ) -> SessionStep:
        state, reason = released(step)
        error = step_error(step)
        started_at, ended_at = times or (None, None)
        duration_ms = (
            int((ended_at - started_at - _waited(questions)).total_seconds() * 1000)
            if started_at is not None and ended_at is not None
            else None
        )
        return SessionStep(
            step_id=step.step_id,
            client_id=step.client_id,
            prompt=step.prompt,
            files=list(step.files),
            agent_id=step.agent_id,
            agent_name=step.agent_name,
            skill=step.skill_name,
            state=state,
            reason=reason,
            agent_message=error.agent_message if error is not None else None,
            result=step.result,
            reply_files=list(step.reply_files),
            sent_at=step.sent_at,
            started_at=started_at,
            finished_at=step.finished_at,
            duration_ms=duration_ms,
            questions=[_owner_question(q, step.client_id) for q in questions],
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
