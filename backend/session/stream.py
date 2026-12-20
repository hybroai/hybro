"""A client's stream of its Session's Step Events, from a cursor on.

The stream registers its wait, then reads the log after its cursor in pages,
and reads again at each wake-up and each keep-alive. Only Step Events and the
Session's ``closed`` Event are sent; their ``data`` is the frame, so a replay is
the live run. The ``closed`` Event is the Session's last: the stream ends
``closed`` after it, or after the cursor's rest when the Session was closed
before the stream opened. A deleted Session has no counter: the read that finds
no Event and no counter ends the stream ``deleted``. Each keep-alive asks
``still_current`` again: three failed checks in a row, or a ``False``, end the
stream ``unauthorized``. ``EventLog.close()`` ends it ``restart``. At most
``MAX_STREAMS`` streams are open in one process.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing

from common.observability import events as E
from common.observability import get_logger, log_id
from events import EventLog
from models.session import SessionStreamEnd, SessionStreamEndReason
from session.protocols import CallerCheck, ClientFrame

logger = get_logger(__name__)

STEP_STATE = "step_state"
SESSION_CLOSED = "session_closed"
STREAM_END = "stream_end"
KEEP_ALIVE_SECONDS = 15.0
# Events per read. An ended Step's Event carries its reply (up to 1,000,000
# characters), so a replay holds at most this many of them at once.
READ_PAGE = 20
CALLER_CHECK_FAILURES = 3
MAX_STREAMS = 256


class StreamSlots:
    """The open streams of this process."""

    def __init__(self, limit: int = MAX_STREAMS) -> None:
        self._limit = limit
        self._open = 0

    def acquire(self) -> bool:
        if self._open >= self._limit:
            return False
        self._open += 1
        return True

    def release(self) -> None:
        self._open -= 1


def _end(reason: SessionStreamEndReason) -> ClientFrame:
    return ClientFrame(STREAM_END, SessionStreamEnd(reason=reason).model_dump())


class StepEventStream:
    """One admitted stream; it holds its slot until ``close``."""

    def __init__(
        self,
        *,
        events: EventLog,
        slots: StreamSlots,
        session_id: str,
        client_id: str,
        after: int,
        session_closed: bool,
        still_current: CallerCheck,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._events = events
        self._slots = slots
        self.session_id = session_id
        self.client_id = client_id
        self.cursor = after
        self._after = after
        self._session_closed = session_closed
        self._still_current = still_current
        self._clock = clock
        self._failed_checks = 0
        self._closed = False
        self.events_sent = 0

    def close(self) -> None:
        """Release the slot; repeated calls do nothing."""
        if not self._closed:
            self._closed = True
            self._slots.release()

    async def frames(self) -> AsyncIterator[ClientFrame]:
        started = self._clock()
        reason = "disconnected"
        logger.emit(
            E.SESSION_EVENTS_STREAM_OPENED,
            session_id=log_id(self.session_id),
            client_id=log_id(self.client_id),
            after=self._after,
        )
        try:
            # A disconnect closes the inner generators at once, so the
            # waiter is released now rather than when they are collected.
            async with aclosing(self._run()) as frames:
                async for frame in frames:
                    if frame.event == STREAM_END and frame.data is not None:
                        reason = str(frame.data["reason"])
                    elif frame.event is not None:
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
            self.close()
            logger.emit(
                E.SESSION_EVENTS_STREAM_ENDED,
                session_id=log_id(self.session_id),
                client_id=log_id(self.client_id),
                reason=reason,
                events_sent=self.events_sent,
                duration_ms=int((self._clock() - started) * 1000),
            )

    async def _run(self) -> AsyncIterator[ClientFrame]:
        next_keep_alive = self._clock() + KEEP_ALIVE_SECONDS
        async with self._events.waiter(self.session_id) as waiter:
            while True:
                if waiter.closed:
                    yield _end("restart")
                    return
                cursor = self.cursor
                async with aclosing(self._read()) as page:
                    async for frame in page:
                        yield frame
                if self._session_closed:
                    yield _end("closed")
                    return
                if self.cursor == cursor and await self._deleted():
                    yield _end("deleted")
                    return
                await waiter.wait(max(next_keep_alive - self._clock(), 0.0))
                if waiter.closed:
                    continue
                if self._clock() >= next_keep_alive:
                    if not await self._caller_current():
                        yield _end("unauthorized")
                        return
                    yield ClientFrame(None)
                    next_keep_alive = self._clock() + KEEP_ALIVE_SECONDS

    async def _read(self) -> AsyncIterator[ClientFrame]:
        while True:
            page = await self._events.read(
                self.session_id, after=self.cursor, limit=READ_PAGE
            )
            for event in page:
                self.cursor = event.seq
                if event.record == "step":
                    yield ClientFrame(STEP_STATE, event.data, event.seq)
                elif event.record == "session" and event.state == "closed":
                    self._session_closed = True
                    yield ClientFrame(SESSION_CLOSED, event.data)
            if len(page) < READ_PAGE:
                return

    async def _deleted(self) -> bool:
        """Every Session has a counter from the commit that opened it."""
        return await self._events.last_seq(self.session_id) == 0

    async def _caller_current(self) -> bool:
        """The caller check; a store outage is tolerated twice in a row."""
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
            return self._failed_checks < CALLER_CHECK_FAILURES
        self._failed_checks = 0
        return current


__all__ = [
    "CALLER_CHECK_FAILURES",
    "KEEP_ALIVE_SECONDS",
    "MAX_STREAMS",
    "READ_PAGE",
    "StepEventStream",
    "StreamSlots",
]
