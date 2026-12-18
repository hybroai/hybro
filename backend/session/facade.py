"""Session facade: a client sends, checks, and closes; the owner lists, reads
and closes.

A session sends each client message to one named agent through the
passthrough execution mode (no orchestrator model turns), records every turn
in a conversation container owned by the Session product, and lets the owner
decide agent interactions in the Hybro app. The client sees only the session
state; it never sees the container id. A client with the owner's grant also
sees and answers the session's permission question (``session.questions``);
every other question stays with the owner.

A session belongs to the client that opened it: only a request from that
client reaches it, and every other client gets "not found". The owner reaches
every session.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import TypeAdapter, ValidationError

from client.protocols import NO_TOKEN_CLIENT_ID, ClientIdentity
from common.dto import (
    AgentInfo,
    CancellationAck,
    CreateRoomRequest,
    ExecutionAck,
    ExecutionRequest,
    MembershipSeed,
    RoomMessageInfo,
    RunInfo,
)
from common.dto.hitl import ClientAnswerItem, ClientQuestion, held_for_client
from common.errors import AppError, FileStoragePlatformError, NotFoundError
from common.idempotency import (
    MAX_CLIENT_REQUEST_ID_LENGTH,
    normalize_client_request_id,
)
from common.observability import events as E
from common.observability import log_id
from common.protocols import (
    AgentNetworkTargetResolver,
    ExecutionEngine,
    HITLManager,
    RoomHistoryReader,
)
from common.utils.logger import get_logger
from common.utils.time import utcnow
from models.room import MAX_MESSAGE_LENGTH
from models.session import (
    RECEIPT_TIP,
    QuestionOutcome,
    SessionAgent,
    SessionClient,
    SessionClientQuestion,
    SessionClosed,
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
    SessionQuestionItemAnswer,
    SessionQuestionPassedOn,
    SessionQuestionReplied,
    SessionQuestionReply,
    SessionReceiptStatus,
    SessionState,
    SessionStatus,
    SessionStep,
    SessionStepError,
    SessionStepItem,
    SessionStepQuestion,
    SessionSteps,
    SessionStepStatus,
    SessionSummary,
)
from session.client_questions import QUESTIONS_UNAVAILABLE, ClientQuestions
from session.events import (
    SessionEventStream,
    Waiter,
    wait_for_signal,
)
from session.models import (
    HoldStart,
    RecordedStep,
    SessionRecord,
    SessionStepRecord,
    StepHold,
    new_session_id,
)
from session.owner_wait import OwnerWait
from session.projection import (
    CLIENT_CANCELED,
    denied_reason,
    final_message_id,
    resolve_state,
)
from session.protocols import (
    AnswerGrants,
    CallerCheck,
    ClientDirectory,
    ConversationWakeups,
    RoomManagement,
    RoomMessageStore,
    RoomRegistry,
    SessionAnswerInvalid,
    SessionContainerDeletion,
    SessionFiles,
    SessionOwner,
    SessionStore,
)
from session.questions import (
    CLIENTS_UNAVAILABLE,
    FAILED,
    NOT_GRANTED,
    NOT_PENDING,
    OWNER_ONLY,
    UNCONFIRMED,
    PermissionQuestions,
)
from session.rule_question import step_question_id
from session.steps import (
    duration_ms,
    finished_at,
    label_skill,
    step_ended,
    step_questions,
)
from session.waiter import CorrelatedOutcome, SessionWaiter

logger = get_logger(__name__)

# The engine's 409 acks carry no error code; the fingerprint conflict is
# recognised by its fixed text (conversation runtime) and pinned by a test.
FINGERPRINT_CONFLICT_ERROR = (
    "The client_request_id was already used for a different request"
)
_RECEIPT_MESSAGES: dict[str, str] = {
    "created": "Created.",
    "accepted": "Received.",
}
_ROOM_NAME_WORDS = 8
_ROOM_NAME_MAX = 80
_TITLE_MAX = 120
_LIST_LIMIT = 100
# The cancellation cause closing a session gives its question or run, so a
# Step it ended is told apart from one the owner stopped or rejected earlier.
_CLOSE_CAUSE = "room_closed"
# A close still pending this long after it began is finished by the sweep; a
# close in progress has finished its cancels by then.
CLOSE_FINISH_AFTER_SECONDS = 60
# Sessions the sweep finishes per cycle.
CLOSE_FINISH_PAGE = 50
# A delete still pending this long after it began is finished by the sweep.
DELETE_FINISH_AFTER_SECONDS = 60
DELETE_FINISH_PAGE = 50
_DELETE_INCOMPLETE = (
    "The session is not deleted yet; retry the delete, or Hybro finishes it"
)
# A step's files together, at most what the call's materializer sends raw.
MAX_STEP_FILES_BYTES = 25 * 1024 * 1024
_FILE_NOT_FOUND = ("file_not_found", "A file of this step is not a file of the session")
_FILES_TOO_LARGE = (
    "request_rejected",
    "The step's files are larger than 25 MiB together",
)
_FILE_TOO_LARGE = ("file_too_large", "The file is larger than 5 MiB.")
_FILE_STORE_UNAVAILABLE = (
    "file_store_unavailable",
    "The file could not be stored; retry shortly.",
)
_RESULTS_UNAVAILABLE = (
    "results_unavailable",
    "The step results could not be read; retry shortly.",
)
# The settlement statuses whose Run's result a step reads; a budget_exhausted
# Run publishes "failed".
_RESULT_SETTLEMENTS = frozenset({"completed", "failed"})


def _error(code: str, message: str) -> AppError:
    return AppError(message, code=code)


PASS_ON_UNAVAILABLE = (
    "pass_on_unavailable",
    "Hybro cannot read the question; retry shortly.",
)
REPLY_UNAVAILABLE = (
    "reply_unavailable",
    "Hybro cannot take the reply right now; retry with the same reply_id.",
)
# Execution's reply outcomes that refuse the reply, by error code.
_REPLY_REFUSALS: dict[str, tuple[str, str]] = {
    "conflict": (
        "request_conflict",
        "This reply_id was used for another reply.",
    ),
    "not_found": ("question_not_found", "Question not found"),
    "not_held": ("question_not_held", "The question is not held for this client."),
    "not_pending": NOT_PENDING,
    "busy": (
        "question_busy",
        "The step is still being processed; retry shortly.",
    ),
    "not_granted": NOT_GRANTED,
    "grant_unavailable": CLIENTS_UNAVAILABLE,
    "limit": (
        "reply_limit_reached",
        "The question has had as many replies as it may take.",
    ),
}


def _replied_in_latest_round(
    outcome: CorrelatedOutcome,
    interaction_id: str,
    action: str,
    row: ClientQuestion | None,
) -> bool:
    """Whether the question's latest reply is in its latest recorded round.

    The record says so; when it was lost, the reply's binding does.
    """
    if action == "replied":
        return True
    if row is None or row.reply_round is None:
        return False
    latest = max(outcome.client_question_rounds.get(interaction_id, 0), row.round)
    return row.reply_round == latest


def _state_value(run: RunInfo) -> str:
    return str(getattr(run.state, "value", run.state))


class SessionFacade:
    def __init__(
        self,
        *,
        store: SessionStore,
        rooms: RoomManagement,
        registry: RoomRegistry,
        history: RoomHistoryReader,
        messages: RoomMessageStore,
        engine: ExecutionEngine,
        approvals: HITLManager,
        waiter: SessionWaiter,
        clients: ClientDirectory,
        grants: AnswerGrants,
        containers: SessionContainerDeletion,
        wakeups: ConversationWakeups,
        files: SessionFiles,
        owner_wait: OwnerWait,
        now: Callable[[], datetime] = utcnow,
        id_factory: Callable[[], str] = new_session_id,
        monotonic: Callable[[], float] = time.monotonic,
        stream_wait: Waiter = wait_for_signal,
    ) -> None:
        self._store = store
        self._rooms = rooms
        self._registry = registry
        self._history = history
        self._messages = messages
        self._engine = engine
        self._approvals = approvals
        self._waiter = waiter
        self._clients = clients
        self._containers = containers
        self._wakeups = wakeups
        self._files = files
        self._owner_wait = owner_wait
        self._monotonic = monotonic
        self._stream_wait = stream_wait
        self._questions = PermissionQuestions(
            approvals=approvals, grants=grants, waiter=waiter
        )
        self._client_questions = ClientQuestions(approvals=approvals, grants=grants)
        self._now = now
        self._id_factory = id_factory

    # -- Client --------------------------------------------------------------

    async def open(
        self,
        request: SessionOpenRequest,
        *,
        owner: SessionOwner,
        client: ClientIdentity,
    ) -> SessionOpened:
        """Open a session before its first step; a retry returns the same one.

        The record is reserved under the creation index first and the
        container created second, so a retry completes a crashed open. The
        container is named after the title, else the client's label.
        """
        client_request_id = _validated_request_id(request.client_request_id)
        label = _opening_label(request.client_label, client)
        now = self._now()
        record = await self._store.reserve(
            SessionRecord(
                session_id=self._id_factory(),
                owner_user_id=owner.user_id,
                client_id=client.client_id,
                client_label=label,
                title=_title(request.title or ""),
                creation_request_id=client_request_id,
                opened_without_step=True,
                agent_questions=request.agent_questions,
                opened_at=now,
                last_activity_at=now,
            )
        )
        # The reserved record may be an earlier one; it must be this client's,
        # and opened by an open, not by a first send of the same request id.
        if not _reaches(record, owner, client) or record.deleting_at is not None:
            raise _error("session_not_found", "Session not found")
        if not record.opened_without_step:
            raise _error("request_conflict", FINGERPRINT_CONFLICT_ERROR)
        if (
            "agent_questions" in request.model_fields_set
            and record.agent_questions != request.agent_questions
        ):
            raise _error("request_conflict", FINGERPRINT_CONFLICT_ERROR)
        if record.status != "closed":
            record = await self._ensure_container(
                record, owner, client, record.title or ""
            )
        latest = await self._store.latest_step(record.session_id)
        resolved = await self._resolved_steps(record, latest, None)
        state, _reason, _waiting = _session_state(record, resolved)
        return SessionOpened(
            session_id=record.session_id,
            client_request_id=client_request_id,
            agent_questions=record.agent_questions,
            state=state,
            created_at=record.opened_at,
            updated_at=self._updated_at(record, resolved),
        )

    async def send(
        self,
        request: SessionMessageRequest,
        *,
        owner: SessionOwner,
        client: ClientIdentity,
        resolver: AgentNetworkTargetResolver,
    ) -> SessionMessageResponse:
        client_request_id = _validated_request_id(request.client_request_id)
        text = _validated_text(request.text)
        agent = await _resolve_agent(resolver, request.agent_id, request.subnet_id)
        opening_granted = await self._opening_grant(request, client)
        record = await self._session_for_send(
            request, owner, client, client_request_id, text
        )
        # A replay computes the kinds again while the existing Run keeps its
        # own; an opening send reuses the grant read before its write.
        client_question_kinds = await self._questions.client_question_kinds(
            record, client, granted=opening_granted
        )
        record = await self._ensure_container(record, owner, client, text)
        conversation_id = record.conversation_id
        assert conversation_id is not None
        # A retry of a recorded step replays it; it is not a new send. Steps
        # of one session run at once, so nothing waits for another step.
        record, recorded = await self._recorded_step(record, client_request_id)
        await self._check_step_files(
            conversation_id, request.files, replay=recorded is not None
        )

        seq_before = await self._waiter.latest_seq(conversation_id)
        execution_request = ExecutionRequest(
            conversation_id=conversation_id,
            sender_id=owner.user_id,
            sender_name=record.client_label or client.name,
            # The chat send shape; the server assigns the message id.
            message={
                "conversation_id": conversation_id,
                "message_id": "",
                "message_type": "user",
                "message_content": {"message_text": text},
            },
            # On every send, a replay's too: the ids are part of the request's
            # fingerprint, so a replay without them would conflict.
            inline_file_ids=request.files or None,
            client_request_id=client_request_id,
            mode="passthrough",
            agent_scope={"source": "mention", "agent_ids": [request.agent_id]},
            client_question_kinds=client_question_kinds,
            # On every send, a replay's too: they are part of the fingerprint.
            skill_id=request.skill_id,
            time_limit_seconds=request.time_limit_seconds,
        )
        ack = await self._engine.execute(execution_request)
        if not ack.success:
            raise self._refused(ack)
        if not ack.message_id:
            raise _error("execution_error", "The message was not recorded")

        # Only the engine call that created the message may start its run, so
        # only it asks the owner's check rules; a repeat reads the stored step.
        new = ack.should_start_orchestration
        if recorded is not None:
            # The engine replays a recorded step; no run starts unless the
            # engine stored the message only now.
            if new:
                # The session was read before the engine call; a delete that
                # began meanwhile gets no Run.
                await self._refuse_if_deleted(record.session_id)
                hold = recorded.hold or await self._ask_rules(
                    record, execution_request, agent, text
                )
                recorded = await self._start_or_hold(
                    record, execution_request, ack, request.agent_id, recorded, hold
                )
            return await self._earlier_receipt(record, recorded, request.agent_id)
        hold = (
            await self._ask_rules(record, execution_request, agent, text)
            if new
            else None
        )
        # A replay of a request this session never recorded (its first session
        # write failed) may already have run; its own first send read a log
        # position no record kept, so read from the start of the log.
        after = seq_before if new else 0
        written = await self._record_step_or_start(
            record,
            execution_request,
            ack,
            SessionStepRecord(
                session_id=record.session_id,
                step_id=client_request_id,
                user_message_id=ack.message_id,
                agent_id=request.agent_id,
                client_id=client.client_id,
                sent_at=self._now(),
                event_seq=after,
                hold=hold,
            ),
        )
        # No session read back: read it again; gone means deleted meanwhile.
        current = written.session or await self._store.get(record.session_id)
        if current is None:
            # Only this send's step is left of it; it goes, and no Run starts.
            await self._store.delete(record.session_id)
            raise _error("session_not_found", "Session not found")
        if current.deleting_at is not None:
            # The delete removes the step with the session's others.
            raise _error("session_not_found", "Session not found")
        record = current
        # The send that starts the step can still lose its record to a faster
        # replay of the same request.
        step = written.step
        if new:
            step = await self._start_or_hold(
                record, execution_request, ack, request.agent_id, step, hold
            )
        if written.created:
            # After the run starts: a failed name must not stop the step.
            record = await self._name_by_first_step(record, text)
        if not written.created:
            # Report the recorded step, not this send's view of the log.
            return await self._earlier_receipt(record, step, request.agent_id)

        # The receipt returns at once; the client queries for the responses.
        outcome = await self._waiter.scan(
            conversation_id, client_request_id, after=after
        )
        state, _reason = self._step_state(step, outcome, closed=False)
        return self._receipt(
            record,
            client_request_id,
            request.agent_id,
            status=_receipt_status(record, client_request_id),
            state=state,
        )

    async def _ask_rules(
        self,
        record: SessionRecord,
        request: ExecutionRequest,
        agent: AgentInfo,
        text: str,
    ) -> StepHold | None:
        """What the owner's check rules make of a new call; None to allow it."""
        assert request.client_request_id is not None
        return await self._owner_wait.ask(
            record,
            step_id=request.client_request_id,
            agent=agent,
            text=text,
            files=bool(request.inline_file_ids),
            start=HoldStart(
                skill_id=request.skill_id,
                time_limit_seconds=request.time_limit_seconds,
                client_question_kinds=request.client_question_kinds,
            ),
        )

    async def _start_or_hold(
        self,
        record: SessionRecord,
        request: ExecutionRequest,
        ack: ExecutionAck,
        agent_id: str,
        step: SessionStepRecord,
        hold: StepHold | None,
    ) -> SessionStepRecord:
        """Start the Run of an allowed step, or act on its hold instead; the
        step as it then stands. Its agent joins the room either way."""
        assert ack.message_id is not None
        if hold is None and step.hold is None:
            self._owner_wait.start_allowed(request, ack)
            stopped = await self._stop_then_accept(
                record, agent_id, step.step_id, ack.message_id
            )
            return stopped or step
        try:
            current, latest = await self._owner_wait.begin(
                record,
                step.model_copy(update={"user_message_id": ack.message_id}),
                hold,
            )
        except Exception:
            # The send fails while its hold may go on.
            await self._accept_agent(record, agent_id)
            raise
        if current is None or current.deleting_at is not None or latest is None:
            raise _error("session_not_found", "Session not found")
        if current.status == "closed":
            raise _error("session_closed", "The session is closed")
        await self._accept_agent(record, agent_id)
        return latest

    async def _refuse_if_deleted(self, session_id: str) -> None:
        current = await self._store.get(session_id)
        if current is None or current.deleting_at is not None:
            raise _error("session_not_found", "Session not found")

    async def _check_step_files(
        self, conversation_id: str, files: list[str] | None, *, replay: bool
    ) -> None:
        """Each file is a ready file of this Session's container, and together
        they fit the call's materializer. The refusal never names the id.

        A replay is not checked again: the engine replays the message it
        stored, files and all."""
        if replay:
            return
        total = 0
        for file_id in files or []:
            stored = await self._files.get_for_room_file(conversation_id, file_id)
            if stored is None:
                raise _error(*_FILE_NOT_FOUND)
            total += int(stored.get("size_bytes") or 0)
        if total > MAX_STEP_FILES_BYTES:
            raise _error(*_FILES_TOO_LARGE)

    async def add_file(
        self,
        session_id: str,
        *,
        content: bytes,
        file_name: str,
        content_type: str | None,
        owner: SessionOwner,
        client: ClientIdentity,
    ) -> SessionFile:
        """Store one file in the client's Session for its steps to point at.

        The file goes into the Session's container, created first if an open
        left none. There is no idempotency key: a retry stores a second copy,
        and a copy no step points at is removed by the daily sweep after a
        day. The store sanitizes the name and normalizes the MIME type.
        """
        record = await self._reachable(session_id, owner, client)
        if record.status == "closed":
            raise _error("session_closed", "The session is closed")
        try:
            record = await self._ensure_container(
                record, owner, client, record.title or ""
            )
        except AppError:
            raise
        except Exception as exc:
            raise self._file_add_failed(record, exc) from exc
        assert record.conversation_id is not None
        try:
            stored = await self._files.upload(
                file_bytes=content,
                filename=file_name,
                owner_id=owner.user_id,
                conversation_id=record.conversation_id,
                content_type=content_type,
            )
        except FileStoragePlatformError as exc:
            if exc.status_code == 413:
                raise _error(*_FILE_TOO_LARGE) from exc
            if exc.status_code == 409:
                # The room is being deleted, a write lease was lost, or the
                # upload could not be finalized: only the record tells which.
                await self._refuse_if_gone(record, exc)
            raise self._file_add_failed(record, exc) from exc
        except Exception as exc:
            raise self._file_add_failed(record, exc) from exc
        return SessionFile(
            file_id=stored.file_id,
            name=stored.file_name,
            mime_type=stored.mime_type,
            size_bytes=stored.size_bytes,
        )

    async def _refuse_if_gone(self, record: SessionRecord, cause: Exception) -> None:
        """``session_not_found`` when the Session is gone or deleting. A failed
        read is the 503, logged once with the store's error in its chain."""
        try:
            current = await self._store.get(record.session_id)
        except Exception as exc:
            raise self._file_add_failed(record, exc) from exc
        if current is None or current.deleting_at is not None:
            raise _error("session_not_found", "Session not found") from cause

    @staticmethod
    def _file_add_failed(record: SessionRecord, exc: Exception) -> AppError:
        logger.emit(
            E.SESSION_FILE_ADD_FAILED,
            exc=exc,
            session_id=log_id(record.session_id),
        )
        return _error(*_FILE_STORE_UNAVAILABLE)

    async def _name_by_first_step(
        self, record: SessionRecord, text: str
    ) -> SessionRecord:
        """Name a session the open route opened without a title by its first
        recorded step; a session from before titles keeps none."""
        if not record.opened_without_step or record.title is not None:
            return record
        title = _title(text)
        if title is None:
            return record
        try:
            named = await self._store.set_title_if_unset(record.session_id, title)
        except Exception as exc:
            logger.emit(
                E.SESSION_TITLE_SET_FAILED,
                exc=exc,
                session_id=log_id(record.session_id),
            )
            return record
        return named or record

    async def check(
        self, session_id: str, *, owner: SessionOwner, client: ClientIdentity
    ) -> SessionStatus:
        record = await self._reachable(session_id, owner, client)
        status = await self._client_status(record)
        if record.agent_questions == "client":
            if status.state not in (
                "working",
                "waiting_on_owner",
                "waiting_on_client",
            ):
                return status
            steps = await self._store.steps(record.session_id)
            runs = await self._active_runs(record)
            run_ids = [run.run_id for run in runs]
            questions = await self._client_questions.read(
                record,
                steps,
                client=client,
                run_ids=run_ids,
                held_seen=await self._held_question_ids(record, steps),
                step_agents=await self._question_agents(record, steps, runs=runs),
            )
            return status.model_copy(update={"questions": questions})
        if status.state != "waiting_on_owner":
            return status
        # Without the grant nothing more is read.
        if not await self._questions.shown_to(client):
            return status
        try:
            steps = await self._store.steps(record.session_id)
        except Exception as exc:
            logger.emit(
                E.SESSION_QUESTIONS_READ_FAILED,
                exc=exc,
                session_id=log_id(record.session_id),
            )
            return status
        names = {agent.agent_id: agent.name for agent in status.agents}
        question = await self._question(record, steps, names)
        if question is None:
            return status
        return status.model_copy(update={"question": question})

    async def step_status(
        self,
        session_id: str,
        step_id: str,
        *,
        owner: SessionOwner,
        client: ClientIdentity,
    ) -> SessionStepStatus:
        record = await self._reachable(session_id, owner, client)
        step = await self._session_step(record, step_id)
        status, _outcome = await self._step_status(
            record, step, client, read_questions=True
        )
        return status

    async def cancel_step(
        self,
        session_id: str,
        step_id: str,
        *,
        owner: SessionOwner,
        client: ClientIdentity,
    ) -> SessionStepStatus:
        """Cancel one step of the client's session.

        The engine cancels by message alone, so the message comes only from
        the stored step. It is called only while the step reads working or
        waiting on the owner and no question of its Run was canceled: a step
        that ended, or whose question the owner canceled, keeps what it reads.
        The step is marked canceled by its client only when the engine applied
        the cancel, or by the sweep when an approved step's cancel was lost
        before any Run existed (then a client that got an error here later
        reads the step canceled by its client). A step already marked whose
        Run has not settled is asked for again (the engine's cancel is
        idempotent), so a retry recovers a cancel that failed after the mark.

        A step that waits for the owner's answer to a check rule has no Run:
        its wait ends instead, and the engine is never asked: a wait that ended
        without an approval made no Run. When the answer came first, the step
        keeps what the answer made of it, and an approved one is canceled as
        any other.
        An approved step whose start is not confirmed is first marked as asked
        to cancel (``OwnerWait.cancel_requested``), so the sweep never starts
        it when this cancel is lost; the step's state does not read that mark.
        """
        record = await self._reachable(session_id, owner, client)
        step = await self._session_step(record, step_id)
        status, outcome = await self._step_status(record, step, client)
        if record.status == "closed" or outcome.settlement is not None:
            return status
        if step.hold is not None and step.hold.state == "waiting":
            step = await self._cancel_waiting(record, step)
            status, outcome = await self._step_status(record, step, client)
        if _never_ran(step) or (
            step.client_canceled_at is None
            and (
                status.state not in ("working", "waiting_on_owner", "waiting_on_client")
                or outcome.question_canceled
            )
        ):
            return status
        hold = step.hold
        if hold is not None and hold.state == "approved" and hold.open:
            step = await self._request_cancel(record, step)
        try:
            ack = await self._cancel_step_run(record, step, owner)
        except NotFoundError:
            if outcome.seen:
                # Nothing runs for the step any more.
                return status
            # No Run and no start yet: its send may not have scheduled it.
            # Mark first, then ask again: a send that schedules in between
            # is found by the second cancel, or reads the mark after
            # scheduling and cancels its own step (``_stop_if_canceled``).
            step = await self._mark_canceled(
                record, step, failure="The step could not be canceled"
            )
            try:
                await self._cancel_step_run(record, step, owner)
            except NotFoundError:
                pass
        else:
            if _cancel_applied(ack):
                step = await self._mark_canceled(record, step)
        status, _outcome = await self._step_status(record, step, client)
        return status

    async def _cancel_waiting(
        self, record: SessionRecord, step: SessionStepRecord
    ) -> SessionStepRecord:
        try:
            return await self._owner_wait.cancel_waiting(record, step)
        except Exception as exc:
            logger.emit(
                E.SESSION_STEP_CANCEL_FAILED,
                exc=exc,
                session_id=log_id(record.session_id),
                step_id=log_id(step.step_id),
            )
            raise _error("execution_error", "The step could not be canceled") from exc

    async def _request_cancel(
        self, record: SessionRecord, step: SessionStepRecord
    ) -> SessionStepRecord:
        try:
            return await self._owner_wait.cancel_requested(step)
        except Exception as exc:
            # The engine was not asked. A mark stored before a failed read
            # back stays, and the sweep ends the step for its client when no
            # start or Run exists.
            logger.emit(
                E.SESSION_STEP_CANCEL_FAILED,
                exc=exc,
                session_id=log_id(record.session_id),
                step_id=log_id(step.step_id),
            )
            raise _error("execution_error", "The step could not be canceled") from exc

    async def _cancel_step_run(
        self, record: SessionRecord, step: SessionStepRecord, owner: SessionOwner
    ) -> bool | CancellationAck:
        """The engine's cancel of a step for its client; NotFoundError passes."""
        assert record.conversation_id is not None
        try:
            return await self._engine.cancel(
                record.conversation_id,
                step.user_message_id,
                requested_by_user_id=owner.user_id,
                cause="user_requested",
            )
        except NotFoundError:
            raise
        except Exception as exc:
            logger.emit(
                E.SESSION_STEP_CANCEL_FAILED,
                exc=exc,
                session_id=log_id(record.session_id),
                step_id=log_id(step.step_id),
            )
            raise _error("execution_error", "The step could not be canceled") from exc

    async def _mark_canceled(
        self,
        record: SessionRecord,
        step: SessionStepRecord,
        *,
        failure: str = "The step was canceled but not marked",
    ) -> SessionStepRecord:
        try:
            return (
                await self._store.mark_step_canceled(
                    record.session_id, step.step_id, self._now()
                )
                or step
            )
        except Exception as exc:
            # The cancel stands; only its label is lost: the step reads its
            # Run's cause instead of its client's.
            logger.emit(
                E.SESSION_STEP_CANCEL_FAILED,
                exc=exc,
                session_id=log_id(record.session_id),
                step_id=log_id(step.step_id),
            )
            raise _error("execution_error", failure) from exc

    async def _stop_then_accept(
        self,
        record: SessionRecord,
        agent_id: str,
        step_id: str,
        message_id: str,
    ) -> SessionStepRecord | None:
        """After scheduling: stop the step if the session closed or its client
        canceled it, then add its agent to the room.

        A closed session gets no new member. Any other failure fails the send
        while its Run may go on, so the agent is still added.
        """
        closed = False
        try:
            await self._refuse_if_closed(record, message_id)
            return await self._stop_if_canceled(record, step_id, message_id)
        except AppError as exc:
            # A closed or deleted session gets no new member.
            closed = exc.code in ("session_closed", "session_not_found")
            raise
        finally:
            if not closed:
                await self._accept_agent(record, agent_id)

    async def _stop_if_canceled(
        self, record: SessionRecord, step_id: str, message_id: str
    ) -> SessionStepRecord | None:
        """Cancel the step this send started if its client canceled it before.

        The client's cancel marks the step, then asks the engine; this send
        schedules the step, then reads it. One of the two sees the other.
        Returns the stored step when it is marked.
        """
        try:
            stored = await self._store.step(record.session_id, step_id)
        except Exception:
            # Unknown whether the client canceled it: the send fails, so its
            # step does not run on either. The read's own error is raised.
            await self._cancel_own_step(record, step_id, message_id, strict=False)
            raise
        if stored is None or stored.client_canceled_at is None:
            return None
        # The client was told the step is canceled: a Run left going is an
        # error, not a receipt.
        await self._cancel_own_step(record, step_id, message_id, strict=True)
        return stored

    async def _cancel_own_step(
        self,
        record: SessionRecord,
        step_id: str,
        message_id: str,
        *,
        strict: bool,
    ) -> None:
        """Cancel the step this send started for its client.

        A failure is logged; with ``strict`` it also fails the send.
        """
        assert record.conversation_id is not None
        try:
            await self._engine.cancel(
                record.conversation_id,
                message_id,
                requested_by_user_id=record.owner_user_id,
                cause="user_requested",
            )
        except NotFoundError:
            pass
        except Exception as exc:
            logger.emit(
                E.SESSION_STEP_CANCEL_FAILED,
                exc=exc,
                session_id=log_id(record.session_id),
                step_id=log_id(step_id),
            )
            if strict:
                raise _error(
                    "execution_error", "The step could not be canceled"
                ) from exc

    async def _answer_record(
        self,
        session_id: str,
        request: SessionQuestionAnswer,
        *,
        owner: SessionOwner,
        client: ClientIdentity,
    ) -> SessionRecord:
        """Load the Session an answer names, before the grant where it may.

        An items body or a body that names a person needs the opted-in kind
        first. Otherwise the grant is read first, except that a failed read
        still loads the Session so an opted-in answer can decide per question.
        """
        if request.items is not None or request.by_person is not None:
            try:
                record = await self._reachable(session_id, owner, client)
            except AppError:
                raise SessionAnswerInvalid(["answer"]) from None
            if record.agent_questions != "client":
                raise SessionAnswerInvalid(["answer"])
            return record
        grant_error = False
        try:
            granted = await self._questions.granted(client)
        except AppError:
            grant_error = True
            granted = False
        try:
            record = await self._reachable(session_id, owner, client)
        except AppError:
            if grant_error:
                raise _error(*CLIENTS_UNAVAILABLE) from None
            raise
        if record.agent_questions != "client":
            if grant_error:
                raise _error(*CLIENTS_UNAVAILABLE)
            if not granted:
                raise _error(*NOT_GRANTED)
        return record

    async def answer(
        self,
        session_id: str,
        question_id: str,
        request: SessionQuestionAnswer,
        *,
        owner: SessionOwner,
        client: ClientIdentity,
    ) -> SessionQuestionAnswered:
        """Answer the session's question.

        On a Session that did not opt in the grant is read first and the body
        is today's approve/refuse, so a client without the grant learns nothing
        about the session. On an opted-in Session an items or person-mark body
        is refused on any other Session before the grant, a held question is
        passed on and answered by Execution, and a check rule's ask needs the
        mark.
        """
        record = await self._answer_record(
            session_id, request, owner=owner, client=client
        )
        if record.status == "closed":
            raise _error("session_closed", "The session is closed")
        if not record.conversation_id:
            raise _error("session_not_found", "Session not found")
        steps = await self._store.steps(record.session_id)
        if record.agent_questions == "client":
            return await self._answer_opted_in(
                record,
                question_id,
                request,
                steps,
                owner=owner,
                client=client,
            )
        return await self._questions.answer(
            record,
            question_id,
            request.answer,
            message_ids=_message_ids(steps),
            owner=owner,
            client=client,
        )

    async def _answer_question_lookup(
        self,
        record: SessionRecord,
        steps: list[SessionStepRecord],
        question_id: str,
        *,
        client: ClientIdentity,
    ) -> tuple[
        SessionClientQuestion | None,
        SessionStepRecord | None,
        str | None,
        bool | None,
    ]:
        """The client's read, then the log and grant when the read drops it."""
        run_ids = await self._active_run_ids(record)
        read = await self._client_questions.read_with_grant(
            record,
            steps,
            client=client,
            run_ids=run_ids,
            held_seen=await self._held_question_ids(record, steps),
        )
        found = next(
            (
                question
                for question in read.questions
                if question.question_id == question_id
            ),
            None,
        )
        if found is None and read.grant_unknown:
            raise _error(*CLIENTS_UNAVAILABLE)
        if found is not None:
            return found, None, None, None
        granted = await self._questions.granted(client)
        step, outcome, needs_grant = await self._question_record(
            record,
            steps,
            question_id,
            unavailable=QUESTIONS_UNAVAILABLE,
            allow_owner_answered=True,
        )
        if step is None:
            if outcome == "not_pending":
                if not granted:
                    raise _error(*NOT_GRANTED)
                raise _error(*NOT_PENDING)
            raise _error("question_not_found", "Question not found")
        if outcome not in {"held", "passed_on"}:
            # Replied, so no longer pending. A held question is never
            # published, so its log has no ``hitl_request`` and the refusal is
            # 409 for every kind; the grant check covers only a question whose
            # log does show one.
            if needs_grant and not granted:
                raise _error(*NOT_GRANTED)
            raise _error(*NOT_PENDING)
        if needs_grant and not granted:
            raise _error(*NOT_GRANTED)
        return None, step, outcome, granted

    async def _answer_opted_in(  # noqa: C901
        self,
        record: SessionRecord,
        question_id: str,
        request: SessionQuestionAnswer,
        steps: list[SessionStepRecord],
        *,
        owner: SessionOwner,
        client: ClientIdentity,
    ) -> SessionQuestionAnswered:
        """An answer on an opted-in Session, resolved in the client's read."""
        items = _typed_answer_items(request.items)
        by_person = _person_mark(request.by_person)
        message_ids = _message_ids(steps)
        is_rule = await self._questions.is_rule_ask(
            record, question_id, message_ids=message_ids
        )
        if is_rule:
            if items is not None:
                raise SessionAnswerInvalid(["items"])
            if by_person is not True:
                raise SessionAnswerInvalid(["by_person"])
            if not await self._questions.granted(client):
                raise _error(*NOT_GRANTED)
            return await self._questions.answer(
                record,
                question_id,
                request.answer,
                message_ids=message_ids,
                owner=owner,
                client=client,
                answered_by_person=True,
            )
        found, _step, _outcome, granted = await self._answer_question_lookup(
            record, steps, question_id, client=client
        )
        if found is not None and found.kind == "permission":
            # A permission question needs the grant now; a failed read is 503.
            if granted is None:
                granted = await self._questions.granted(client)
            if not granted:
                raise _error(*NOT_GRANTED)
        return await self._answer_with_execution(
            record,
            question_id,
            request,
            items,
            by_person,
            granted=granted,
            owner=owner,
            client=client,
        )

    async def _answer_with_execution(  # noqa: C901
        self,
        record: SessionRecord,
        question_id: str,
        request: SessionQuestionAnswer,
        items: list[SessionQuestionItemAnswer] | None,
        by_person: bool,
        *,
        granted: bool | None,
        owner: SessionOwner,
        client: ClientIdentity,
    ) -> SessionQuestionAnswered:
        """Hand the typed answer to Execution, which passes on then answers."""
        assert record.conversation_id is not None
        session_ref = log_id(record.session_id)
        question_ref = log_id(question_id)
        client_ref = log_id(client.client_id)
        outcome = await self._approvals.answer_client_question(
            record.conversation_id,
            question_id,
            items=(
                None
                if items is None
                else [
                    ClientAnswerItem(item_id=item.item_id, value=item.value)
                    for item in items
                ]
            ),
            answer=request.answer,
            responder_id=owner.user_id,
            answered_by_client_id=client.client_id,
            answered_by_person=by_person,
            granted=granted,
        )
        if outcome == "answered":
            logger.emit(
                E.SESSION_QUESTION_ANSWERED,
                session_id=session_ref,
                question_id=question_ref,
                client_id=client_ref,
                **(
                    {"items_answered": len(items)}
                    if items is not None
                    else {"answer": request.answer}
                ),
            )
            return SessionQuestionAnswered(
                session_id=record.session_id,
                question_id=question_id,
                answer=request.answer,
                items_answered=len(items) if items is not None else None,
            )
        if outcome == "owner_only":
            raise _error(*OWNER_ONLY)
        if outcome == "not_granted":
            raise _error(*NOT_GRANTED)
        if outcome == "grant_unavailable":
            raise _error(*CLIENTS_UNAVAILABLE)
        if outcome == "not_pending":
            raise _error(*NOT_PENDING)
        if outcome == "not_found":
            raise _error("question_not_found", "Question not found")
        if outcome == "invalid_items":
            raise SessionAnswerInvalid(["items"])
        if outcome == "invalid_answer":
            raise SessionAnswerInvalid(["answer"])
        if outcome == "busy":
            raise _error(
                "question_busy",
                "The step is still being processed; retry shortly.",
            )
        if outcome == "pass_on_pending":
            raise _error(
                "pass_on_pending",
                "Hybro is publishing the question; check the step and retry.",
            )
        if outcome == "pass_on_unavailable":
            raise _error(
                "pass_on_unavailable",
                "Hybro is shutting down; retry shortly.",
            )
        if outcome == "pass_on_failed":
            raise _error(
                "pass_on_failed",
                "The pass on may not have been applied. Check the step.",
            )
        if outcome == "store_unavailable":
            raise _error(
                "pass_on_unavailable",
                "Hybro cannot reach its store; retry shortly.",
            )
        if outcome == "unconfirmed":
            raise _error(*UNCONFIRMED)
        raise _error(*FAILED)

    async def pass_on(
        self,
        session_id: str,
        question_id: str,
        *,
        owner: SessionOwner,
        client: ClientIdentity,
    ) -> SessionQuestionPassedOn:
        """Release a held question to the owner; a repeat returns the receipt."""
        record = await self._reachable(session_id, owner, client)
        if record.agent_questions != "client":
            raise _error(
                "questions_not_held",
                "This session's questions wait for the owner.",
            )
        steps = await self._store.steps(record.session_id)
        run_ids = await self._active_run_ids(record)
        read = await self._client_questions.read_with_grant(
            record,
            steps,
            client=client,
            run_ids=run_ids,
            held_seen=await self._held_question_ids(record, steps),
        )
        found = next(
            (
                question
                for question in read.questions
                if question.question_id == question_id
            ),
            None,
        )
        if found is None and read.grant_unknown:
            raise _error(*CLIENTS_UNAVAILABLE)
        step: SessionStepRecord | None = None
        if found is not None:
            if found.status == "with_owner":
                raise _error(
                    "question_not_held",
                    "The question is not held for this client.",
                )
            if found.status == "passed_on":
                step = next(
                    (item for item in steps if item.step_id == found.step_id), None
                )
                if step is None:
                    raise _error("question_not_found", "Question not found")
                result = await self._approvals.forward_agent_question(
                    record.conversation_id or "", question_id
                )
                return await self._passed_on_outcome(record, step, question_id, result)
            step = next((item for item in steps if item.step_id == found.step_id), None)
            outcome = "held"
        else:
            step, outcome, _needs_grant = await self._question_record(
                record,
                steps,
                question_id,
                unavailable=PASS_ON_UNAVAILABLE,
            )
        if record.status == "closed" and not await self._question_published(
            record, steps, question_id, unavailable=PASS_ON_UNAVAILABLE
        ):
            raise _error("session_closed", "The session is closed")
        if step is None:
            raise _error("question_not_found", "Question not found")
        if outcome == "with_owner":
            raise _error(
                "question_not_held", "The question is not held for this client."
            )
        result = await self._approvals.forward_agent_question(
            record.conversation_id or "", question_id
        )
        return await self._passed_on_outcome(record, step, question_id, result)

    async def reply(
        self,
        session_id: str,
        question_id: str,
        request: SessionQuestionReply,
        *,
        owner: SessionOwner,
        client: ClientIdentity,
    ) -> SessionQuestionReplied:
        """A client's reply to a held question, committed to the agent's call.

        The receipt means the reply is committed: it is sent at most once,
        and the Step fails if its delivery cannot be confirmed. A retry with
        the same ``reply_id`` and text gets the same receipt.
        """
        record = await self._reachable(session_id, owner, client)
        if record.status == "closed":
            raise _error("session_closed", "The session is closed")
        if not record.conversation_id:
            raise _error("session_not_found", "Session not found")
        if record.agent_questions != "client":
            raise _error(
                "questions_not_held",
                "This session's questions wait for the owner.",
            )
        steps = await self._store.steps(record.session_id)
        if await self._questions.is_rule_ask(
            record, question_id, message_ids=_message_ids(steps)
        ):
            raise _error(
                "question_not_held", "The question is not held for this client."
            )
        step = await self._reply_step(record, steps, question_id)
        try:
            granted: bool | None = await self._questions.granted(client)
        except AppError:
            # Logged by the read; only a permission or sign-in question needs
            # it, and Execution refuses those with 503.
            granted = None
        outcome = await self._approvals.reply_client_question(
            record.conversation_id,
            question_id,
            reply_id=request.reply_id,
            text=request.text,
            granted=granted,
        )
        if outcome == "replied":
            return SessionQuestionReplied(
                session_id=record.session_id,
                step_id=step.step_id,
                question_id=question_id,
                reply_id=request.reply_id,
                client_request_id=step.step_id,
            )
        raise _error(*_REPLY_REFUSALS.get(outcome, REPLY_UNAVAILABLE))

    async def _reply_step(
        self,
        record: SessionRecord,
        steps: list[SessionStepRecord],
        question_id: str,
    ) -> SessionStepRecord:
        """The Step that held the question: its ``held`` record is in the log
        before the hold, so a retry after the Step moved on finds it too."""
        assert record.conversation_id is not None
        if steps:
            outcomes = await self._waiter.outcomes(
                record.conversation_id,
                [step.step_id for step in steps],
                after=min(step.event_seq for step in steps),
            )
            for step in steps:
                outcome = outcomes.get(step.step_id)
                if outcome is not None and question_id in outcome.client_questions:
                    return step
            # A question of this Session that was never held is with the owner.
            run_ids = await self._active_run_ids(record)
            try:
                rows = await self._approvals.get_run_questions(
                    record.conversation_id, run_ids
                )
            except Exception as exc:
                logger.emit(
                    E.SESSION_QUESTIONS_READ_FAILED,
                    exc=exc,
                    session_id=log_id(record.session_id),
                )
                raise _error(*REPLY_UNAVAILABLE) from exc
            message_ids = {step.user_message_id for step in steps}
            if any(
                row.interaction_id == question_id and row.user_message_id in message_ids
                for row in rows
            ):
                raise _error(
                    "question_not_held", "The question is not held for this client."
                )
        raise _error("question_not_found", "Question not found")

    async def _question_record(  # noqa: C901
        self,
        record: SessionRecord,
        steps: list[SessionStepRecord],
        question_id: str,
        *,
        unavailable: tuple[str, str],
        allow_owner_answered: bool = False,
    ) -> tuple[SessionStepRecord | None, str, bool]:
        """The Step whose ``client_question`` records name this question,
        and whether the question needs the permission grant."""
        if not record.conversation_id or not steps:
            return None, "not_found", False
        outcomes = await self._waiter.outcomes(
            record.conversation_id,
            [step.step_id for step in steps],
            after=min(step.event_seq for step in steps),
        )

        async def question_row():
            run_ids = list(
                dict.fromkeys(
                    [
                        *await self._active_run_ids(record),
                        *[
                            outcome.run_id
                            for outcome in outcomes.values()
                            if outcome.run_id is not None
                        ],
                    ]
                )
            )
            try:
                rows = await self._approvals.get_run_questions(
                    record.conversation_id, run_ids
                )
            except Exception as exc:
                logger.emit(
                    E.SESSION_QUESTIONS_READ_FAILED,
                    exc=exc,
                    session_id=log_id(record.session_id),
                )
                raise _error(*unavailable) from exc
            return next(
                (item for item in rows if item.interaction_id == question_id), None
            )

        asked_question = None
        for step in steps:
            outcome = outcomes.get(step.step_id)
            if outcome is None:
                continue
            asked_question = asked_question or outcome.questions.get(question_id)
            if question_id not in outcome.client_questions:
                continue
            return (
                step,
                outcome.client_questions[question_id],
                asked_question is not None and asked_question.prompt_type == "approval",
            )
        row = await question_row()
        if row is not None and len(set(row.member_kinds)) > 1:
            # A mixed-kind interaction surfaces to the owner; the client never
            # reads or acts on it.
            return None, "not_found", False
        if row is not None and not held_for_client(
            row.member_kinds, row.run_client_question_kinds
        ):
            if not (
                allow_owner_answered and set(row.member_kinds) == {"policy_decision"}
            ):
                return None, "not_found", False
        if asked_question is not None and (
            asked_question.prompt_type == "approval"
            and asked_question.source in {"system", "agent"}
        ):
            return None, "not_pending", False
        return None, "not_found", False

    def _passed_on(
        self, record: SessionRecord, step_id: str, question_id: str
    ) -> SessionQuestionPassedOn:
        return SessionQuestionPassedOn(
            session_id=record.session_id,
            step_id=step_id,
            question_id=question_id,
            client_request_id=step_id,
        )

    async def _passed_on_outcome(
        self,
        record: SessionRecord,
        step: SessionStepRecord,
        question_id: str,
        outcome: str,
    ) -> SessionQuestionPassedOn:
        if outcome == "passed_on":
            logger.emit(
                E.SESSION_QUESTION_PASSED_ON,
                session_id=log_id(record.session_id),
                question_id=log_id(question_id),
                step_id=log_id(step.step_id),
            )
            return self._passed_on(record, step.step_id, question_id)
        if outcome == "busy":
            raise _error(
                "question_busy",
                "The step is still being processed; retry shortly.",
            )
        if outcome == "pending":
            raise _error(
                "pass_on_pending",
                "Hybro is publishing the question; check the step and retry.",
            )
        if outcome == "unavailable":
            raise _error(
                "pass_on_unavailable",
                "Hybro is shutting down; retry shortly.",
            )
        if outcome == "store_unavailable":
            raise _error(
                "pass_on_unavailable",
                "Hybro cannot reach its store; retry shortly.",
            )
        if outcome == "not_held":
            raise _error(
                "question_not_held", "The question is not held for this client."
            )
        if outcome == "failed":
            raise _error(
                "pass_on_failed",
                "The pass on may not have been applied. Check the step.",
            )
        raise _error(
            "question_not_pending",
            "The question is no longer waiting for an answer. Check the session.",
        )

    async def close(
        self, session_id: str, *, owner: SessionOwner, client: ClientIdentity
    ) -> SessionClosed:
        return await self._close(await self._reachable(session_id, owner, client))

    async def follow(
        self,
        session_id: str,
        *,
        after: int,
        still_current: CallerCheck,
        owner: SessionOwner,
        client: ClientIdentity,
    ) -> SessionEventStream:
        """Open the client's event stream of its Session, after ``after``.

        The Session must be this client's, and ``after`` at most the
        container's latest seq (``cursor_ahead`` otherwise: ids come from
        this log, which is never renumbered while the Session exists). The
        stream is returned unstarted; nothing is read until it runs.
        ``still_current`` re-checks the caller on each heartbeat.
        """
        record = await self._reachable(session_id, owner, client)
        latest = (
            await self._waiter.latest_seq(record.conversation_id)
            if record.conversation_id
            else 0
        )
        if after > latest:
            raise _error(
                "cursor_ahead", "The cursor is past the end of this session's events"
            )

        async def read_record() -> SessionRecord | None:
            return await self._store.get(record.session_id)

        async def read_step(step_id: str) -> SessionStepRecord | None:
            return await self._store.step(record.session_id, step_id)

        async def read_ended(
            current: SessionRecord, step: SessionStepRecord, until: int
        ) -> tuple[SessionStepStatus, CorrelatedOutcome]:
            return await self._step_status(current, step, client, until=until)

        async def read_questions(
            request_id: str,
        ) -> list[SessionClientQuestion] | None:
            current = await self._store.get(record.session_id)
            step = await self._store.step(record.session_id, request_id)
            if current is None or step is None or current.agent_questions != "client":
                return None
            runs = await self._active_runs(current)
            return await self._client_questions.read(
                current,
                [step],
                client=client,
                run_ids=[run.run_id for run in runs],
                held_seen=await self._held_question_ids(current, [step]),
                step_agents=await self._question_agents(current, [step], runs=runs),
            )

        async def idle(conversation_id: str) -> bool:
            # Pending is read before the Runs, as the close reads them.
            pending = self._engine.pending_orchestration_message_ids(conversation_id)
            runs = await self._engine.get_runs_for_room(conversation_id)
            # A terminal Run whose run_settled is not in the log yet: its
            # Step's ended event is still to come.
            return (
                not pending
                and not runs
                and not await self._engine.has_settling_runs(conversation_id)
            )

        return SessionEventStream(
            session_id=record.session_id,
            client_id=client.client_id,
            after=after,
            read_record=read_record,
            read_step=read_step,
            read_ended=read_ended,
            idle=idle,
            read_questions=read_questions,
            events=self._waiter.events,
            wakeups=self._wakeups,
            still_current=still_current,
            clock=self._monotonic,
            wait=self._stream_wait,
        )

    def _wake_streams(self, record: SessionRecord) -> None:
        """Wake the Session's event streams in this process; best effort.

        A close or a delete with no open Step appends nothing to the log, so
        nothing else wakes them; a stream not woken sees it at its next
        heartbeat.
        """
        if not record.conversation_id:
            return
        try:
            self._wakeups.wake(record.conversation_id)
        except Exception as exc:
            logger.emit(
                E.SESSION_EVENTS_WAKE_FAILED,
                exc=exc,
                session_id=log_id(record.session_id),
            )

    # -- Owner ---------------------------------------------------------------

    async def close_for_owner(
        self, session_id: str, *, owner: SessionOwner
    ) -> SessionClosed:
        return await self._close(await self._owned(session_id, owner))

    # -- Close -----------------------------------------------------------------

    async def finish_closes(self, *, limit: int = CLOSE_FINISH_PAGE) -> int:
        """Finish closes a crash or a failed cancel left pending.

        Reads one bounded page of closed sessions whose close has been pending
        for ``CLOSE_FINISH_AFTER_SECONDS``, oldest first, and cancels their
        steps again. Returns how many closes finished; a session whose close
        fails again stays pending for the next cycle.
        """
        before = self._now() - timedelta(seconds=CLOSE_FINISH_AFTER_SECONDS)
        finished = 0
        for record in await self._store.closes_pending(before=before, limit=limit):
            try:
                if await self._finish_close(record):
                    finished += 1
                    continue
            except Exception as exc:
                logger.emit(
                    E.SESSION_CLOSE_FINISH_FAILED,
                    exc=exc,
                    session_id=log_id(record.session_id),
                )
            # Retry it after the others, so failing closes do not fill every
            # page.
            await self._mark_close_pending(record.session_id)
        return finished

    async def _mark_close_pending(self, session_id: str) -> None:
        """Mark a closed session's close pending from now; best effort."""
        try:
            await self._store.mark_close_pending(session_id, self._now())
        except Exception as exc:
            logger.emit(
                E.SESSION_CLOSE_FINISH_FAILED, exc=exc, session_id=log_id(session_id)
            )

    async def _close(self, record: SessionRecord) -> SessionClosed:
        """Mark the session closed, then cancel every step.

        Marking first refuses every later send; a send that recorded its step
        before the mark and after this close read the steps cancels its own
        step (``_refuse_if_closed``). A close of a closed session cancels the
        steps again while its close is pending.
        """
        if record.status != "closed":
            closed = await self._store.mark_closed(record.session_id, self._now())
            # None: another close marked it first; read the marker it set.
            record = closed or await self._store.get(record.session_id) or record
            self._wake_streams(record)
        if record.close_pending_at is not None:
            try:
                await self._finish_close(record)
            except Exception as exc:
                # The session is closed; the sweep finishes the cancels.
                logger.emit(
                    E.SESSION_CLOSE_FINISH_FAILED,
                    exc=exc,
                    session_id=log_id(record.session_id),
                )
        return SessionClosed(session_id=record.session_id, status="closed")

    async def _finish_close(self, record: SessionRecord) -> bool:
        """Cancel the session's steps; clear the marker when all succeeded."""
        assert record.close_pending_at is not None
        if not await self._stop_steps(record):
            return False
        await self._store.clear_close_pending(
            record.session_id, expected=record.close_epoch
        )
        # A stream that read the record before this landed waits for the
        # finished close; with no Step left nothing else wakes it.
        self._wake_streams(record)
        return True

    async def _stop_steps(self, record: SessionRecord) -> bool:
        """Cancel every step without a terminal outcome with the close cause.

        The steps are those whose message triggers an active Run, and those
        whose orchestration task runs or that are within their start grace and
        that their client did not cancel, and the Room's Runs and starts that
        have no step record. A step that waits for the owner is ended by
        ``OwnerWait``, and one whose wait ended has no Run to cancel, unless
        its message has one after all. A Run that is gone is skipped. A
        step with no Run that the engine does not find may still be starting
        in another process, so it keeps the close pending for the sweep, which
        reads it again after its grace. Returns whether the close is finished.
        """
        conversation_id = record.conversation_id
        if not conversation_id:
            return True
        finished = await self._owner_wait.stop(record)
        # Pending is read before the Runs: a task that ends between the two
        # reads has created its Run by then.
        pending = self._engine.pending_orchestration_message_ids(conversation_id)
        runs = await self._engine.get_runs_for_room(conversation_id)
        triggers = {run.trigger_message_id for run in runs if run.trigger_message_id}
        steps = await self._store.active_steps(
            record.session_id,
            user_message_ids=sorted(triggers | pending),
            sent_since=_grace_start(self._now(), self._waiter.start_grace_seconds),
        )
        # A step its client canceled is skipped unless its Run or its start
        # is still there: a cancel that failed after the mark left it going.
        message_ids = [
            step.user_message_id
            for step in steps
            if step.user_message_id in triggers | pending
            or (
                step.client_canceled_at is None
                and not (step.hold is not None and step.hold.ended)
            )
        ]
        # A Run, or a start of this Room, with no step record (its send's step
        # write failed) is canceled too.
        recorded = {step.user_message_id for step in steps}
        message_ids.extend(sorted((triggers | pending) - recorded))
        for message_id in message_ids:
            result = await self._cancel_for_close(record, message_id)
            if result in ("failed", "pending") or (
                result == "gone" and message_id not in triggers
            ):
                finished = False
        return finished

    async def _cancel_for_close(
        self, record: SessionRecord, message_id: str
    ) -> Literal["canceled", "pending", "gone", "failed"]:
        """Cancel one step's Run, or its start, with the close cause.

        The cancel by message also cancels the Run's questions with the cause,
        so the step reads ``closed``. ``pending``: the Run is claimed but its
        calls, questions or settlement are not finished yet; ``gone``: the
        engine has no Run and no start for the message; ``failed``: the
        cancel raised and was logged.
        """
        assert record.conversation_id is not None
        try:
            ack = await self._engine.cancel(
                record.conversation_id,
                message_id,
                requested_by_user_id=record.owner_user_id,
                cause=_CLOSE_CAUSE,
            )
        except (KeyError, NotFoundError):
            return "gone"
        except Exception as exc:
            logger.emit(
                E.SESSION_CLOSE_STEP_CANCEL_FAILED,
                exc=exc,
                session_id=log_id(record.session_id),
                user_message_id=log_id(message_id),
            )
            return "failed"
        if isinstance(ack, CancellationAck) and not ack.reconciled:
            return "pending"
        return "canceled"

    async def _refuse_if_closed(self, record: SessionRecord, message_id: str) -> None:
        """Cancel the step this send started if the session closed meanwhile.

        The close marks the session, then reads the pending starts; this send
        schedules its step (its start is pending from then on), then reads
        the session. One of the two sees the other, so the step never runs on
        in a closed session. A cancel that fails marks the close pending
        again for the sweep.
        """
        try:
            current = await self._store.get(record.session_id)
        except Exception:
            # Unknown whether a close came first: leave the sweep a marker
            # (a no-op while the session is open), then fail the send.
            await self._mark_close_pending(record.session_id)
            raise
        if current is None or current.deleting_at is not None:
            # Deleted or deleting: a delete closes first, so the close came
            # first. A delete still pending stops this step itself.
            await self._cancel_for_close(record, message_id)
            raise _error("session_not_found", "Session not found")
        if current.status != "closed":
            return
        if await self._cancel_for_close(current, message_id) in ("failed", "pending"):
            await self._mark_close_pending(current.session_id)
        raise _error("session_closed", "The session is closed")

    # -- Delete ----------------------------------------------------------------

    async def delete(
        self, session_id: str, *, owner: SessionOwner, client: ClientIdentity
    ) -> SessionDeleted:
        """Close the session, mark it deleting, then delete all its data.

        From the mark on, the session reads as gone everywhere but here. A
        delete that cannot finish yet (a Run still active, or the container's
        deletion refused) keeps the mark; a retry, or the sweep, finishes it.
        """
        return await self._delete(
            await self._reachable(session_id, owner, client, deleting=True)
        )

    async def delete_for_owner(
        self, session_id: str, *, owner: SessionOwner
    ) -> SessionDeleted:
        """Delete any client's session as the owner, like the client's delete."""
        return await self._delete(await self._owned(session_id, owner, deleting=True))

    async def _delete(self, record: SessionRecord) -> SessionDeleted:
        session_id = record.session_id
        if record.deleting_at is None:
            await self._close(record)
        marked = await self._store.mark_deleting(session_id, self._now())
        if marked is None:
            # Another delete finished it meanwhile.
            raise _error("session_not_found", "Session not found")
        self._wake_streams(marked)
        if not await self._finish_delete(marked):
            raise _error("session_delete_incomplete", _DELETE_INCOMPLETE)
        return SessionDeleted(session_id=session_id)

    async def finish_deletes(self, *, limit: int = DELETE_FINISH_PAGE) -> int:
        """Finish deletes a crash or a refusal left pending.

        Reads one bounded page of sessions deleting for
        ``DELETE_FINISH_AFTER_SECONDS``, oldest first. Returns how many
        finished; one that fails again moves behind the others.
        """
        before = self._now() - timedelta(seconds=DELETE_FINISH_AFTER_SECONDS)
        finished = 0
        for record in await self._store.deletes_pending(before=before, limit=limit):
            try:
                if await self._finish_delete(record):
                    finished += 1
                    continue
                logger.emit(
                    E.SESSION_DELETE_FINISH_FAILED,
                    session_id=log_id(record.session_id),
                )
            except Exception as exc:
                logger.emit(
                    E.SESSION_DELETE_FINISH_FAILED,
                    exc=exc,
                    session_id=log_id(record.session_id),
                )
            try:
                await self._store.mark_delete_pending(record.session_id, self._now())
            except Exception as exc:
                logger.emit(
                    E.SESSION_DELETE_FINISH_FAILED,
                    exc=exc,
                    session_id=log_id(record.session_id),
                )
        return finished

    async def _finish_delete(self, record: SessionRecord) -> bool:
        """Stop every step, then delete the container, the steps and the record.

        The container goes only when no step has an active Run or a start:
        its deletion cancels nothing, so a Run still going would write into
        a room being deleted. Returns whether the session is deleted.
        """
        assert record.deleting_at is not None
        conversation_id = record.conversation_id
        if conversation_id:
            if not await self._stop_steps(record):
                return False
            if self._engine.pending_orchestration_message_ids(
                conversation_id
            ) or await self._engine.get_runs_for_room(conversation_id):
                return False
            if not await self._containers.delete_container(
                conversation_id, deletion_id=f"session:{record.session_id}"
            ):
                return False
        await self._store.delete(record.session_id)
        return True

    async def list_for_owner(
        self, *, owner: SessionOwner, client_ids: list[str] | None = None
    ) -> SessionListResponse:
        """The owner's 100 most recently active sessions, plus the open ones
        waiting on the owner that fall outside them; with ``client_ids``, only
        those of these clients. ``has_more`` says more sessions match than the
        100."""
        if client_ids is not None:
            client_ids = list(dict.fromkeys(client_ids))
        open_rooms = await self._store.list_open_conversations(
            owner.user_id, client_ids=client_ids
        )
        # Read before the Runs: a task that ends between the reads has
        # created its Run by then.
        pending = self._engine.pending_orchestration_message_ids()
        runs = (
            await self._engine.get_runs_for_rooms(list(open_rooms))
            if open_rooms
            else {}
        )
        page = await self._store.list_for_owner(
            owner.user_id, _LIST_LIMIT + 1, client_ids=client_ids
        )
        # Cut before the waiting sessions are added: they come first.
        has_more = len(page) > _LIST_LIMIT
        records = await self._with_waiting(page[:_LIST_LIMIT], open_rooms, runs)
        clients = await self._client_names(records)
        statuses = await asyncio.gather(
            *(
                self._owner_record(
                    r, clients, runs.get(r.conversation_id or "", []), pending
                )
                for r in records
            )
        )
        return SessionListResponse(
            sessions=[
                SessionSummary(
                    session_id=record.session_id,
                    client=status.client,
                    client_label=record.client_label,
                    title=record.title,
                    agents=status.agents,
                    state=status.state,
                    paused_agent_id=status.paused_agent_id,
                    conversation_id=record.conversation_id,
                    opened_at=record.opened_at,
                    last_activity_at=status.last_activity_at,
                    closed_at=record.closed_at,
                )
                for record, status in zip(records, statuses, strict=True)
            ],
            has_more=has_more,
        )

    async def record_for_owner(
        self, session_id: str, *, owner: SessionOwner
    ) -> SessionOwnerRecord:
        record = await self._owned(session_id, owner)
        return await self._owner_record(record, await self._client_names([record]))

    async def steps_for_owner(
        self,
        session_id: str,
        *,
        owner: SessionOwner,
        limit: int | None = None,
        since: str | None = None,
    ) -> SessionSteps:
        """The session's Steps, oldest first, from one read of its log.

        Every Step; with ``limit``, the newest ``limit``; with ``since``, that
        Step and every later one (``step_not_found`` when the session has no
        such Step). The route never passes both. ``total_steps`` counts every
        Step, read after the page.
        """
        record = await self._owned(session_id, owner)
        anchored: list[SessionStepRecord] | None = None
        if since is not None:
            anchored = await self._store.steps_since(record.session_id, since)
            if anchored is None:
                raise _error("step_not_found", "Step not found")
        if not record.conversation_id:
            return SessionSteps(session_id=record.session_id)
        if anchored is not None:
            recorded = anchored
        elif limit is not None:
            recorded = await self._store.newest_steps(record.session_id, limit)
        else:
            recorded = await self._store.steps(record.session_id)
        total = await self._store.count_steps(record.session_id)
        if not recorded:
            return SessionSteps(session_id=record.session_id, total_steps=total)
        # The full read reads the whole log, as it always did; a page reads
        # from its oldest Step's position, where that Step's records begin.
        after = (
            0
            if since is None and limit is None
            else min(step.event_seq for step in recorded)
        )
        outcomes = await self._waiter.outcomes(
            record.conversation_id, [step.step_id for step in recorded], after=after
        )
        agents = await self._agents(record)
        names = {agent.agent_id: agent.name for agent in agents}
        messages = await self._request_messages(recorded, outcomes)
        run_questions = await self._run_questions(record, outcomes)
        closed = record.status == "closed"
        steps: list[SessionStep] = []
        for request in recorded:
            outcome = outcomes.get(request.step_id)
            user = messages.get(request.user_message_id)
            reply = messages.get(final_message_id(outcome) or "")
            state, reason = self._step_state(
                request,
                outcome or CorrelatedOutcome(),
                closed=closed and _ended_by_close(outcome),
            )
            agent_id = _target_agent(user)
            agent_name = names.get(agent_id) if agent_id else None
            label = _label(request, outcome)
            hold = request.hold
            steps.append(
                SessionStep(
                    step_id=request.step_id,
                    client_id=request.client_id,
                    prompt=_message_text(user),
                    agent_id=agent_id,
                    # An agent no longer in the room is named by its whole label.
                    agent_name=agent_name or label,
                    skill=label_skill(label, agent_name),
                    state=state,
                    reason=reason,
                    result=_message_text(reply) or None,
                    sent_at=(
                        user.created_at
                        if user is not None and user.created_at
                        else request.sent_at
                    ),
                    started_at=outcome.started_at if outcome is not None else None,
                    finished_at=finished_at(outcome)
                    # With no Run, when its hold ended it.
                    or (hold.changed_at if hold is not None and hold.ended else None),
                    duration_ms=duration_ms(outcome),
                    questions=self._with_client_questions(
                        outcome,
                        step_questions(outcome, ended=step_ended(state)),
                        run_questions,
                        state=state,
                        reason=reason,
                    ),
                )
            )
        return SessionSteps(
            session_id=record.session_id, steps=steps, total_steps=total
        )

    # -- Internals -------------------------------------------------------------

    async def _run_questions(
        self, record: SessionRecord, outcomes: dict[str, CorrelatedOutcome]
    ) -> dict[str, ClientQuestion]:
        """The Step's Run interactions for the owner's view; a failed read
        leaves the held questions listed from their records alone.

        A Step's Run id comes from its outcome too, so a question on an ended
        Step keeps its items.
        """
        if not record.conversation_id:
            return {}
        try:
            runs = await self._engine.get_runs_for_room(record.conversation_id)
            run_ids = list(
                dict.fromkeys(
                    [
                        *[run.run_id for run in runs],
                        *[
                            outcome.run_id
                            for outcome in outcomes.values()
                            if outcome.run_id
                        ],
                    ]
                )
            )
            listed = await self._approvals.get_run_questions(
                record.conversation_id, run_ids
            )
        except Exception as exc:
            logger.emit(
                E.SESSION_QUESTIONS_READ_FAILED,
                exc=exc,
                session_id=log_id(record.session_id),
            )
            return {}
        return {question.interaction_id: question for question in listed}

    @staticmethod
    def _with_client_questions(
        outcome: CorrelatedOutcome | None,
        questions: list[SessionStepQuestion],
        run_questions: dict[str, ClientQuestion],
        *,
        state: SessionState,
        reason: str | None,
    ) -> list[SessionStepQuestion]:
        """Add the questions the log has no ``hitl_request`` for.

        A held question reads ``with_client``; one a client canceled reads
        ``dropped``; any other ending leaves it ``unanswered``.
        """
        if outcome is None or not outcome.client_questions:
            return questions
        questions = [
            question.model_copy(update={"replies": row.reply_summaries})
            if (row := run_questions.get(question.question_id)) is not None
            and row.reply_summaries
            else question
            for question in questions
        ]
        seen = {question.question_id for question in questions}
        client_canceled = state == "failed" and reason == CLIENT_CANCELED
        ended = step_ended(state)
        if client_canceled:
            questions = [
                question.model_copy(update={"outcome": "dropped"})
                if question.question_id in outcome.client_questions
                and (asked := outcome.questions.get(question.question_id)) is not None
                and asked.status is None
                else question
                for question in questions
            ]
        added: list[SessionStepQuestion] = []
        for interaction_id, action in outcome.client_questions.items():
            if interaction_id in seen:
                continue
            row = run_questions.get(interaction_id)
            if _replied_in_latest_round(outcome, interaction_id, action, row):
                # Kept whatever follows: a result, a new question, a failure
                # or a cancel.
                outcome_value: QuestionOutcome = "replied"
            elif client_canceled:
                outcome_value = "dropped"
            elif ended:
                outcome_value = "unanswered"
            elif action == "held":
                outcome_value = "with_client"
            else:
                outcome_value = "pending"
            added.append(
                SessionStepQuestion(
                    question_id=interaction_id,
                    asked_by="agent",
                    items=(
                        [
                            SessionStepItem(label=item.label, text=item.text)
                            for item in row.items
                        ]
                        if row is not None
                        else []
                    ),
                    outcome=outcome_value,
                    replies=list(row.reply_summaries) if row is not None else [],
                )
            )
        return [*questions, *added]

    async def _request_messages(
        self,
        steps: list[SessionStepRecord],
        outcomes: dict[str, CorrelatedOutcome],
    ) -> dict[str, RoomMessageInfo]:
        """The session's client messages and final replies, by message id."""
        reply_ids = [
            reply_id
            for step in steps
            if (reply_id := final_message_id(outcomes.get(step.step_id))) is not None
        ]
        return {
            message.message_id: message
            for message in await self._history.get_messages_by_ids(
                list(
                    dict.fromkeys([step.user_message_id for step in steps] + reply_ids)
                )
            )
        }

    async def _with_waiting(
        self,
        records: list[SessionRecord],
        open_rooms: dict[str, str],
        runs: dict[str, list[RunInfo]],
    ) -> list[SessionRecord]:
        """Add open sessions waiting on the owner that fell outside the page.

        The page is the most recently active sessions, and a run parking on
        the owner does not touch the session record. Every active Run of the
        open rooms counts, not only each room's latest, and so does a step
        with no Run that waits for the owner's answer to a check rule.
        """
        listed = {record.session_id for record in records}
        waiting = [
            open_rooms[conversation_id]
            for conversation_id, room_runs in runs.items()
            if any(_state_value(run) == "awaiting_input" for run in room_runs)
            and conversation_id in open_rooms
        ]
        unlisted = [sid for sid in open_rooms.values() if sid not in listed]
        if unlisted:
            waiting += await self._store.sessions_waiting(unlisted, limit=_LIST_LIMIT)
        missing = [sid for sid in dict.fromkeys(waiting) if sid not in listed]
        found = await asyncio.gather(*(self._store.get(sid) for sid in missing))
        # A session can start deleting after the open rooms were read.
        return [
            record
            for record in found
            if record is not None and record.deleting_at is None
        ] + records

    async def _opening_grant(
        self, request: SessionMessageRequest, client: ClientIdentity
    ) -> bool | None:
        """The grant an opening opted-in send reads before any write."""
        if (
            request.session_id is None
            and (request.agent_questions or "owner") == "client"
        ):
            return await self._questions.granted(client)
        return None

    async def _session_for_send(
        self,
        request: SessionMessageRequest,
        owner: SessionOwner,
        client: ClientIdentity,
        client_request_id: str,
        text: str,
    ) -> SessionRecord:
        if request.session_id is None:
            label = _opening_label(request.client_label, client)
            record = await self._open(
                owner,
                client,
                label,
                client_request_id,
                text,
                request.agent_questions or "owner",
            )
            # The reserved record may be an earlier one; it must be this
            # client's too, and opened by a send, not by an open.
            if not _reaches(record, owner, client) or record.deleting_at is not None:
                raise _error("session_not_found", "Session not found")
            if record.opened_without_step:
                raise _error("request_conflict", FINGERPRINT_CONFLICT_ERROR)
            if (
                request.agent_questions is not None
                and record.agent_questions != request.agent_questions
            ):
                raise _error("request_conflict", FINGERPRINT_CONFLICT_ERROR)
        else:
            record = await self._reachable(request.session_id, owner, client)
            if (
                request.agent_questions is not None
                and record.agent_questions != request.agent_questions
            ):
                raise _error(
                    "request_rejected",
                    "agent_questions is fixed when the session opens and cannot change",
                )
        if record.status == "closed":
            raise _error("session_closed", "The session is closed")
        return record

    async def _open(
        self,
        owner: SessionOwner,
        client: ClientIdentity,
        label: str | None,
        client_request_id: str,
        text: str,
        agent_questions: Literal["owner", "client"],
    ) -> SessionRecord:
        now = self._now()
        return await self._store.reserve(
            SessionRecord(
                session_id=self._id_factory(),
                owner_user_id=owner.user_id,
                client_id=client.client_id,
                client_label=label,
                title=_title(text),
                creation_request_id=client_request_id,
                agent_questions=agent_questions,
                opened_at=now,
                last_activity_at=now,
            )
        )

    async def _owned(
        self, session_id: str, owner: SessionOwner, *, deleting: bool = False
    ) -> SessionRecord:
        """The owner's session; a deleting one reads as gone, except to the
        delete (``deleting``)."""
        record = await self._store.get(session_id)
        if (
            record is None
            or (record.deleting_at is not None and not deleting)
            or record.owner_user_id != owner.user_id
        ):
            raise _error("session_not_found", "Session not found")
        return record

    async def _reachable(
        self,
        session_id: str,
        owner: SessionOwner,
        client: ClientIdentity,
        *,
        deleting: bool = False,
    ) -> SessionRecord:
        """The session, if this client opened it; "not found" for any other.

        A deleting session reads as gone, except to the delete (``deleting``).
        """
        record = await self._store.get(session_id)
        if (
            record is None
            or not _reaches(record, owner, client)
            or (record.deleting_at is not None and not deleting)
        ):
            raise _error("session_not_found", "Session not found")
        return record

    async def _client_names(
        self, records: list[SessionRecord]
    ) -> dict[str, SessionClient]:
        ids = list(dict.fromkeys(_client_id(record) for record in records))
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

    async def _ensure_container(
        self,
        record: SessionRecord,
        owner: SessionOwner,
        client: ClientIdentity,
        text: str,
    ) -> SessionRecord:
        if record.conversation_id:
            return record
        room = await self._rooms.create_room(
            CreateRoomRequest(
                owner_id=owner.user_id,
                owner_name=owner.name or owner.user_id,
                room_name=_room_name(record.client_label or client.name, text),
                # Agents join the container only after an accepted send.
                membership_seed=MembershipSeed(mode="manual", agent_ids=[]),
                owner_product="session",
            )
        )
        current = await self._store.set_conversation_if_unset(
            record.session_id, room.conversation_id
        )
        if (
            current is None
            or current.deleting_at is not None
            or current.conversation_id != room.conversation_id
        ):
            # A concurrent request created the container first, or the
            # session was deleted meanwhile.
            try:
                await self._rooms.delete_room(room.conversation_id, owner.user_id)
            except Exception as exc:
                logger.emit(
                    E.SESSION_ORPHAN_CONTAINER_DELETE_FAILED,
                    exc=exc,
                    session_id=record.session_id,
                    conversation_id=room.conversation_id,
                )
        if current is None or current.deleting_at is not None:
            raise _error("session_not_found", "Session not found")
        return current

    async def _accept_agent(self, record: SessionRecord, agent_id: str) -> None:
        conversation_id = record.conversation_id
        assert conversation_id is not None
        try:
            members = await self._registry.get_room_agents(conversation_id)
            if agent_id not in members:
                # One atomic add: steps to two new agents at once keep both.
                await self._rooms.add_agent(conversation_id, agent_id)
        except Exception as exc:
            # The run is already scheduled; membership is presentation only.
            logger.emit(
                E.SESSION_MEMBER_ADD_FAILED,
                exc=exc,
                session_id=record.session_id,
                agent_id=agent_id,
            )

    async def _recorded_step(
        self, record: SessionRecord, client_request_id: str
    ) -> tuple[SessionRecord, SessionStepRecord | None]:
        """The recorded step of this request, if any, and the session as of it.

        A concurrent send of the same request that records it after this read
        is found by this send's own step write, which reports that step.
        """
        recorded = await self._store.step(record.session_id, client_request_id)
        if recorded is None:
            return record, None
        # The send that recorded the step may have moved the session since
        # this send read it, or failed before it did: writing the stored step
        # again moves the session to the step's time and reports it.
        written = await self._store.record_step(recorded)
        current = written.session or await self._store.get(record.session_id)
        if current is None:
            # Deleted meanwhile: the write stored the step again; it goes.
            await self._store.delete(record.session_id)
            raise _error("session_not_found", "Session not found")
        if current.deleting_at is not None:
            # The delete removes the step with the session's others.
            raise _error("session_not_found", "Session not found")
        return current, written.step

    async def _record_step_or_start(
        self,
        record: SessionRecord,
        execution_request: ExecutionRequest,
        ack: ExecutionAck,
        step: SessionStepRecord,
    ) -> RecordedStep:
        """Record the step; if the write fails, still start an allowed call.

        A call that is not allowed starts nothing. When the step was stored
        after all, the sweep goes on from its hold; when not, the engine's own
        sweep fails the message.
        """
        try:
            return await self._store.record_step(step)
        except Exception:
            if step.hold is not None:
                assert record.conversation_id is not None
                self._engine.release_unstarted(
                    record.conversation_id, step.user_message_id, step.step_id
                )
            elif ack.should_start_orchestration:
                # The message is stored; without a run it would stay processing.
                self._owner_wait.start_allowed(execution_request, ack)
                await self._stop_unrecorded_if_closed(record, ack)
            raise

    async def _stop_unrecorded_if_closed(
        self, record: SessionRecord, ack: ExecutionAck
    ) -> None:
        """After a failed step write, cancel the started step if the session
        closed meanwhile, as ``_refuse_if_closed`` does on the normal path.

        A close that read the pending starts before this send scheduled may
        not see the step, which has no record. The read and the cancel are
        best effort: the caller raises the write's own error, and a read that
        fails leaves the sweep a marker (a no-op while the session is open).
        """
        assert ack.message_id is not None
        try:
            await self._refuse_if_closed(record, ack.message_id)
        except AppError as exc:
            if exc.code in ("session_closed", "session_not_found"):
                # The step is canceled, or the close is pending again.
                return
            self._log_unrecorded_stop_failed(record, ack.message_id, exc)
        except Exception as exc:
            # The read failed; _refuse_if_closed marked the close pending.
            self._log_unrecorded_stop_failed(record, ack.message_id, exc)

    @staticmethod
    def _log_unrecorded_stop_failed(
        record: SessionRecord, message_id: str, exc: Exception
    ) -> None:
        logger.emit(
            E.SESSION_CLOSE_STEP_CANCEL_FAILED,
            exc=exc,
            session_id=log_id(record.session_id),
            user_message_id=log_id(message_id),
        )

    async def _earlier_receipt(
        self, record: SessionRecord, earlier: SessionStepRecord, agent_id: str
    ) -> SessionMessageResponse:
        """The receipt of a recorded step, read from its own log position."""
        assert record.conversation_id is not None
        outcome = await self._waiter.scan(
            record.conversation_id, earlier.step_id, after=earlier.event_seq
        )
        state, _reason = self._step_state(earlier, outcome, closed=False)
        return self._receipt(
            record,
            earlier.step_id,
            agent_id,
            status=_receipt_status(record, earlier.step_id),
            state=state,
        )

    @staticmethod
    def _refused(ack: ExecutionAck) -> AppError:
        """The error for an engine refusal; another 409 is ``request_rejected``."""
        message = ack.error or "The message was not accepted"
        if ack.status_code == 409 and message == FINGERPRINT_CONFLICT_ERROR:
            return _error("request_conflict", message)
        if ack.status_code == 404:
            return _error("not_found", message)
        if 400 <= ack.status_code < 500:
            return _error("request_rejected", message)
        return _error("execution_error", message)

    def _resolve(
        self,
        outcome: CorrelatedOutcome | None,
        *,
        sent_at: datetime,
        message_id: str | None,
        closed: bool = False,
    ) -> tuple[SessionState, str | None]:
        """Client state, giving a request without run events time to start.

        The run starts in a background task that can outlast the grace under
        load; while that task runs, the request is still working.
        """
        if (
            outcome is not None
            and not outcome.seen
            and not outcome.not_started
            and not closed
            and (
                (self._now() - sent_at).total_seconds()
                < self._waiter.start_grace_seconds
                or (
                    message_id is not None
                    and self._engine.is_orchestration_pending(message_id)
                )
            )
        ):
            return "working", None
        return resolve_state(outcome, closed=closed)

    def _step_state(
        self,
        step: SessionStepRecord,
        outcome: CorrelatedOutcome | None,
        *,
        closed: bool,
    ) -> tuple[SessionState, str | None]:
        """A step's state: a hold that ended it first, then its client's
        cancel, the close, an open hold, and the log.

        The client's cancel is read before the log because canceling the step
        also cancels its question, which the log reads as a rejection, and a
        cancel before the Run leaves nothing in the log. A Run that settled
        another way (it completed, failed, or a check rule or the owner
        refused it) before the cancel reached it keeps its own outcome.

        A hold ends a Step with no Run, so nothing in the log says why. An
        approved Step follows the log as soon as that shows its start: the
        hold itself is closed only by a later sweep.
        """
        hold = step.hold
        if hold is not None and hold.state == "denied":
            return "denied", denied_reason(hold.rule_id)
        if hold is not None and hold.state == "refused":
            return "rejected", None
        if hold is not None and hold.state == "failed":
            return "failed", hold.reason
        if step.client_canceled_at is not None and _client_cancel_holds(outcome):
            return "failed", CLIENT_CANCELED
        if hold is not None and hold.open and not closed:
            if hold.state == "waiting":
                # "working" until the owner has the question: a client told to
                # wait for an owner with no card would wait for nothing.
                asked = _question_with_owner(step, outcome)
                return ("waiting_on_owner" if asked else "working"), None
            if outcome is None or not (outcome.seen or outcome.not_started):
                return "working", None
        return self._resolve(
            outcome,
            sent_at=step.sent_at,
            message_id=step.user_message_id,
            closed=closed,
        )

    def _receipt(
        self,
        record: SessionRecord,
        client_request_id: str,
        agent_id: str,
        *,
        status: SessionReceiptStatus,
        state: SessionState,
    ) -> SessionMessageResponse:
        message = _RECEIPT_MESSAGES[status]
        return SessionMessageResponse(
            session_id=record.session_id,
            client_request_id=client_request_id,
            step_id=client_request_id,
            agent_id=agent_id,
            status=status,
            state=state,
            message=f"{message} {RECEIPT_TIP}",
            created_at=record.opened_at,
            updated_at=record.last_activity_at,
        )

    async def _resolved_steps(
        self,
        record: SessionRecord,
        latest: SessionStepRecord | None,
        runs: list[RunInfo] | None,
        read: list[SessionStepRecord] | None = None,
        pending: frozenset[str] | None = None,
    ) -> list[_ResolvedStep]:
        """The steps that make the Session's state, resolved, oldest first.

        A closed Session reads its latest step only. Otherwise the steps read
        are those whose message triggers an active Run or still has its
        orchestration task running, those within their start grace, those
        whose hold is open, and the latest; their outcomes come from one pass
        of the log from the smallest ``event_seq`` among them. With ``read``,
        the steps already read, they are picked from it, so the state matches
        what else that read shows.
        ``pending``, the messages whose task runs, is read before ``runs``: a
        task that ends between the two reads has created its Run by then.
        """
        if not record.conversation_id or latest is None:
            return []
        closed = record.status == "closed"
        steps = [latest]
        if not closed:
            if pending is None:
                pending = self._engine.pending_orchestration_message_ids()
            if runs is None:
                runs = await self._engine.get_runs_for_room(record.conversation_id)
            triggers = {
                run.trigger_message_id for run in runs if run.trigger_message_id
            } | pending
            since = _grace_start(self._now(), self._waiter.start_grace_seconds)
            if read is None:
                active = await self._store.active_steps(
                    record.session_id,
                    user_message_ids=sorted(triggers),
                    sent_since=since,
                )
            else:
                active = [
                    step
                    for step in read
                    if step.user_message_id in triggers
                    or step.sent_at >= since
                    or (step.hold is not None and step.hold.open)
                ]
            steps = _with_latest(active, latest)
        outcomes = await self._waiter.outcomes(
            record.conversation_id,
            [step.step_id for step in steps],
            after=min(step.event_seq for step in steps),
        )
        resolved: list[_ResolvedStep] = []
        for step in steps:
            outcome = outcomes[step.step_id]
            state, reason = self._step_state(step, outcome, closed=closed)
            resolved.append(_ResolvedStep(step, outcome, state, reason))
        return resolved

    def _updated_at(
        self, record: SessionRecord, resolved: list[_ResolvedStep]
    ) -> datetime:
        times = [record.last_activity_at]
        times.extend(
            r.outcome.last_event_at for r in resolved if r.outcome.last_event_at
        )
        # A Step with no Run logs no run event when it ends.
        times.extend(r.step.hold.changed_at for r in resolved if r.step.hold)
        return max(times)

    async def _owner_record(
        self,
        record: SessionRecord,
        clients: dict[str, SessionClient],
        runs: list[RunInfo] | None = None,
        pending: frozenset[str] | None = None,
    ) -> SessionOwnerRecord:
        latest = await self._store.latest_step(record.session_id)
        if runs is None and record.conversation_id and record.status != "closed":
            pending = self._engine.pending_orchestration_message_ids()
            runs = await self._engine.get_runs_for_room(record.conversation_id)
        resolved = await self._resolved_steps(record, latest, runs, pending=pending)
        state, reason, waiting = _session_state(record, resolved, for_owner=True)
        return SessionOwnerRecord(
            session_id=record.session_id,
            client=clients[_client_id(record)],
            client_label=record.client_label,
            title=record.title,
            state=state,
            reason=reason,
            agent_questions=record.agent_questions,
            paused_agent_id=(
                await self._step_agent_id(waiting, runs or [])
                if waiting is not None and state == "waiting_on_owner"
                else None
            ),
            agents=await self._agents(record),
            status=record.status,
            conversation_id=record.conversation_id,
            opened_at=record.opened_at,
            last_activity_at=self._updated_at(record, resolved),
            closed_at=record.closed_at,
        )

    async def _client_status(self, record: SessionRecord) -> SessionStatus:
        steps = await self._store.steps(record.session_id)
        latest = steps[-1] if steps else None
        resolved = await self._resolved_steps(record, latest, None, steps)
        state, reason, _waiting = _session_state(record, resolved)
        agents = await self._agents(record)
        history = await self._client_history(record, steps, agents)
        return SessionStatus(
            session_id=record.session_id,
            state=state,
            reason=reason,
            agent_questions=record.agent_questions,
            agents=agents,
            created_at=record.opened_at,
            updated_at=max(
                [self._updated_at(record, resolved)]
                + [entry.replied_at for entry in history if entry.replied_at]
            ),
            history=history,
        )

    async def _client_history(
        self,
        record: SessionRecord,
        steps: list[SessionStepRecord],
        agents: list[SessionAgent],
    ) -> list[SessionHistoryEntry]:
        """The client's messages and the agents' final replies, oldest first.

        Agents' questions to the owner and the owner's decisions stay out.
        """
        if not record.conversation_id:
            return []
        outcomes = await self._waiter.outcomes(
            record.conversation_id, [step.step_id for step in steps], after=0
        )
        names = {agent.agent_id: agent.name for agent in agents}
        messages = await self._request_messages(steps, outcomes)
        results = await self._step_results(record, outcomes)
        closed = record.status == "closed"
        entries: list[SessionHistoryEntry] = []
        for request in steps:
            outcome = outcomes.get(request.step_id)
            user = messages.get(request.user_message_id)
            reply = messages.get(final_message_id(outcome) or "")
            # Each step the close ended reads closed, as in the steps view.
            state, reason = self._step_state(
                request,
                outcome or CorrelatedOutcome(),
                closed=closed and _ended_by_close(outcome),
            )
            agent_id = _target_agent(user)
            reply_files, error = results.get(request.step_id, ([], None))
            entries.append(
                SessionHistoryEntry(
                    client_request_id=request.step_id,
                    step_id=request.step_id,
                    text=_message_text(user),
                    sent_at=(
                        user.created_at
                        if user is not None and user.created_at
                        else request.sent_at
                    ),
                    agent_id=agent_id,
                    agent_name=(names.get(agent_id) if agent_id else None)
                    or _agent_name(_label(request, outcome)),
                    state=state,
                    reason=reason,
                    reply=_message_text(reply) or None,
                    replied_at=reply.created_at if reply is not None else None,
                    reply_files=reply_files,
                    error=error,
                )
            )
        return entries

    async def _step_results(
        self, record: SessionRecord, outcomes: dict[str, CorrelatedOutcome]
    ) -> dict[str, tuple[list[SessionFile], SessionStepError | None]]:
        """The returned files and the error of each step whose Run settled
        ``completed`` or ``failed``, by step id, in one results read and one
        file read. Any other step is left out and reads empty fields.

        A returned file the store no longer has is left out and logged. A
        failed read raises ``results_unavailable``.
        """
        settled = {
            step_id: outcome.run_id
            for step_id, outcome in outcomes.items()
            if outcome.run_id is not None
            and outcome.settlement is not None
            and outcome.settlement.get("status") in _RESULT_SETTLEMENTS
        }
        if not settled or not record.conversation_id:
            return {}
        try:
            results = await self._engine.step_results(
                record.conversation_id, list(dict.fromkeys(settled.values()))
            )
            file_ids = list(
                dict.fromkeys(
                    file_id
                    for result in results.values()
                    for file_id in result.file_ids
                )
            )
            files = (
                {
                    info.file_id: info
                    for info in await self._files.get_for_room_files(
                        record.conversation_id, file_ids
                    )
                }
                if file_ids
                else {}
            )
        except Exception as exc:
            logger.emit(
                E.SESSION_RESULTS_READ_FAILED,
                exc=exc,
                session_id=log_id(record.session_id),
            )
            raise _error(*_RESULTS_UNAVAILABLE) from exc
        read: dict[str, tuple[list[SessionFile], SessionStepError | None]] = {}
        for step_id, run_id in settled.items():
            result = results.get(run_id)
            if result is None:
                continue
            reply_files: list[SessionFile] = []
            for file_id in result.file_ids:
                info = files.get(file_id)
                if info is None:
                    logger.emit(
                        E.SESSION_REPLY_FILE_MISSING,
                        session_id=log_id(record.session_id),
                        step_id=log_id(step_id),
                        file_id=log_id(file_id),
                    )
                    continue
                reply_files.append(
                    SessionFile(
                        file_id=info.file_id,
                        name=info.file_name,
                        mime_type=info.mime_type,
                        size_bytes=info.size_bytes,
                    )
                )
            error = (
                SessionStepError(**result.error.model_dump())
                if result.error is not None
                else None
            )
            read[step_id] = (reply_files, error)
        return read

    async def _session_step(
        self, record: SessionRecord, step_id: str
    ) -> SessionStepRecord:
        """The step of this session; "not found" for a step of any other."""
        step = (
            await self._store.step(
                record.session_id, normalize_client_request_id(step_id)
            )
            if record.conversation_id
            else None
        )
        if step is None:
            raise _error("step_not_found", "Step not found")
        return step

    async def _step_status(
        self,
        record: SessionRecord,
        step: SessionStepRecord,
        client: ClientIdentity,
        *,
        until: int | None = None,
        read_questions: bool = False,
    ) -> tuple[SessionStepStatus, CorrelatedOutcome]:
        """One step as its client sees it, read from the step's log position.

        With ``until``, the log is read up to that sequence only: the event
        stream reads an ended Step at the record that ended it.
        """
        assert record.conversation_id is not None
        outcome = await self._waiter.scan(
            record.conversation_id, step.step_id, after=step.event_seq, until=until
        )
        state, reason = self._step_state(
            step,
            outcome,
            closed=record.status == "closed" and _ended_by_close(outcome),
        )
        messages = await self._request_messages([step], {step.step_id: outcome})
        user = messages.get(step.user_message_id)
        reply = messages.get(final_message_id(outcome) or "")
        reply_files, error = (
            await self._step_results(record, {step.step_id: outcome})
        ).get(step.step_id, ([], None))
        agents = await self._agents(record)
        names = {agent.agent_id: agent.name for agent in agents}
        agent_id = _target_agent(user) or step.agent_id
        question = None
        questions: list[SessionClientQuestion] = []
        if (
            record.agent_questions == "client"
            and read_questions
            and state
            in (
                "working",
                "waiting_on_owner",
                "waiting_on_client",
            )
        ):
            runs = await self._active_runs(record)
            questions = await self._client_questions.read(
                record,
                [step],
                client=client,
                run_ids=[run.run_id for run in runs],
                held_seen=await self._held_question_ids(record, [step]),
                step_agents=await self._question_agents(record, [step], runs=runs),
            )
        elif (
            record.agent_questions != "client"
            and state == "waiting_on_owner"
            and await self._questions.shown_to(client)
        ):
            question = await self._question(record, [step], names)
        states = await self._client_questions.states(record, outcome, client=client)
        status = SessionStepStatus(
            step_id=step.step_id,
            text=_message_text(user),
            agent_id=agent_id,
            agent_name=(names.get(agent_id) if agent_id else None)
            or _agent_name(_label(step, outcome)),
            state=state,
            reason=reason,
            reply=_message_text(reply) or None,
            sent_at=(
                user.created_at
                if user is not None and user.created_at
                else step.sent_at
            ),
            replied_at=reply.created_at if reply is not None else None,
            reply_files=reply_files,
            error=error,
            question=question,
            questions=questions,
            question_states=states.states,
            question_states_partial=states.partial,
        )
        return status, outcome

    async def _question_published(
        self,
        record: SessionRecord,
        steps: list[SessionStepRecord],
        question_id: str,
        *,
        unavailable: tuple[str, str],
    ) -> bool:
        """Whether Execution has fully published this question's pass on."""
        if not record.conversation_id or not steps:
            return False
        outcomes = await self._waiter.outcomes(
            record.conversation_id,
            [step.step_id for step in steps],
            after=min(step.event_seq for step in steps),
        )
        run_ids = list(
            dict.fromkeys(
                outcome.run_id for outcome in outcomes.values() if outcome.run_id
            )
        )
        if not run_ids:
            return False
        try:
            rows = await self._approvals.get_run_questions(
                record.conversation_id, run_ids
            )
        except Exception as exc:
            logger.emit(
                E.SESSION_QUESTIONS_READ_FAILED,
                exc=exc,
                session_id=log_id(record.session_id),
            )
            raise _error(*unavailable) from exc
        row = next((item for item in rows if item.interaction_id == question_id), None)
        return bool(row is not None and row.published)

    async def _question_agents(
        self,
        record: SessionRecord,
        steps: list[SessionStepRecord],
        *,
        runs: list[RunInfo],
    ) -> dict[str, tuple[str | None, str | None]]:
        """The Step's agent and its room name, for its client questions."""
        if not record.conversation_id or not steps:
            return {}
        try:
            names = {agent.agent_id: agent.name for agent in await self._agents(record)}
        except Exception as exc:
            logger.emit(
                E.SESSION_QUESTIONS_READ_FAILED,
                exc=exc,
                session_id=log_id(record.session_id),
            )
            names = {}
        agents: dict[str, tuple[str | None, str | None]] = {}
        for step in steps:
            try:
                agent_id = await self._step_agent_id(step, runs) or step.agent_id
            except Exception as exc:
                logger.emit(
                    E.SESSION_QUESTIONS_READ_FAILED,
                    exc=exc,
                    session_id=log_id(record.session_id),
                )
                agents[step.step_id] = (step.agent_id, None)
                continue
            agents[step.step_id] = (agent_id, names.get(agent_id))
        return agents

    async def _held_question_ids(
        self, record: SessionRecord, steps: list[SessionStepRecord]
    ) -> set[tuple[str, int]]:
        """(question, round) pairs whose ``held`` record is the latest the
        Session's log has seen for that question."""
        if not record.conversation_id or not steps:
            return set()
        outcomes = await self._waiter.outcomes(
            record.conversation_id,
            [step.step_id for step in steps],
            after=min(step.event_seq for step in steps),
        )
        return {
            (question_id, outcome.client_question_rounds.get(question_id, 0))
            for outcome in outcomes.values()
            for question_id, action in outcome.client_questions.items()
            if action == "held"
        }

    async def _active_runs(self, record: SessionRecord) -> list[RunInfo]:
        if not record.conversation_id:
            return []
        try:
            return await self._engine.get_runs_for_room(record.conversation_id)
        except Exception as exc:
            logger.emit(
                E.SESSION_QUESTIONS_READ_FAILED,
                exc=exc,
                session_id=log_id(record.session_id),
            )
            raise _error(
                "questions_unavailable",
                "The session's questions cannot be read right now; try again.",
            ) from exc

    async def _active_run_ids(self, record: SessionRecord) -> list[str]:
        return [run.run_id for run in await self._active_runs(record)]

    async def _question(
        self,
        record: SessionRecord,
        steps: list[SessionStepRecord],
        names: dict[str, str | None],
    ) -> SessionQuestion | None:
        """The one open permission question of these steps, labeled by the
        agent of the step that asked it; None when there is none or a read
        failed. The caller checked the grant."""
        try:
            visible = await self._questions.visible(record, _message_ids(steps))
            if visible is None:
                return None
            question, message_id = visible
            owner_step = next(
                (step for step in steps if step.user_message_id == message_id), None
            )
            runs = await self._engine.get_runs_for_room(record.conversation_id or "")
            agent_id = await self._step_agent_id(owner_step, runs)
        except AppError:
            # visible() logged the failed read.
            return None
        except Exception as exc:
            logger.emit(
                E.SESSION_QUESTIONS_READ_FAILED,
                exc=exc,
                session_id=log_id(record.session_id),
            )
            return None
        return question.model_copy(
            update={
                "agent_id": agent_id,
                "agent_name": names.get(agent_id) if agent_id else None,
            }
        )

    async def _agents(self, record: SessionRecord) -> list[SessionAgent]:
        if not record.conversation_id:
            return []
        room = await self._registry.get_room(record.conversation_id)
        if room is None:
            return []
        return [
            SessionAgent(agent_id=agent_id, name=room.agent_set.get(agent_id))
            for agent_id in room.agent_ids
        ]

    async def _step_agent_id(
        self, step: SessionStepRecord | None, runs: list[RunInfo]
    ) -> str | None:
        """The agent of a step: from its message while its Run awaits the
        owner, else the step's own, else its message's for a step copied from
        before steps kept one."""
        if step is None:
            return None
        awaiting = any(
            _state_value(run) == "awaiting_input"
            and run.trigger_message_id == step.user_message_id
            for run in runs
        )
        if awaiting or not step.agent_id:
            message = await self._messages.get_message(step.user_message_id)
            agent_id = _target_agent(message)
            if agent_id is not None:
                return agent_id
        return step.agent_id


