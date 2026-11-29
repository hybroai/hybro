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
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from client.protocols import NO_TOKEN_CLIENT_ID, ClientIdentity
from common.dto import (
    CreateRoomRequest,
    ExecutionAck,
    ExecutionRequest,
    MembershipSeed,
    MembershipUpdateRequest,
    RoomMessageInfo,
    RunInfo,
)
from common.errors import AppError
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
    SessionAgent,
    SessionClient,
    SessionClosed,
    SessionHistoryEntry,
    SessionListResponse,
    SessionMessageRequest,
    SessionMessageResponse,
    SessionOwnerRecord,
    SessionQuestionAnswer,
    SessionQuestionAnswered,
    SessionReceiptStatus,
    SessionState,
    SessionStatus,
    SessionStep,
    SessionSteps,
    SessionSummary,
)
from session.models import (
    RecordedStep,
    SessionRecord,
    SessionStepRecord,
    new_session_id,
)
from session.projection import (
    busy_state,
    final_message_id,
    resolve_state,
)
from session.protocols import (
    AnswerGrants,
    ClientDirectory,
    RoomManagement,
    RoomMessageStore,
    RoomRegistry,
    SessionOwner,
    SessionStore,
)
from session.questions import NOT_GRANTED, PermissionQuestions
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
    "busy": (
        "Not recorded: an earlier message in this session is still active. "
        "Send it again once that request finishes."
    ),
}
_ROOM_NAME_WORDS = 8
_ROOM_NAME_MAX = 80
_TITLE_MAX = 120
_LIST_LIMIT = 100
# The cancellation cause closing a session gives its question or run, so a
# Step it ended is told apart from one the owner stopped or rejected earlier.
_CLOSE_CAUSE = "room_closed"


