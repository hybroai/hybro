"""The Session event stream of a turn's batch, and the notes it leaves.

``StreamReader`` is a child task of the turn: it reads the Session's event
stream and enqueues each ``step_state`` as a ``StepNote`` in the turn's
mailbox. It never writes the turn. Each way it can end reaches the task as
one ``StreamFailed`` note with a fixed reason; a reader that ends any other
way is seen by its done-callback, which enqueues ``internal_error``, so a
batch's wait never outlives its reader.

``TurnNotes`` is the task's ``apply``: it keeps, in memory, the latest state
of each Step the batch watches and the stream's cursor, and wakes the
batch's wait.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from chat.orchestrator.client import (
    ClientApi,
    ClientApiBadEvent,
    ClientApiBadResponse,
    ClientApiError,
    ClientApiUnauthorized,
    ClientApiUnavailable,
    SessionClosedItem,
    SessionGone,
    StepStateItem,
    StreamDropped,
    StreamEndItem,
    StreamItem,
    StreamLimited,
    StreamOpenedItem,
)
from common.observability import events as E
from common.observability import log_id
from common.utils.logger import get_logger
from models.session import SessionStepEvent

logger = get_logger(__name__)

# The stream ends that mean the Session closed or is gone.
_CLOSED_ENDS = frozenset({"closed", "deleted", "session_closed"})

# The ended states of a Step (``models/session.py``, ``session/projection.py``).
ENDED_STATES = frozenset({"completed", "failed", "denied", "rejected", "closed"})
# The states of a Step that waits on someone: a note of one marks the Step
# due for a read (B5 plan 4.3.2).
_WAITING = frozenset({"waiting_on_client", "waiting_on_owner"})
# The ends whose question states decide the call's result and the turn's: a
# rejected Step's rule's ask (D25), a failed Step's expired question (4.9).
_DECIDED_BY_QUESTIONS = frozenset({"rejected", "failed"})


def undecided_end(step: object) -> bool:
    """Whether an ended Step's event or read decides nothing yet: its
    question states are partial and decide its result (4.6, I6). The Step
    is read again, as an undecided read is."""

    return getattr(step, "state", None) in _DECIDED_BY_QUESTIONS and bool(
        getattr(step, "question_states_partial", False)
    )


_FIRST_BACKOFF = 0.5
_MAX_BACKOFF = 8.0
# Continuous failure this long ends the turn (old 5.10's bound while the
# turn's clock is stopped).
FAILING_LIMIT_SECONDS = 600.0
# A connection open this long was alive, though it delivered nothing: the
# core's 15-s heartbeats (which the client skips) kept it open, and the
# client drops a connection silent for 45 s.
HEALTHY_CONNECTION_SECONDS = 60.0


@dataclass(frozen=True, slots=True)
class StepNote:
    """One ``step_state`` of the stream, with its SSE id."""

    generation: int
    event_id: int | None
    event: SessionStepEvent


@dataclass(frozen=True, slots=True)
class AnswerNote:
    """The port's outcome for a card answer (B5 plan 4.8): ``accepted``
    with its texts, ``refused`` (a 409), ``uncertain`` (a 503) or ``failed``;
    ``decided`` for a ``request_user_input`` card's stored decision (4.11).
    Enqueued on every exit, before the in-flight count drops.
    ``frames_failed``: the port's frames for an accepted answer did not all
    get written, so the task writes the missing ones."""

    interaction_id: str
    round: int
    outcome: str
    texts: dict[str, str] | None = None
    frames_failed: bool = False


@dataclass(frozen=True, slots=True)
class StreamFailed:
    """The reader ended; ``reason`` is a fixed code. ``session_closed`` goes
    to the close handler and ``cursor_ahead`` to the cursor reset (B4 2.5,
    2.6); any other reason is the one the turn ends with."""

    generation: int
    reason: str


class TurnNotes:
    """The turn task's in-memory view of what its stream reported."""

    def __init__(self) -> None:
        self.generation = 0
        self.watch: set[str] = set()
        self.steps: dict[str, SessionStepEvent] = {}
        # The Steps due for a read (B5 plan 4.3.2), and the Steps whose call
        # is in a question state, read on a ``working`` note too. The task
        # sets ``questioned``; a note only marks a Step due (I4).
        self.due: set[str] = set()
        self.questioned: set[str] = set()
        # The port's answer outcomes, in order, not yet applied by the task.
        self.answers: list[AnswerNote] = []
        self.cursor: int | None = None
        self.failed: StreamFailed | None = None
        self.changed = asyncio.Event()

    def next_generation(self) -> int:
        """Start a new reader's generation; an older reader's end is ignored."""

        self.generation += 1
        self.failed = None
        return self.generation

    def apply(self, message: object) -> None:
        if isinstance(message, StepNote):
            self._apply_step(message)
        elif isinstance(message, AnswerNote):
            self.answers.append(message)
            self.changed.set()
        elif isinstance(message, StreamFailed):
            if message.generation != self.generation or self.failed is not None:
                return
            self.failed = message
            self.changed.set()

    def _apply_step(self, message: StepNote) -> None:
        if message.generation != self.generation:
            # An older reader's note, left in the mailbox after it stopped.
            return
        if message.event_id is not None and (
            self.cursor is None or message.event_id > self.cursor
        ):
            self.cursor = message.event_id
        step_id = message.event.step_id
        if step_id not in self.watch:
            return
        current = self.steps.get(step_id)
        if current is not None and current.state in ENDED_STATES:
            # A Step that ended never goes back to working.
            return
        if undecided_end(message.event):
            # Not an end yet: the read by id decides it.
            self.due.add(step_id)
            self.changed.set()
            return
        self.steps[step_id] = message.event
        state = message.event.state
        if state in _WAITING or (state == "working" and step_id in self.questioned):
            self.due.add(step_id)
        self.changed.set()

    def take_due(self) -> set[str]:
        """The Steps due for a read, each mark cleared: a mark set while the
        reads run survives to the next wake."""

        due, self.due = self.due, set()
        return due

    def ended(self, step_id: str) -> SessionStepEvent | None:
        event = self.steps.get(step_id)
        return event if event is not None and event.state in ENDED_STATES else None