def _client_id(record: SessionRecord) -> str:
    # A session from before clients counts as "No token".
    return record.client_id or NO_TOKEN_CLIENT_ID


def _reaches(
    record: SessionRecord, owner: SessionOwner, client: ClientIdentity
) -> bool:
    return (
        record.owner_user_id == owner.user_id and _client_id(record) == client.client_id
    )


def _opening_label(label: str | None, client: ClientIdentity) -> str | None:
    """The label a new session keeps; required without a client token."""
    label = (label or "").strip() or None
    if label is None and not client.has_token:
        raise _error(
            "invalid_request",
            "client_label is required to open a session without a client token",
        )
    return label


def _receipt_status(record: SessionRecord, step_id: str) -> SessionReceiptStatus:
    """``created`` for the step whose send opened the session."""
    if record.creation_request_id == step_id and not record.opened_without_step:
        return "created"
    return "accepted"


def _grace_start(now: datetime, grace_seconds: float) -> datetime:
    """The earliest send time still within the start grace; a grace longer
    than a date can hold reaches back to the earliest date."""
    try:
        return now - timedelta(seconds=grace_seconds)
    except OverflowError:
        return datetime.min.replace(tzinfo=UTC)


def _with_latest(
    steps: list[SessionStepRecord], latest: SessionStepRecord
) -> list[SessionStepRecord]:
    """The steps, oldest first, with the latest step read in its place.

    A step recorded after the latest was read comes after it.
    """
    if any(step.step_id == latest.step_id for step in steps):
        return steps
    newer = next(
        (index for index, step in enumerate(steps) if step.sent_at > latest.sent_at),
        len(steps),
    )
    return [*steps[:newer], latest, *steps[newer:]]


