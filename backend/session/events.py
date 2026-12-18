"""The client's events of a Session, read from its container's event log.

Rule: a client event carries only what the Client API routes already return
for that Step. It never copies a field of a record's payload: a record only
names the request it concerns, and the event's fields come from the Step
record and the Step read.

One table decides which records reach a client: a record kind not in
``MAPPED_KINDS`` maps to nothing, and so does a run event type not in
``MAPPED_RUN_EVENTS``. Every kind the delivery translator can log and every
canonical run event type is either mapped or named hidden here, so a new one
is hidden until it is classified (a test holds this).
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from common.observability import events as E
from common.observability import log_id
from common.utils.logger import get_logger
from models.session import (
    SessionClientQuestion,
    SessionClosedEvent,
    SessionState,
    SessionStepEnded,
    SessionStepEvent,
    SessionStepStatus,
    SessionStreamEnd,
    SessionStreamEndReason,
)
from session.models import SessionRecord, SessionStepRecord
from session.waiter import TERMINAL_STATUSES, CorrelatedOutcome, asks_before_run

if TYPE_CHECKING:
    # Types only: ``session.protocols`` names this module's stream type.
    from session.protocols import (
        CallerCheck,
        ConversationEventsPort,
        ConversationWakeups,
        WakeupSubscription,
    )

logger = get_logger(__name__)
# Listener closes still running after their stream was canceled.
_CLOSING: set[asyncio.Task[None]] = set()

STEP_STATE = "step_state"
QUESTION = "question"
SESSION_CLOSED = "session_closed"
STREAM_END = "stream_end"

# The SSE reconnect delay a client is told, in milliseconds.
RETRY_MS = 3000
# A heartbeat comment, a re-read of the log and the Session, and the caller's
# re-check, this often while nothing wakes the stream.
HEARTBEAT_SECONDS = 15.0
# While a missing seq holds the read back, read again this soon.
HOLE_RETRY_SECONDS = 0.5
# A missing seq still missing this long is sealed with a tombstone: far beyond
# a fallback writer's one round trip between its counter step and its insert.
HOLE_SEAL_SECONDS = 10.0
# The Session record is read again at most this often on wake-ups.
RECORD_REFRESH_SECONDS = 1.0
READ_PAGE = 200
# Re-checks of the caller that may fail in a row before the stream ends.
CALLER_CHECK_FAILURES = 3

_RUN_EVENT = "run_event"
_PROCESSING_STATUS = "processing_status"
_HITL_REQUEST = "hitl_request"

# Run event type -> the Step's state; None: the Step ended, read it.
_RUN_STATES: dict[str, SessionState | None] = {
    "run_started": "working",
    "run_resumed": "working",
    "run_waiting_input": "waiting_on_owner",
    "run_settled": None,
}
MAPPED_RUN_EVENTS = frozenset(_RUN_STATES)
# Turns, messages, tool calls and model decisions: what only the owner sees.
HIDDEN_RUN_EVENTS = frozenset(
    {
        "turn_start",
        "turn_end",
        "message_start",
        "message_update",
        "message_end",
        "tool_execution_start",
        "tool_execution_update",
        "tool_execution_end",
        "retry_scheduled",
        "model_decision",
    }
)
# A ``hitl_request`` maps only while a Step with no Run waits for the owner.
MAPPED_KINDS = frozenset({_RUN_EVENT, _PROCESSING_STATUS, _HITL_REQUEST})
# Answers, replies and their deltas, tasks, artifacts, errors:
# the reply reaches the client on the ended Step's event, read from the
# stored message; the rest only the owner sees (A3 adds question events).
HIDDEN_KINDS = frozenset(
    {
        "agent_response",
        "agent_response_partial",
        "artifact_update",
        "cancellation",
        "client_question",
        "error",
        "hitl_response",
        "task_submitted",
        "task_update",
    }
)

StepReader = Callable[[str], Awaitable[SessionStepRecord | None]]
# None: the Session is gone, so nothing is sent.
EndedReader = Callable[
    [SessionStepRecord, int],
    Awaitable[tuple[SessionStepStatus, CorrelatedOutcome] | None],
]


@dataclass(frozen=True, slots=True)
class _Signal:
    """What a record says about one request; no payload value beyond it."""

    request_id: str
    # The Step's state; None when the Step may have ended (read it).
    state: SessionState | None
    # A processing status: it ends only a Step whose log has no run event.
    from_status: bool
    # The owner's question of a Step that has no Run yet.
    before_run: bool = False


def _signal(record: dict[str, Any]) -> _Signal | None:
    payload = record.get("payload_public")
    if not isinstance(payload, dict):
        return None
    kind = record.get("kind")
    if kind == _RUN_EVENT:
        event_type = payload.get("type")
        request_id = payload.get("correlation_id")
        if not isinstance(event_type, str) or event_type not in _RUN_STATES:
            return None
        if not isinstance(request_id, str) or not request_id:
            return None
        return _Signal(request_id, _RUN_STATES[event_type], from_status=False)
    if kind == _PROCESSING_STATUS:
        request_id = payload.get("client_request_id")
        if payload.get("status") not in TERMINAL_STATUSES:
            return None
        if not isinstance(request_id, str) or not request_id:
            return None
        return _Signal(request_id, None, from_status=True)
    if kind == _HITL_REQUEST and asks_before_run(payload):
        request_id = payload.get("client_request_id")
        if not isinstance(request_id, str) or not request_id:
            return None
        return _Signal(
            request_id, "waiting_on_owner", from_status=False, before_run=True
        )
    return None


class ClientEvents:
    """Maps one Session's log records to client events, for one stream.

    Each Step record looked up is cached for the life of the stream (and each
    request id that is not a Step of this Session): the fields the mapping
    uses never change after the Step is written, except its client's cancel.
    An ended event always reads its Step again: for that cancel, and for a
    Step recorded only after its Run began (a replay of a request whose first
    step write failed), so its end is never hidden by an earlier miss.
    ``read_ended`` is the Step read with its scan bounded at one record.
    """

    def __init__(
        self,
        session_id: str,
        *,
        read_step: StepReader,
        read_ended: EndedReader,
    ) -> None:
        self._session_id = session_id
        self._read_step = read_step
        self._read_ended = read_ended
        self._steps: dict[str, SessionStepRecord | None] = {}

    async def event(self, record: dict[str, Any]) -> SessionStepEvent | None:
        """The client event of one record, or None when it maps to nothing."""
        signal = _signal(record)
        if signal is None:
            return None
        if signal.state is not None:
            step = await self._step(signal.request_id)
            if step is None:
                return None
            if signal.before_run and not await self.waits_at(step, record):
                return None
            return SessionStepEvent(
                session_id=self._session_id,
                step_id=step.step_id,
                client_request_id=signal.request_id,
                state=signal.state,
                at=record.get("ts"),
            )
        fresh = await self._read_step(signal.request_id)
        if fresh is None:
            return None
        read = await self._read_ended(fresh, int(record.get("room_seq") or 0))
        if read is None:
            return None
        status, outcome = read
        if signal.from_status and outcome.seen:
            # The Step started; its own settlement ends it.
            return None
        return SessionStepEnded(
            session_id=self._session_id,
            step_id=status.step_id,
            client_request_id=signal.request_id,
            state=status.state,
            reason=status.reason,
            at=record.get("ts"),
            text=status.text,
            agent_id=status.agent_id,
            agent_name=status.agent_name,
            reply=status.reply,
            sent_at=status.sent_at,
            replied_at=status.replied_at,
            reply_files=status.reply_files,
            error=status.error,
            question_states=status.question_states,
            question_states_partial=status.question_states_partial,
        )

    async def waits_at(self, step: SessionStepRecord, record: dict[str, Any]) -> bool:
        """Whether a Step with no Run still waits for the owner at ``record``.

        A cancel can cross the creation of the question, whose record then
        comes after the Step's end. No later record would correct the stream,
        so the log up to this one decides.
        """
        read = await self._read_ended(step, int(record.get("room_seq") or 0))
        if read is None:
            return False
        _status, outcome = read
        return not outcome.seen and not outcome.not_started

    async def step_for(self, request_id: str) -> SessionStepRecord | None:
        return await self._step(request_id)

    async def _step(self, request_id: str) -> SessionStepRecord | None:
        if request_id not in self._steps:
            self._steps[request_id] = await self._read_step(request_id)
        return self._steps[request_id]


@dataclass(frozen=True, slots=True)
class ClientFrame:
    """One frame of the stream; ``event`` None is a heartbeat comment."""

    event: str | None
    data: dict[str, Any] | None = None
    id: int | None = None


def _end(reason: SessionStreamEndReason) -> ClientFrame:
    return ClientFrame(STREAM_END, SessionStreamEnd(reason=reason).model_dump())


@dataclass(eq=False)
class StreamSlot:
    """A stream's place among the open streams; released when it ends."""

    session_id: str
    _slots: StreamSlots
    _on_replace: Callable[[], None] | None = None
    replaced: bool = False
    released: bool = False

    def on_replace(self, callback: Callable[[], None]) -> None:
        self._on_replace = callback
        if self.replaced:
            callback()

    def release(self) -> None:
        if not self.released:
            self.released = True
            self._slots._release(self)

    def _replace(self) -> None:
        self.replaced = True
        self.released = True
        if self._on_replace is not None:
            self._on_replace()