class StreamReader:
    """Reads ``client.events`` for one batch and enqueues what it reads."""

    def __init__(
        self,
        *,
        client: ClientApi,
        session_id: str,
        after: int | None,
        enqueue: Callable[[object], None],
        generation: int,
        turn_id: str,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._session_id = session_id
        self._after = after
        self._enqueue = enqueue
        self._generation = generation
        self._turn_id = turn_id
        self._sleep = sleep
        self._clock = clock
        self._ended = False
        # Whether the current connection delivered a ``step_state``.
        self._delivered = False
        # When the current connection's 2xx head arrived; ``None`` before.
        self._opened: float | None = None
        self.task: asyncio.Task[None] | None = None

    def start(self) -> asyncio.Task[None]:
        self.task = asyncio.ensure_future(self._run())
        self.task.add_done_callback(self._done)
        return self.task

    def _done(self, task: asyncio.Task[None]) -> None:
        if task.cancelled() or self._ended:
            return
        self._enqueue(StreamFailed(self._generation, "internal_error"))

    def _end(self, reason: str) -> None:
        self._ended = True
        self._enqueue(StreamFailed(self._generation, reason))

    def _failed(self, stage: str, exc: ClientApiError) -> None:
        fields = {} if exc.status is None else {"status": exc.status}
        logger.emit(
            E.CHAT_STREAM_READER_FAILED,
            turn_id=log_id(self._turn_id),
            stage=stage,
            error_class=type(exc).__name__,
            **fields,
        )

    def _reconnecting(self, reason: str, status: int | None) -> None:
        fields = {} if status is None else {"status": status}
        logger.emit(
            E.CHAT_STREAM_RECONNECT,
            turn_id=log_id(self._turn_id),
            reason=reason,
            **fields,
        )

    async def _run(self) -> None:  # noqa: C901
        backoff = _FIRST_BACKOFF
        failing_since: float | None = None
        while True:
            self._delivered = False
            # The connection counts as open from its head only: a slow
            # connect, or a 5xx however late, is not an open connection.
            self._opened = None
            status: int | None = None
            try:
                reason = await self._read()
            except StreamLimited as exc:
                reason, retry_after = "stream_limit", exc.retry_after
            except StreamDropped as exc:
                reason = "dropped" if exc.status is None else "server_error"
                status = exc.status
                retry_after = None
            except ClientApiUnauthorized:
                return self._end("client_api_unauthorized")
            except ClientApiUnavailable:
                # The client's probe gave up or the client is closed, which
                # never change. (A probe still running past its 60-s wait is
                # the third cause; the Session was opened after the probe
                # answered, so a reader does not meet it.)
                return self._end("client_api_unavailable")
            except SessionGone:
                return self._end("session_closed")
            except ClientApiBadEvent as exc:
                # A delivered event that does not validate is met again on
                # a reconnect: a contract fault.
                self._failed("bad_event", exc)
                return self._end("internal_error")
            except ClientApiError as exc:
                if exc.code == "cursor_ahead":
                    return self._end("cursor_ahead")
                if isinstance(exc, ClientApiBadResponse) or exc.code is None:
                    # Not the Client API's answer: another program may hold
                    # the port, as ``_request`` reads it.
                    self._failed("bad_response", exc)
                    return self._end("client_api_unavailable")
                return self._end("internal_error")
            else:
                if reason in _CLOSED_ENDS:
                    return self._end("session_closed")
                if reason == "unauthorized":
                    return self._end("client_api_unauthorized")
                # restart, replaced, or the core closed the stream.
                retry_after = None
            now = self._clock()
            opened = self._opened
            if self._delivered or (
                opened is not None and now - opened >= HEALTHY_CONNECTION_SECONDS
            ):
                # A connection that delivered, or stayed open, was not
                # failing: the failure clock and the backoff start again.
                # One that ended at once with nothing counts as failure.
                failing_since = None
                backoff = _FIRST_BACKOFF
            delay = backoff if retry_after is None else retry_after
            if failing_since is None:
                failing_since = now
            elif now - failing_since >= FAILING_LIMIT_SECONDS:
                return self._end("client_api_unavailable")
            self._reconnecting(reason, status)
            await self._sleep(delay)
            backoff = min(backoff * 2, _MAX_BACKOFF)

    async def _read(self) -> str:
        """Read one connection; return why it ended."""

        after = None if self._after is None else str(self._after)
        items = self._client.events(self._session_id, after=after)
        async for item in items:
            reason = self._take(item)
            if reason is not None:
                return reason
        return "ended"

    def _take(self, item: StreamItem) -> str | None:
        if isinstance(item, StreamOpenedItem):
            self._opened = self._clock()
            return None
        if isinstance(item, StepStateItem):
            self._delivered = True
            if item.event_id is not None:
                self._after = item.event_id
            self._enqueue(StepNote(self._generation, item.event_id, item.event))
            return None
        if isinstance(item, SessionClosedItem):
            return "session_closed"
        if isinstance(item, StreamEndItem):
            return item.reason
        return None


async def stop_reader(reader: StreamReader | None, turn_id: str) -> None:
    """Cancel the reader and wait for it; log an exception it ended with."""

    if reader is None or reader.task is None:
        return
    task = reader.task
    task.cancel()
    await asyncio.wait({task})
    if not task.cancelled() and task.exception() is not None:
        logger.emit(
            E.CHAT_STREAM_READER_FAILED,
            turn_id=log_id(turn_id),
            stage="reader_exit",
            error_class=type(task.exception()).__name__,
        )


__all__ = [
    "ENDED_STATES",
    "AnswerNote",
    "StepNote",
    "StreamFailed",
    "StreamReader",
    "TurnNotes",
    "undecided_end",
    "stop_reader",
]