def _question_with_owner(
    step: SessionStepRecord, outcome: CorrelatedOutcome | None
) -> bool:
    """Whether the log shows the owner's question of a waiting Step, open."""
    track = (
        outcome.question_tracks.get(step_question_id(step.user_message_id))
        if outcome is not None
        else None
    )
    return track is not None and track.status == "with_owner"


def _label(step: SessionStepRecord, outcome: CorrelatedOutcome | None) -> str | None:
    """The called agent's label, "Agent - skill": from the Run, else from the
    question of a Step with no Run."""
    if outcome is not None and outcome.agent_label is not None:
        return outcome.agent_label
    return step.hold.agent_label if step.hold is not None else None


def _client_cancel_holds(outcome: CorrelatedOutcome | None) -> bool:
    """Whether a step its client marked reads the client's cancel.

    It does while its Run has not settled, or once it settled canceled by a
    stop (the client's own, or a later close).
    """
    settlement = outcome.settlement if outcome is not None else None
    if settlement is None:
        return True
    return settlement.get("status") == "canceled" and settlement.get(
        "cancellation_code"
    ) in ("user_requested", "room_closed")


def _never_ran(step: SessionStepRecord) -> bool:
    """Whether the Step's wait for the owner ended without an approval, so
    that no Run was ever made for it."""
    return step.hold is not None and step.hold.ended and step.hold.answer != "approve"