@dataclass
class StreamSlots:
    """The open client event streams of this process.

    A Session full of streams ends its oldest (``replaced``) to admit a new
    one: every stream of a Session belongs to its one client, and a client
    that reconnects quickly can meet its own dead connections. A full
    instance refuses: there the streams belong to many Sessions.

    A replaced slot leaves the count at once, while its stream may still be
    finishing a write; the instance limit is therefore a bound on admitted
    streams, briefly exceeded by streams that were told to end.
    """

    per_session: int
    per_instance: int
    _by_session: dict[str, OrderedDict[int, StreamSlot]] = field(default_factory=dict)
    _count: int = 0

    def acquire(self, session_id: str) -> StreamSlot | None:
        """A slot for a new stream of this Session; None when the instance
        is full."""
        streams = self._by_session.setdefault(session_id, OrderedDict())
        if len(streams) >= self.per_session:
            _key, oldest = streams.popitem(last=False)
            self._count -= 1
            oldest._replace()
        elif self._count >= self.per_instance:
            if not streams:
                self._by_session.pop(session_id, None)
            return None
        slot = StreamSlot(session_id, self)
        streams[id(slot)] = slot
        self._count += 1
        return slot

    @property
    def open_streams(self) -> int:
        return self._count

    def _release(self, slot: StreamSlot) -> None:
        streams = self._by_session.get(slot.session_id)
        if streams is None or streams.pop(id(slot), None) is None:
            return
        self._count -= 1
        if not streams:
            self._by_session.pop(slot.session_id, None)