def _error(code: str, message: str) -> AppError:
    return AppError(message, code=code)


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
        now: Callable[[], datetime] = utcnow,
        id_factory: Callable[[], str] = new_session_id,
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
        self._questions = PermissionQuestions(
            approvals=approvals, grants=grants, waiter=waiter
        )
        self._now = now
        self._id_factory = id_factory

    # -- Client --------------------------------------------------------------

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
        await _resolve_agent(resolver, request.agent_id, request.subnet_id)
        record = await self._session_for_send(
            request, owner, client, client_request_id, text
        )
        record = await self._ensure_container(record, owner, client, text)
        conversation_id = record.conversation_id
        assert conversation_id is not None

        # A retry of a recorded step replays it; it is not a new send.
        record, recorded, busy_runs = await self._recorded_step(
            record, client_request_id
        )
        if busy_runs:
            return await self._busy(
                record, busy_runs, client_request_id, request.agent_id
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
            client_request_id=client_request_id,
            mode="passthrough",
            agent_scope={"source": "mention", "agent_ids": [request.agent_id]},
        )
        ack = await self._engine.execute(execution_request)
        if not ack.success:
            return await self._refused(record, ack, client_request_id, request.agent_id)
        if not ack.message_id:
            raise _error("execution_error", "The message was not recorded")

        if recorded is not None:
            # The engine replays a recorded step; no run starts unless the
            # engine stored the message only now.
            if ack.should_start_orchestration:
                self._engine.schedule_orchestration(execution_request, ack)
                await self._accept_agent(record, request.agent_id)
            return await self._earlier_receipt(record, recorded, request.agent_id)
        # A replay of a request this session never recorded (its first session
        # write failed) may already have run; its own first send read a log
        # position no record kept, so read from the start of the log.
        after = seq_before if ack.should_start_orchestration else 0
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
            ),
        )
        record = written.session or record
        # Only the engine call that created the message may start its run, and
        # it can still lose the step to a faster replay of the same request.
        if ack.should_start_orchestration:
            self._engine.schedule_orchestration(execution_request, ack)
            await self._accept_agent(record, request.agent_id)
        if not written.created:
            # Report the recorded step, not this send's view of the log.
            return await self._earlier_receipt(record, written.step, request.agent_id)

        # The receipt returns at once; the client queries for the responses.
        outcome = await self._waiter.scan(
            conversation_id, client_request_id, after=after
        )
        state, _reason = self._resolve(
            outcome, sent_at=written.step.sent_at, message_id=ack.message_id
        )
        return self._receipt(
            record,
            client_request_id,
            request.agent_id,
            status=(
                "created"
                if record.creation_request_id == client_request_id
                else "accepted"
            ),
            state=state,
        )

    async def check(
        self, session_id: str, *, owner: SessionOwner, client: ClientIdentity
    ) -> SessionStatus:
        record = await self._reachable(session_id, owner, client)
        status = await self._client_status(record)
        if status.state != "waiting_on_owner":
            return status
        # Without the grant nothing more is read.
        if not await self._questions.shown_to(client):
            return status
        try:
            steps = await self._store.steps(record.session_id)
            visible = await self._questions.visible(record, _message_ids(steps))
            if visible is None:
                return status
            question, message_id = visible
            owner_step = next(
                (step for step in steps if step.user_message_id == message_id), None
            )
            runs = await self._engine.get_runs_for_room(record.conversation_id or "")
            agent_id = await self._step_agent_id(owner_step, runs)
        except AppError:
            # visible() logged the failed read.
            return status
        except Exception as exc:
            logger.emit(
                E.SESSION_QUESTIONS_READ_FAILED,
                exc=exc,
                session_id=log_id(record.session_id),
            )
            return status
        names = {agent.agent_id: agent.name for agent in status.agents}
        question = question.model_copy(
            update={
                "agent_id": agent_id,
                "agent_name": names.get(agent_id) if agent_id else None,
            }
        )
        return status.model_copy(update={"question": question})

    async def answer(
        self,
        session_id: str,
        question_id: str,
        request: SessionQuestionAnswer,
        *,
        owner: SessionOwner,
        client: ClientIdentity,
    ) -> SessionQuestionAnswered:
        """Answer the session's permission question as the owner.

        The grant is read first, so a client without it learns nothing about
        the session; then the session must be this client's own.
        """
        if not await self._questions.granted(client):
            raise _error(*NOT_GRANTED)
        record = await self._reachable(session_id, owner, client)
        if record.status == "closed":
            raise _error("session_closed", "The session is closed")
        if not record.conversation_id:
            raise _error("session_not_found", "Session not found")
        steps = await self._store.steps(record.session_id)
        return await self._questions.answer(
            record,
            question_id,
            request.answer,
            message_ids=_message_ids(steps),
            owner=owner,
            client=client,
        )

    async def close(
        self, session_id: str, *, owner: SessionOwner, client: ClientIdentity
    ) -> SessionClosed:
        return await self._close(
            await self._reachable(session_id, owner, client), owner
        )

    # -- Owner ---------------------------------------------------------------

    async def close_for_owner(
        self, session_id: str, *, owner: SessionOwner
    ) -> SessionClosed:
        return await self._close(await self._owned(session_id, owner), owner)

    async def _close(self, record: SessionRecord, owner: SessionOwner) -> SessionClosed:
        if record.status == "closed":
            return SessionClosed(session_id=record.session_id, status="closed")
        if record.conversation_id:
            await self._stop_activity(record.conversation_id, owner)
        closed = await self._store.mark_closed(record.session_id, self._now())
        return SessionClosed(
            session_id=record.session_id,
            status=closed.status if closed is not None else "closed",
        )

    async def list_for_owner(self, *, owner: SessionOwner) -> SessionListResponse:
        open_rooms = await self._store.list_open_conversations(owner.user_id)
        # Read before the Runs: a task that ends between the reads has
        # created its Run by then.
        pending = self._engine.pending_orchestration_message_ids()
        runs = (
            await self._engine.get_runs_for_rooms(list(open_rooms))
            if open_rooms
            else {}
        )
        records = await self._with_waiting(
            await self._store.list_for_owner(owner.user_id, _LIST_LIMIT),
            open_rooms,
            runs,
        )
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
            ]
        )

    async def record_for_owner(
        self, session_id: str, *, owner: SessionOwner
    ) -> SessionOwnerRecord:
        record = await self._owned(session_id, owner)
        return await self._owner_record(record, await self._client_names([record]))

    async def steps_for_owner(
        self, session_id: str, *, owner: SessionOwner
    ) -> SessionSteps:
        """Every Step of the session, oldest first, from one read of its log."""
        record = await self._owned(session_id, owner)
        if not record.conversation_id:
            return SessionSteps(session_id=record.session_id)
        recorded = await self._store.steps(record.session_id)
        outcomes = await self._waiter.outcomes(
            record.conversation_id, [step.step_id for step in recorded], after=0
        )
        agents = await self._agents(record)
        names = {agent.agent_id: agent.name for agent in agents}
        messages = await self._request_messages(recorded, outcomes)
        closed = record.status == "closed"
        steps: list[SessionStep] = []
        for request in recorded:
            outcome = outcomes.get(request.step_id)
            user = messages.get(request.user_message_id)
            reply = messages.get(final_message_id(outcome) or "")
            state, reason = self._resolve(
                outcome or CorrelatedOutcome(),
                sent_at=request.sent_at,
                message_id=request.user_message_id,
                closed=closed and _ended_by_close(outcome),
            )
            agent_id = _target_agent(user)
            agent_name = names.get(agent_id) if agent_id else None
            label = outcome.agent_label if outcome is not None else None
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
                    finished_at=finished_at(outcome),
                    duration_ms=duration_ms(outcome),
                    questions=step_questions(outcome, ended=step_ended(state)),
                )
            )
        return SessionSteps(session_id=record.session_id, steps=steps)

    # -- Internals -------------------------------------------------------------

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
        open rooms counts, not only each room's latest.
        """
        listed = {record.session_id for record in records}
        missing = [
            open_rooms[conversation_id]
            for conversation_id, room_runs in runs.items()
            if any(_state_value(run) == "awaiting_input" for run in room_runs)
            and conversation_id in open_rooms
            and open_rooms[conversation_id] not in listed
        ]
        found = await asyncio.gather(*(self._store.get(sid) for sid in missing))
        return [record for record in found if record is not None] + records

    async def _session_for_send(
        self,
        request: SessionMessageRequest,
        owner: SessionOwner,
        client: ClientIdentity,
        client_request_id: str,
        text: str,
    ) -> SessionRecord:
        if request.session_id is None:
            label = (request.client_label or "").strip() or None
            if label is None and not client.has_token:
                raise _error(
                    "invalid_request",
                    "client_label is required to open a session without a client token",
                )
            record = await self._open(owner, client, label, client_request_id, text)
            # The reserved record may be an earlier one; it must be this
            # client's too.
            if not _reaches(record, owner, client):
                raise _error("session_not_found", "Session not found")
        else:
            record = await self._reachable(request.session_id, owner, client)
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
                opened_at=now,
                last_activity_at=now,
            )
        )

    async def _owned(self, session_id: str, owner: SessionOwner) -> SessionRecord:
        record = await self._store.get(session_id)
        if record is None or record.owner_user_id != owner.user_id:
            raise _error("session_not_found", "Session not found")
        return record

    async def _reachable(
        self, session_id: str, owner: SessionOwner, client: ClientIdentity
    ) -> SessionRecord:
        """The session, if this client opened it; "not found" for any other."""
        record = await self._store.get(session_id)
        if record is None or not _reaches(record, owner, client):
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
        if current is None:
            raise _error("session_not_found", "Session not found")
        if current.conversation_id != room.conversation_id:
            # A concurrent request created the container first.
            try:
                await self._rooms.delete_room(room.conversation_id, owner.user_id)
            except Exception as exc:
                logger.emit(
                    E.SESSION_ORPHAN_CONTAINER_DELETE_FAILED,
                    exc=exc,
                    session_id=record.session_id,
                    conversation_id=room.conversation_id,
                )
        return current

    async def _accept_agent(self, record: SessionRecord, agent_id: str) -> None:
        conversation_id = record.conversation_id
        assert conversation_id is not None
        try:
            members = await self._registry.get_room_agents(conversation_id)
            if agent_id not in members:
                await self._rooms.update_membership(
                    conversation_id,
                    MembershipUpdateRequest(add_agent_ids=[agent_id]),
                )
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
    ) -> tuple[SessionRecord, SessionStepRecord | None, list[RunInfo]]:
        """The recorded step of this request, or the runs that make it busy.

        Returns the session as of the step read, the step if recorded, and
        the active runs when there is no step and the session is busy.
        """
        assert record.conversation_id is not None
        recorded = await self._store.step(record.session_id, client_request_id)
        if recorded is None:
            runs = await self._engine.get_runs_for_room(record.conversation_id)
            if not runs:
                return record, None, []
            # A concurrent send of this request may have recorded it and
            # started its run since this send read the session.
            recorded = await self._store.step(record.session_id, client_request_id)
            if recorded is None:
                return record, None, runs
        # The send that recorded the step may have moved the session since
        # this send read it, or failed before it did: writing the stored step
        # again moves the session to the step's time and reports it.
        written = await self._store.record_step(recorded)
        return written.session or record, written.step, []

    async def _record_step_or_start(
        self,
        record: SessionRecord,
        execution_request: ExecutionRequest,
        ack: ExecutionAck,
        step: SessionStepRecord,
    ) -> RecordedStep:
        """Record the step; if the write fails, still start the stored message."""
        try:
            return await self._store.record_step(step)
        except Exception:
            # The message is stored; without a run it would stay processing.
            if ack.should_start_orchestration:
                self._engine.schedule_orchestration(execution_request, ack)
            raise

    async def _earlier_receipt(
        self, record: SessionRecord, earlier: SessionStepRecord, agent_id: str
    ) -> SessionMessageResponse:
        """The receipt of a recorded step, read from its own log position."""
        assert record.conversation_id is not None
        outcome = await self._waiter.scan(
            record.conversation_id, earlier.step_id, after=earlier.event_seq
        )
        state, _reason = self._resolve(
            outcome, sent_at=earlier.sent_at, message_id=earlier.user_message_id
        )
        return self._receipt(
            record,
            earlier.step_id,
            agent_id,
            status=(
                "created"
                if record.creation_request_id == earlier.step_id
                else "accepted"
            ),
            state=state,
        )

    async def _busy(
        self,
        record: SessionRecord,
        runs: list[RunInfo],
        client_request_id: str,
        agent_id: str,
    ) -> SessionMessageResponse:
        return self._receipt(
            record,
            client_request_id,
            agent_id,
            status="busy",
            state=busy_state([_state_value(run) for run in runs]),
        )

    async def _refused(
        self,
        record: SessionRecord,
        ack: ExecutionAck,
        client_request_id: str,
        agent_id: str,
    ) -> SessionMessageResponse:
        message = ack.error or "The message was not accepted"
        if ack.status_code == 409:
            if message == FINGERPRINT_CONFLICT_ERROR:
                raise _error("request_conflict", message)
            # The engine saw an active run after the busy check: a race.
            runs = await self._engine.get_runs_for_room(record.conversation_id or "")
            return await self._busy(record, runs, client_request_id, agent_id)
        if ack.status_code == 404:
            raise _error("not_found", message)
        if 400 <= ack.status_code < 500:
            raise _error("request_rejected", message)
        raise _error("execution_error", message)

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
        orchestration task running, those within their start grace, and the
        latest; their outcomes come from one pass of the log from the smallest
        ``event_seq`` among them. With ``read``, the steps already read, they
        are picked from it, so the state matches what else that read shows.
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
                    if step.user_message_id in triggers or step.sent_at >= since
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
            state, reason = self._resolve(
                outcome,
                sent_at=step.sent_at,
                message_id=step.user_message_id,
                closed=closed,
            )
            resolved.append(_ResolvedStep(step, outcome, state, reason))
        return resolved

    def _updated_at(
        self, record: SessionRecord, outcomes: list[CorrelatedOutcome | None]
    ) -> datetime:
        times = [record.last_activity_at]
        times.extend(o.last_event_at for o in outcomes if o and o.last_event_at)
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
        state, reason, waiting = _session_state(record, resolved)
        return SessionOwnerRecord(
            session_id=record.session_id,
            client=clients[_client_id(record)],
            client_label=record.client_label,
            title=record.title,
            state=state,
            reason=reason,
            paused_agent_id=(
                await self._step_agent_id(waiting, runs or [])
                if waiting is not None
                else None
            ),
            agents=await self._agents(record),
            status=record.status,
            conversation_id=record.conversation_id,
            opened_at=record.opened_at,
            last_activity_at=self._updated_at(record, [r.outcome for r in resolved]),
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
            agents=agents,
            created_at=record.opened_at,
            updated_at=max(
                [self._updated_at(record, [r.outcome for r in resolved])]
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
        closed = record.status == "closed"
        entries: list[SessionHistoryEntry] = []
        for request in steps:
            outcome = outcomes.get(request.step_id)
            user = messages.get(request.user_message_id)
            reply = messages.get(final_message_id(outcome) or "")
            # Only the latest request can be closed.
            latest = request is steps[-1]
            state, reason = self._resolve(
                outcome or CorrelatedOutcome(),
                sent_at=request.sent_at,
                message_id=request.user_message_id,
                closed=closed and latest,
            )
            agent_id = _target_agent(user)
            entries.append(
                SessionHistoryEntry(
                    client_request_id=request.step_id,
                    text=_message_text(user),
                    sent_at=(
                        user.created_at
                        if user is not None and user.created_at
                        else request.sent_at
                    ),
                    agent_id=agent_id,
                    agent_name=(names.get(agent_id) if agent_id else None)
                    or _agent_name(outcome),
                    state=state,
                    reason=reason,
                    reply=_message_text(reply) or None,
                    replied_at=reply.created_at if reply is not None else None,
                )
            )
        return entries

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

    async def _stop_activity(self, conversation_id: str, owner: SessionOwner) -> None:
        """Best-effort stop: cancel a pending approval, else the active run.

        If no pending approval could be canceled, the run is canceled instead,
        so a closed session never leaves its run going.
        """
        try:
            pending = await self._approvals.get_pending_hitl(conversation_id)
        except Exception as exc:
            logger.emit(
                E.SESSION_CLOSE_PENDING_LOOKUP_FAILED,
                exc=exc,
                conversation_id=conversation_id,
            )
            pending = []
        interactions = {
            request.interaction_id: request.interaction_version
            for request in pending
            if request.interaction_id and request.interaction_version is not None
        }
        canceled_any = False
        if interactions:
            for interaction_id, version in interactions.items():
                try:
                    await self._approvals.cancel_hitl_interaction(
                        conversation_id, interaction_id, version, cause=_CLOSE_CAUSE
                    )
                    canceled_any = True
                except Exception as exc:
                    logger.emit(
                        E.SESSION_CLOSE_INTERACTION_CANCEL_FAILED,
                        exc=exc,
                        conversation_id=conversation_id,
                        interaction_id=interaction_id,
                    )
            if canceled_any:
                return
        for run in await self._engine.get_runs_for_room(conversation_id):
            if not run.trigger_message_id:
                continue
            try:
                await self._engine.cancel(
                    conversation_id,
                    run.trigger_message_id,
                    requested_by_user_id=owner.user_id,
                    cause=_CLOSE_CAUSE,
                )
            except Exception as exc:
                # Pending local agent-call cancellation and reconciliation are
                # tolerated; the session is closed regardless.
                logger.emit(
                    E.SESSION_CLOSE_RUN_CANCEL_FAILED,
                    exc=exc,
                    conversation_id=conversation_id,
                    run_id=run.run_id,
                )


def _client_id(record: SessionRecord) -> str:
    # A session from before clients counts as "No token".
    return record.client_id or NO_TOKEN_CLIENT_ID


def _reaches(
    record: SessionRecord, owner: SessionOwner, client: ClientIdentity
) -> bool:
    return (
        record.owner_user_id == owner.user_id and _client_id(record) == client.client_id
    )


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


def _message_ids(steps: list[SessionStepRecord]) -> frozenset[str]:
    return frozenset(step.user_message_id for step in steps)


@dataclass(frozen=True)
class _ResolvedStep:
    step: SessionStepRecord
    outcome: CorrelatedOutcome
    state: SessionState
    reason: str | None


def _session_state(
    record: SessionRecord, resolved: list[_ResolvedStep]
) -> tuple[SessionState, str | None, SessionStepRecord | None]:
    """The Session's state and reason over its resolved steps, and the oldest
    step waiting on the owner.

    Closed, then any step waiting on the owner, then any working step, then
    the latest step. Without a step the Session reads as before steps.
    """
    if not resolved:
        state, reason = resolve_state(None, closed=record.status == "closed")
        return state, reason, None
    for wanted in ("waiting_on_owner", "working"):
        found = next((r for r in resolved if r.state == wanted), None)
        if found is not None:
            waiting = found.step if wanted == "waiting_on_owner" else None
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
) -> None:
    try:
        await resolver.resolve_target(agent_id, subnet_id)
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


def _agent_name(outcome: CorrelatedOutcome | None) -> str | None:
    label = outcome.agent_label if outcome is not None else None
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


__all__ = ["FINGERPRINT_CONFLICT_ERROR", "SessionFacade", "SessionOwner"]