def _cancel_applied(ack: bool | CancellationAck) -> bool:
    """Whether the engine applied a cancel; its ack says so, or True."""
    if isinstance(ack, CancellationAck):
        return ack.cancellation_applied
    return ack is True


def _message_ids(steps: list[SessionStepRecord]) -> frozenset[str]:
    return frozenset(step.user_message_id for step in steps)


@dataclass(frozen=True)
class _ResolvedStep:
    step: SessionStepRecord
    outcome: CorrelatedOutcome
    state: SessionState
    reason: str | None


def _session_state(
    record: SessionRecord,
    resolved: list[_ResolvedStep],
    *,
    for_owner: bool = False,
) -> tuple[SessionState, str | None, SessionStepRecord | None]:
    """The Session's state and reason over its resolved steps, and the oldest
    step waiting on the owner.

    Closed, then any step waiting on the owner, then any working step, then
    the latest step. Without a step, a Session the open route opened reads
    ``open``; one whose first send failed reads as before steps.
    """
    if record.status == "closed":
        return "closed", None, None
    if not resolved:
        if record.opened_without_step:
            return "open", None, None
        state, reason = resolve_state(None, closed=False)
        return state, reason, None
    order = (
        ("waiting_on_owner", "waiting_on_client", "working")
        if for_owner
        else ("waiting_on_client", "waiting_on_owner", "working")
    )
    for wanted in order:
        found = next((r for r in resolved if r.state == wanted), None)
        if found is not None:
            waiting = found.step if wanted != "working" else None
            return found.state, found.reason, waiting
    return resolved[-1].state, resolved[-1].reason, None