RecordReader = Callable[[], Awaitable[SessionRecord | None]]
SessionStepReader = Callable[[str], Awaitable[SessionStepRecord | None]]
IdleCheck = Callable[[str], Awaitable[bool]]
Waiter = Callable[[asyncio.Event, float], Awaitable[bool]]


async def wait_for_signal(signal: asyncio.Event, timeout: float) -> bool:
    """Wait for the signal or the timeout; whether the signal was set."""
    try:
        await asyncio.wait_for(signal.wait(), timeout)
    except TimeoutError:
        return signal.is_set()
    return True


@dataclass(slots=True)
class _Hole:
    room_seq: int
    since: float


class SessionEventStream:
    """One client's stream of its Session's events, from a cursor on.

    It reads the container's log after the cursor, in order, and keeps only
    the contiguous prefix: it stops at a missing seq as the owner's snapshot
    does, and asks ``delivery`` to seal one still missing after
    ``HOLE_SEAL_SECONDS``. A tombstone moves the cursor and sends nothing.
    The cursor moves to a record's seq once its event is written. A wake-up
    (a broadcast to the container, or the facade's wake on close and delete)
    makes it read again; the heartbeat reads again too, since tombstones and
    a lost wake-up wake nothing. It re-checks its caller on each heartbeat
    with ``still_current`` and holds no token.
    """

    def __init__(
        self,
        *,
        session_id: str,
        client_id: str,
        after: int,
        read_record: RecordReader,
        read_step: SessionStepReader,
        read_ended: Callable[
            [SessionRecord, SessionStepRecord, int],
            Awaitable[tuple[SessionStepStatus, CorrelatedOutcome] | None],
        ],
        idle: IdleCheck,
        read_questions: (
            Callable[[str], Awaitable[list[SessionClientQuestion] | None]] | None
        ) = None,
        events: ConversationEventsPort,
        wakeups: ConversationWakeups,
        still_current: CallerCheck,
        clock: Callable[[], float] = time.monotonic,
        wait: Waiter = wait_for_signal,
    ) -> None:
        self.session_id = session_id
        self.client_id = client_id
        self.cursor = after
        self._after = after
        self._read_record = read_record
        self._idle = idle
        self._read_questions = read_questions
        # Per request id, the (interaction, round) a ``held`` record held
        # last, until its reply or pass on, ``run_waiting_input`` or the
        # Step's end, in log order (R19).
        self._held_pairs: dict[str, tuple[object, object]] = {}
        self._events = events
        self._wakeups = wakeups
        self._still_current = still_current
        self._clock = clock
        self._wait = wait
        self._signal = asyncio.Event()
        self._end_reason: SessionStreamEndReason | None = None
        self._listener: WakeupSubscription | None = None
        self._record: SessionRecord | None = None
        self._hole: _Hole | None = None
        self._failed_checks = 0
        self.events_sent = 0
        self._mapper = ClientEvents(
            session_id, read_step=read_step, read_ended=self._read_ended_now
        )
        self._read_ended = read_ended

    def attach(self, slot: StreamSlot) -> None:
        """End the stream with ``replaced`` when a newer one takes its slot."""
        slot.on_replace(lambda: self.end("replaced"))

    def end(self, reason: SessionStreamEndReason) -> None:
        if self._end_reason is None:
            self._end_reason = reason
        self._signal.set()

    async def frames(self) -> AsyncIterator[ClientFrame]:
        """The stream's frames; logs its start and its end."""
        started = self._clock()
        reason = "disconnected"
        logger.emit(
            E.SESSION_EVENTS_STREAM_OPENED,
            session_id=log_id(self.session_id),
            client_id=log_id(self.client_id),
            after=self._after,
        )
        try:
            async for frame in self._run():
                if frame.event == STREAM_END and frame.data is not None:
                    reason = str(frame.data["reason"])
                if frame.event is not None:
                    self.events_sent += 1
                yield frame
        except Exception as exc:
            reason = "failed"
            logger.emit(
                E.SESSION_EVENTS_STREAM_FAILED,
                exc=exc,
                session_id=log_id(self.session_id),
            )
        finally:
            listener, self._listener = self._listener, None
            try:
                if listener is not None:
                    try:
                        # Shielded: a disconnect cancels this generator, and a
                        # half-done close would leave the listener in its room.
                        await asyncio.shield(self._closing(listener))
                    except Exception:
                        # Logged by the close task's own callback, which also
                        # runs when a disconnect stopped this wait.
                        pass
            finally:
                self._log_ended(reason, started)

    def _closing(self, listener: WakeupSubscription) -> asyncio.Task[None]:
        """The listener's close as a task kept until done, so a cancel of the
        stream neither collects it nor hides its failure."""
        task = asyncio.ensure_future(listener.close())
        _CLOSING.add(task)

        def done(finished: asyncio.Task[None]) -> None:
            _CLOSING.discard(finished)
            if not finished.cancelled() and finished.exception() is not None:
                logger.emit(
                    E.SESSION_EVENTS_STREAM_FAILED,
                    exc=finished.exception(),
                    session_id=log_id(self.session_id),
                )

        task.add_done_callback(done)
        return task

    def _log_ended(self, reason: str, started: float) -> None:
        logger.emit(
            E.SESSION_EVENTS_STREAM_ENDED,
            session_id=log_id(self.session_id),
            client_id=log_id(self.client_id),
            reason=reason,
            events_sent=self.events_sent,
            duration_ms=int((self._clock() - started) * 1000),
        )

    async def _run(self) -> AsyncIterator[ClientFrame]:  # noqa: C901
        closed_sent = False
        refresh_due = True
        last_refresh: float | None = None
        next_heartbeat = self._clock() + HEARTBEAT_SECONDS
        while True:
            if self._end_reason is not None:
                yield _end(self._end_reason)
                return
            now = self._clock()
            if refresh_due and (
                last_refresh is None or now - last_refresh >= RECORD_REFRESH_SECONDS
            ):
                self._record = await self._read_record()
                last_refresh = now
                refresh_due = False
            record = self._record
            if record is None or record.deleting_at is not None:
                # Nothing more is read: the data is being removed.
                yield _end("deleted")
                return
            conversation_id = record.conversation_id
            if conversation_id and self._listener is None:
                try:
                    self._listener = await self._wakeups.listen(
                        conversation_id, self._signal.set
                    )
                except ConnectionRefusedError:
                    # Draining, or the container cannot be subscribed:
                    # delivery logged why; the client reconnects.
                    yield _end("restart")
                    return
            if self._listener is not None and not self._listener.active:
                yield _end("restart")
                return
            if conversation_id:
                async for frame in self._read_log(conversation_id):
                    yield frame
                if self._deleted:
                    yield _end("deleted")
                    return
                if self._stopping:
                    # The loop's top sends the end at once.
                    continue
                # A fresh ended read may have seen the close first.
                record = self._record or record
            if record.status == "closed" and not closed_sent:
                # After the log read so far: a client that connects to a
                # closed Session gets the rest of the log first.
                closed_sent = True
                yield ClientFrame(
                    SESSION_CLOSED,
                    SessionClosedEvent(
                        session_id=self.session_id, closed_at=record.closed_at
                    ).model_dump(mode="json"),
                )
            if await self._close_finished(record, conversation_id):
                # A delete closes first: read once more so a delete that
                # follows its own close ends the stream as ``deleted``.
                self._record = await self._read_record()
                yield _end("deleted" if self._deleted else "closed")
                return
            timeout = next_heartbeat - self._clock()
            if self._hole is not None:
                timeout = min(timeout, HOLE_RETRY_SECONDS)
            if refresh_due and last_refresh is not None:
                timeout = min(
                    timeout, last_refresh + RECORD_REFRESH_SECONDS - self._clock()
                )
            woke = await self._wait(self._signal, max(timeout, 0.0))
            self._signal.clear()
            if woke:
                refresh_due = True
            if self._end_reason is None and self._clock() >= next_heartbeat:
                if not await self._caller_current():
                    self.end("unauthorized")
                    continue
                yield ClientFrame(None)
                refresh_due = True
                last_refresh = None
                next_heartbeat = self._clock() + HEARTBEAT_SECONDS

    async def _read_log(  # noqa: C901
        self, conversation_id: str
    ) -> AsyncIterator[ClientFrame]:
        """Send the log's contiguous prefix after the cursor; note a hole."""
        while True:
            page = await self._events.read_range(
                conversation_id,
                after=self.cursor,
                limit=READ_PAGE,
                include_skipped=True,
            )
            gap = False
            for record in page:
                if self._stopping:
                    # Ended (replaced) or draining: stop paging the backlog.
                    return
                room_seq = int(record.get("room_seq") or 0)
                if room_seq <= self.cursor:
                    continue
                if room_seq > self.cursor + 1:
                    gap = True
                    break
                if record.get("kind") != "skipped":
                    for extra in await self._question_frames(record, room_seq):
                        yield extra
                    if self._deleted:
                        return
                    event = await self._mapper.event(record)
                    if self._deleted:
                        return
                    if event is not None:
                        yield ClientFrame(
                            STEP_STATE, event.model_dump(mode="json"), room_seq
                        )
                self.cursor = room_seq
            if gap or len(page) < READ_PAGE:
                break
        await self._note_hole(conversation_id)

    async def _question_frames(  # noqa: C901
        self, record: dict[str, Any], room_seq: int
    ) -> list[ClientFrame]:
        """The ``question`` frames one record adds, before its step_state.

        A held ``client_question`` gives the question and a waiting_on_client
        step_state; a ``run_waiting_input``, or the ``hitl_request`` of a Step
        with no Run, gives a with_owner question for a client with the grant.
        A failed read sends the step_state alone.
        """
        record_now = self._record
        if (
            self._read_questions is None
            or record_now is None
            or record_now.agent_questions != "client"
        ):
            return []
        payload = record.get("payload_public")
        if not isinstance(payload, dict):
            return []
        kind = record.get("kind")
        request_id = payload.get("client_request_id") or payload.get("correlation_id")
        if not isinstance(request_id, str) or not request_id:
            return []
        if kind == "client_question":
            action = payload.get("action")
            interaction_id = payload.get("interaction_id")
            round_ = payload.get("round", 0)
            pair = (interaction_id, round_)
            if action in {"replied", "passed_on"}:
                # The waiter's rule, in log order (R19): only the record of
                # the pair held last for this request clears it, and a reply
                # then sends ``working`` (R17). No question is read.
                if self._held_pairs.get(request_id) != pair:
                    return []
                del self._held_pairs[request_id]
                if action == "passed_on":
                    return []
                return await self._replied_frames(record, request_id, room_seq)
            if action != "held":
                return []
            self._held_pairs[request_id] = pair
            questions = await self._questions(request_id)
            if questions is None:
                return []
            question = next(
                (item for item in questions if item.question_id == interaction_id),
                None,
            )
            frames: list[ClientFrame] = []
            if (
                question is not None
                and question.status == "held"
                and question.round == round_
            ):
                # The record's round and the list's agree: the question
                # offered is the one this record holds.
                frames.append(ClientFrame(QUESTION, question.model_dump(mode="json")))
            step = await self._mapper.step_for(request_id)
            if step is not None:
                frames.append(
                    ClientFrame(
                        STEP_STATE,
                        SessionStepEvent(
                            session_id=self.session_id,
                            step_id=step.step_id,
                            client_request_id=request_id,
                            state="waiting_on_client",
                            at=record.get("ts"),
                        ).model_dump(mode="json"),
                        id=room_seq,
                    )
                )
            return frames
        if kind == _RUN_EVENT and payload.get("type") in {
            "run_waiting_input",
            "run_settled",
        }:
            # The question went to the owner, or the Step ended.
            self._held_pairs.pop(request_id, None)
        if kind == _RUN_EVENT and payload.get("type") == "run_waiting_input":
            nested = payload.get("payload")
            return await self._owner_question_frames(
                request_id,
                payload.get("interaction_id")
                or (nested.get("interaction_id") if isinstance(nested, dict) else None),
            )
        if kind == _HITL_REQUEST and asks_before_run(payload):
            step = await self._mapper.step_for(request_id)
            if step is None or not await self._mapper.waits_at(step, record):
                return []
            return await self._owner_question_frames(
                request_id, payload.get("interaction_id")
            )
        return []

    async def _owner_question_frames(
        self, request_id: str, interaction_id: object
    ) -> list[ClientFrame]:
        """The question now with the owner, if its client may see it."""
        if not isinstance(interaction_id, str) or not interaction_id:
            return []
        return [
            ClientFrame(QUESTION, item.model_dump(mode="json"))
            for item in await self._questions(request_id) or []
            if item.status == "with_owner" and item.question_id == interaction_id
        ]

    async def _replied_frames(
        self, record: dict[str, Any], request_id: str, room_seq: int
    ) -> list[ClientFrame]:
        step = await self._mapper.step_for(request_id)
        if step is None:
            return []
        return [
            ClientFrame(
                STEP_STATE,
                SessionStepEvent(
                    session_id=self.session_id,
                    step_id=step.step_id,
                    client_request_id=request_id,
                    state="working",
                    at=record.get("ts"),
                ).model_dump(mode="json"),
                id=room_seq,
            )
        ]

    async def _questions(self, request_id: str) -> list[SessionClientQuestion] | None:
        assert self._read_questions is not None
        try:
            return await self._read_questions(request_id)
        except Exception as exc:
            logger.emit(
                E.SESSION_EVENTS_QUESTION_READ_FAILED,
                exc=exc,
                session_id=log_id(self.session_id),
            )
            return []

    async def _note_hole(self, conversation_id: str) -> None:
        """A seq the counter passed with no record holds the read back; one
        still missing after ``HOLE_SEAL_SECONDS`` is sealed."""
        if await self._events.latest_seq(conversation_id) <= self.cursor:
            self._hole = None
            return
        missing = self.cursor + 1
        now = self._clock()
        if self._hole is None or self._hole.room_seq != missing:
            self._hole = _Hole(missing, now)
            return
        if now - self._hole.since >= HOLE_SEAL_SECONDS:
            await self._events.seal_hole(conversation_id, missing)
            self._hole = None
            # Read past it at once.
            self._signal.set()

    async def _close_finished(
        self, record: SessionRecord, conversation_id: str | None
    ) -> bool:
        """A closed Session whose close finished, with no Run and no start
        left, once the stream has read to the latest seq after that check.
        Without a container there is nothing to wait for."""
        if record.status != "closed" or record.close_pending_at is not None:
            return False
        if not conversation_id:
            return True
        if self._hole is not None or not await self._idle(conversation_id):
            return False
        return self.cursor >= await self._events.latest_seq(conversation_id)

    async def _caller_current(self) -> bool:
        try:
            current = await self._still_current()
        except Exception as exc:
            self._failed_checks += 1
            logger.emit(
                E.SESSION_EVENTS_CALLER_CHECK_FAILED,
                exc=exc,
                session_id=log_id(self.session_id),
                client_id=log_id(self.client_id),
            )
            # A store outage must not keep a revoked caller streaming.
            return self._failed_checks < CALLER_CHECK_FAILURES
        self._failed_checks = 0
        return current

    async def _read_ended_now(
        self, step: SessionStepRecord, until: int
    ) -> tuple[SessionStepStatus, CorrelatedOutcome] | None:
        """The ended Step read with the Session as it is now: a close's
        cancels must read ``closed`` even before the next refresh."""
        record = await self._read_record()
        self._record = record
        if record is None or record.deleting_at is not None:
            # The log read stops here; the loop ends with ``deleted``.
            return None
        return await self._read_ended(record, step, until)

    @property
    def _stopping(self) -> bool:
        listener = self._listener
        return self._end_reason is not None or (
            listener is not None and not listener.active
        )

    @property
    def _deleted(self) -> bool:
        record = self._record
        return record is None or record.deleting_at is not None


__all__ = [
    "QUESTION",
    "ClientFrame",
    "SESSION_CLOSED",
    "STREAM_END",
    "SessionEventStream",
    "StreamSlot",
    "StreamSlots",
    "Waiter",
    "wait_for_signal",
    "HIDDEN_KINDS",
    "HIDDEN_RUN_EVENTS",
    "MAPPED_KINDS",
    "MAPPED_RUN_EVENTS",
    "STEP_STATE",
    "ClientEvents",
]