def _validated_request_id(value: str | None) -> str:
    if not isinstance(value, str):
        raise _error("invalid_request", "client_request_id is required")
    normalized = normalize_client_request_id(value)
    if not normalized:
        raise _error("invalid_request", "client_request_id is required")
    if len(normalized) > MAX_CLIENT_REQUEST_ID_LENGTH:
        raise _error(
            "invalid_request",
            "client_request_id exceeds maximum length of "
            f"{MAX_CLIENT_REQUEST_ID_LENGTH} characters",
        )
    return normalized


def _validated_text(text: str | None) -> str:
    if not isinstance(text, str) or not text.strip():
        raise _error("invalid_request", "text is required")
    if len(text) > MAX_MESSAGE_LENGTH:
        raise _error(
            "invalid_request",
            f"text exceeds maximum length of {MAX_MESSAGE_LENGTH} characters",
        )
    return text


async def _resolve_agent(
    resolver: AgentNetworkTargetResolver, agent_id: str, subnet_id: str | None
) -> AgentInfo:
    try:
        return await resolver.resolve_target(agent_id, subnet_id)
    except AppError as exc:
        if exc.code == "NOT_FOUND":
            entity = exc.details.get("entity_type")
            code = "subnet_not_found" if entity == "AgentGroup" else "agent_not_found"
            raise _error(code, exc.message) from exc
        if exc.code == "CONFLICT":
            raise _error("agent_unavailable", exc.message) from exc
        if exc.code == "VALIDATION":
            raise _error("invalid_request", exc.message) from exc
        if exc.code == "FORBIDDEN":
            raise _error("forbidden", exc.message) from exc
        raise


def _message_text(message: object | None) -> str:
    content = getattr(message, "content", None)
    text = content.get("message_text") if isinstance(content, dict) else None
    return text if isinstance(text, str) else ""


def _ended_by_close(outcome: CorrelatedOutcome | None) -> bool:
    """Whether closing the session ended this Step.

    A Step that had not settled is ended by the close, and so is one the close
    canceled. A Step the owner stopped or rejected before the close keeps its
    state.
    """
    if outcome is None or outcome.settlement is None:
        return True
    settlement = outcome.settlement
    return (
        settlement.get("status") == "canceled"
        and settlement.get("cancellation_code") == _CLOSE_CAUSE
    )


def _target_agent(message: object | None) -> str | None:
    """The agent a client message addressed, from its routing metadata."""
    metadata = getattr(message, "metadata", None)
    extend_info = metadata.get("extend_info") if isinstance(metadata, dict) else None
    candidates = (
        extend_info.get("candidate_agent_ids")
        if isinstance(extend_info, dict)
        else None
    )
    if isinstance(candidates, list) and candidates:
        return str(candidates[0])
    return None


def _agent_name(label: str | None) -> str | None:
    return label.split(" - ", 1)[0] if label else None


def _title(text: str) -> str | None:
    """The owner-facing session name: the first message on one short line."""
    line = " ".join(text.split())
    if len(line) <= _TITLE_MAX:
        return line or None
    return line[: _TITLE_MAX - 1].rstrip() + "…"


def _room_name(client_label: str, text: str) -> str:
    words = " ".join(text.split()[:_ROOM_NAME_WORDS])
    name = f"{client_label}: {words}" if words else client_label
    return name if len(name) <= _ROOM_NAME_MAX else name[: _ROOM_NAME_MAX - 3] + "..."


_ANSWER_ITEMS = TypeAdapter(list[SessionQuestionItemAnswer])


def _typed_answer_items(value: object) -> list[SessionQuestionItemAnswer] | None:
    """The typed item list, or a 422 the Session decides after its opt-in."""
    if value is None:
        return None
    try:
        items = _ANSWER_ITEMS.validate_python(value)
    except ValidationError as exc:
        raise SessionAnswerInvalid(["items"]) from exc
    if len(items) > 100:
        raise SessionAnswerInvalid(["items"])
    return items


def _person_mark(value: object) -> bool:
    if value is None:
        return False
    if type(value) is not bool:
        raise SessionAnswerInvalid(["by_person"])
    return value


__all__ = ["FINGERPRINT_CONFLICT_ERROR", "SessionFacade", "SessionOwner"]
