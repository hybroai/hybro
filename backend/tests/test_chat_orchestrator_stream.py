"""The Session event stream of a turn's batch (plan section 9.4)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from chat.orchestrator.client import (
    ClientApiBadEvent,
    ClientApiBadResponse,
    ClientApiRefused,
    ClientApiUnauthorized,
    ClientApiUnavailable,
    RequestConflict,
    SessionClosedItem,
    SessionGone,
    StepStateItem,
    StreamDropped,
    StreamEndItem,
    StreamLimited,
    StreamOpenedItem,
)
from chat.orchestrator.stream import (
    FAILING_LIMIT_SECONDS,
    StepNote,
    StreamFailed,
    StreamReader,
    TurnNotes,
    stop_reader,
)
from models.session import SessionClosedEvent, SessionStepEvent
from tests._chat_orchestrator_helpers import (  # noqa: F401
    ManualClock,
    events,
    five_second_limit,
    until,
)
from tests._chat_turn_harness import ended

TURN = "turn_" + "c" * 32


def _working(step_id: str) -> SessionStepEvent:
    return SessionStepEvent(
        session_id="session-1",
        step_id=step_id,
        client_request_id=step_id,
        state="working",
    )


def _item(step_id: str, event_id: int, state: str = "working") -> StepStateItem:
    event = _working(step_id) if state == "working" else ended(step_id, state)
    return StepStateItem(event=event, event_id=event_id)


CLOSE = object()


class Source:
    """Scripted connections: each a list of items, ending with an exception,
    a stream end or ``CLOSE`` (the connection ends), or hanging when the
    last one runs out."""

    def __init__(self, *connections: list[Any]) -> None:
        self.connections = list(connections)
        self.afters: list[str | None] = []

    async def events(self, session_id: str, *, after: str | None):
        self.afters.append(after)
        if not self.connections:
            await asyncio.Event().wait()
        for item in self.connections.pop(0):
            if isinstance(item, BaseException):
                raise item
            if item is CLOSE:
                return
            yield item
        if not self.connections:
            await asyncio.Event().wait()


def _reader(source, *, after=None, clock: ManualClock | None = None):
    clock = clock or ManualClock()
    notes: list[object] = []
    reader = StreamReader(
        client=source,
        session_id="session-1",
        after=after,
        enqueue=notes.append,
        generation=1,
        turn_id=TURN,
        sleep=clock.sleep,
        clock=clock,
    )
    return reader, notes, clock


def _failures(notes: list[object]) -> list[str]:
    return [note.reason for note in notes if isinstance(note, StreamFailed)]


async def test_reconnects_with_the_last_event_id_after_a_drop(caplog):
    caplog.set_level(logging.INFO)
    source = Source([_item("s1", 7), StreamDropped()], [_item("s1", 8)])
    reader, notes, clock = _reader(source, after=5)
    reader.start()

    await clock.parked(1)
    assert clock.advance_to_next() == 0.5
    await until(lambda: len(source.afters) == 2)
    await until(lambda: len(notes) == 2)

    assert source.afters == ["5", "7"]
    assert [note.event_id for note in notes] == [7, 8]
    assert [r.reason for r in events(caplog, "chat_stream_reconnect")] == ["dropped"]
    await stop_reader(reader, TURN)
    assert _failures(notes) == []


@pytest.mark.parametrize("reason", ["restart", "replaced", "ended"])
async def test_a_stream_end_to_reconnect_starts_the_backoff_again(reason, caplog):
    caplog.set_level(logging.INFO)
    last: list[Any] = [_item("s1", 3)]
    # "ended": the core closed the connection with no end event.
    last.append(StreamEndItem(reason) if reason != "ended" else CLOSE)
    source = Source([StreamDropped()], [StreamDropped()], last, [])
    reader, notes, clock = _reader(source)
    reader.start()

    delays = []
    for _ in range(3):
        await clock.parked(1)
        before = clock.now
        delays.append(clock.advance_to_next() - before)
    await until(lambda: len(source.afters) == 4)

    assert delays == [0.5, 1.0, 0.5]
    assert source.afters[-1] == "3"
    assert [r.reason for r in events(caplog, "chat_stream_reconnect")] == [
        "dropped",
        "dropped",
        reason,
    ]
    await stop_reader(reader, TURN)


async def test_backoff_doubles_to_eight_seconds():
    source = Source(*[[StreamDropped()] for _ in range(7)])
    reader, _notes, clock = _reader(source)
    reader.start()

    delays = []
    for _ in range(6):
        await clock.parked(1)
        before = clock.now
        delays.append(clock.advance_to_next() - before)

    assert delays == [0.5, 1.0, 2.0, 4.0, 8.0, 8.0]
    await stop_reader(reader, TURN)


async def test_a_429_waits_retry_after(caplog):
    caplog.set_level(logging.INFO)
    source = Source([StreamLimited(429, "stream_limit", 7.0)], [])
    reader, _notes, clock = _reader(source)
    reader.start()

    await clock.parked(1)
    assert clock.advance_to_next() == 7.0
    await until(lambda: len(source.afters) == 2)
    assert [r.reason for r in events(caplog, "chat_stream_reconnect")] == [
        "stream_limit"
    ]
    await stop_reader(reader, TURN)


async def test_a_server_error_reconnects_as_a_drop_does(caplog):
    caplog.set_level(logging.INFO)
    source = Source([_item("s1", 7), StreamDropped(503)], [_item("s1", 8)])
    reader, notes, clock = _reader(source, after=5)
    reader.start()

    await clock.parked(1)
    assert clock.advance_to_next() == 0.5
    await until(lambda: len(notes) == 2)

    assert source.afters == ["5", "7"]
    assert [r.reason for r in events(caplog, "chat_stream_reconnect")] == [
        "server_error"
    ]
    await stop_reader(reader, TURN)
    assert _failures(notes) == []


@pytest.mark.parametrize("status", [None, 503])
async def test_ten_minutes_of_failure_ends_client_api_unavailable(status):
    source = Source(*[[StreamDropped(status)] for _ in range(400)])
    reader, notes, clock = _reader(source)
    task = reader.start()

    while not task.done():
        await clock.parked(1)
        clock.advance_to_next()
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    assert clock.now >= FAILING_LIMIT_SECONDS
    assert _failures(notes) == ["client_api_unavailable"]


async def test_empty_restarts_for_ten_minutes_end_client_api_unavailable():
    """A core that ends every new stream at once with ``restart`` delivers
    nothing: that is failure, with the doubling backoff and the bound."""

    source = Source(*[[StreamEndItem("restart")] for _ in range(400)])
    reader, notes, clock = _reader(source)
    task = reader.start()

    delays = []
    while not task.done():
        await until(lambda: task.done() or clock.parked_count == 1)
        if task.done():
            break
        before = clock.now
        delays.append(clock.advance_to_next() - before)

    assert delays[:6] == [0.5, 1.0, 2.0, 4.0, 8.0, 8.0]
    assert clock.now >= FAILING_LIMIT_SECONDS
    assert _failures(notes) == ["client_api_unavailable"]


async def test_a_slow_server_error_never_restarts_the_failure_clock():
    """A 5xx answered 61 s after the reader asked (a slow connect, then the
    answer) is a failed connection, not one that stayed open."""

    clock = ManualClock()

    class Slow(Source):
        async def events(self, session_id: str, *, after: str | None):
            self.afters.append(after)
            clock.now += 61.0
            raise StreamDropped(503)
            yield  # an async generator

    source = Slow()
    reader, notes, _clock = _reader(source, clock=clock)
    task = reader.start()

    for _ in range(40):
        await until(lambda: task.done() or clock.parked_count == 1)
        if task.done():
            break
        clock.advance_to_next()

    assert _failures(notes) == ["client_api_unavailable"]
    assert len(source.afters) < 40


async def test_a_quiet_connection_that_stayed_open_restarts_the_failure_clock():
    """The core's heartbeats keep a quiet connection open; the client skips
    them, so a connection that stayed open past a dead one's 45 s was not
    failing, though it delivered nothing."""

    clock = ManualClock()
    quiet = object()

    class Quiet(Source):
        async def events(self, session_id: str, *, after: str | None):
            self.afters.append(after)
            if not self.connections:
                await asyncio.Event().wait()
            for item in self.connections.pop(0):
                if item is quiet:
                    clock.now += 660.0
                    continue
                if isinstance(item, BaseException):
                    raise item
                yield item
            if not self.connections:
                await asyncio.Event().wait()

    source = Quiet(
        [StreamDropped()],
        [StreamOpenedItem(), quiet, StreamEndItem("restart")],
        [StreamDropped()],
        [],
    )
    reader, notes, _clock = _reader(source, clock=clock)
    task = reader.start()

    delays = []
    for _ in range(3):
        await until(lambda: task.done() or clock.parked_count == 1)
        if task.done():
            break
        before = clock.now
        delays.append(clock.advance_to_next() - before)

    assert _failures(notes) == []
    await until(lambda: len(source.afters) == 4)
    assert not task.done()
    assert delays == [0.5, 0.5, 1.0]
    await stop_reader(reader, TURN)


async def test_a_connection_that_delivered_restarts_the_failure_clock(caplog):
    """Two drops more than ten minutes apart, with events between them, are
    not continuous failure; the backoff starts again too."""

    caplog.set_level(logging.INFO)
    clock = ManualClock()

    class Healthy(Source):
        async def events(self, session_id: str, *, after: str | None):
            async for item in super().events(session_id, after=after):
                yield item
                if item.event_id == 2:
                    # Events flow for eleven minutes before the next drop.
                    clock.now += 660.0

    source = Healthy(
        [StreamDropped()],
        [StreamDropped()],
        [_item("s1", 1), _item("s1", 2), StreamDropped()],
        [StreamDropped()],
        [],
    )
    reader, notes, _clock = _reader(source, clock=clock)
    task = reader.start()

    delays = []
    for _ in range(4):
        await until(lambda: task.done() or clock.parked_count == 1)
        if task.done():
            break
        before = clock.now
        delays.append(clock.advance_to_next() - before)

    assert _failures(notes) == []
    await until(lambda: len(source.afters) == 5)
    assert not task.done()
    assert delays == [0.5, 1.0, 0.5, 1.0]
    await stop_reader(reader, TURN)


@pytest.mark.parametrize(
    ("ending", "reason"),
    [
        (StreamEndItem("unauthorized"), "client_api_unauthorized"),
        (ClientApiUnauthorized(401, "unauthorized"), "client_api_unauthorized"),
        # The Session closed or is gone: the close handler's (B4 2.6).
        (StreamEndItem("closed"), "session_closed"),
        (StreamEndItem("deleted"), "session_closed"),
        (
            SessionClosedItem(event=SessionClosedEvent(session_id="session-1")),
            "session_closed",
        ),
        (SessionGone(409, "session_closed"), "session_closed"),
        (SessionGone(404, "session_not_found"), "session_closed"),
        (ClientApiRefused(409, "cursor_ahead"), "cursor_ahead"),
        (RequestConflict(409, "cursor_ahead"), "cursor_ahead"),
        # Not the Client API's answer: another program may hold the port.
        (ClientApiBadResponse(200, None), "client_api_unavailable"),
        (ClientApiRefused(404, None), "client_api_unavailable"),
        # A delivered event that does not validate would be met again.
        (ClientApiBadEvent(), "internal_error"),
        # Another refusal of the stream is a bug.
        (ClientApiRefused(409, "something_else"), "internal_error"),
        # The client's probe gave up or it was closed: neither changes.
        (ClientApiUnavailable("probe_timeout"), "client_api_unavailable"),
        (ClientApiUnavailable("closed"), "client_api_unavailable"),
    ],
)
async def test_an_end_reaches_the_task_once(ending, reason):
    source = Source([_item("s1", 1), ending])
    reader, notes, _clock = _reader(source)
    task = reader.start()

    await asyncio.wait({task})

    assert _failures(notes) == [reason]
    assert isinstance(notes[0], StepNote)


async def test_a_reader_that_returns_with_no_note_is_seen_by_its_callback():
    reader, notes, _clock = _reader(Source())

    async def returns() -> None:
        return None

    reader._run = returns  # type: ignore[method-assign]
    task = reader.start()
    await asyncio.wait({task})

    assert _failures(notes) == ["internal_error"]


async def test_a_reader_that_raises_is_seen_by_its_callback_and_logged(caplog):
    reader, notes, _clock = _reader(Source())

    async def raises() -> None:
        raise RuntimeError("boom with a secret")

    reader._run = raises  # type: ignore[method-assign]
    reader.start()
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert _failures(notes) == ["internal_error"]
    await stop_reader(reader, TURN)
    (record,) = events(caplog, "chat_stream_reader_failed")
    assert record.stage == "reader_exit"
    assert record.error_class == "RuntimeError"
    assert "secret" not in caplog.text


async def test_a_cancelled_reader_enqueues_nothing():
    source = Source([_item("s1", 1)])
    reader, notes, _clock = _reader(source)
    reader.start()
    await until(lambda: len(notes) == 1)

    await stop_reader(reader, TURN)

    assert reader.task is not None and reader.task.cancelled()
    assert _failures(notes) == []


# -- the task's view -----------------------------------------------------------------


def test_apply_moves_forward_only_and_ignores_unwatched_steps():
    notes = TurnNotes()
    notes.watch.add("s1")
    generation = notes.next_generation()

    notes.apply(StepNote(generation, 4, ended("s1").model_copy()))
    notes.apply(StepNote(generation, 5, _working("s1")))
    notes.apply(StepNote(generation, 9, _working("other")))
    notes.apply(StepNote(generation, 2, _working("s1")))

    assert notes.ended("s1") is not None
    assert notes.steps["s1"].state == "completed"
    assert "other" not in notes.steps
    # The cursor is the largest id applied, the unwatched step's included.
    assert notes.cursor == 9


def test_an_older_generations_failure_is_ignored():
    notes = TurnNotes()
    old = notes.next_generation()
    current = notes.next_generation()

    notes.apply(StreamFailed(old, "internal_error"))
    assert notes.failed is None
    notes.apply(StreamFailed(current, "client_api_unauthorized"))
    notes.apply(StreamFailed(current, "internal_error"))

    assert notes.failed == StreamFailed(current, "client_api_unauthorized")
    # An older generation's step note is dropped, its cursor too (B4 2.6).
    notes.watch.add("s1")
    notes.apply(StepNote(old, 11, _working("s1")))
    assert notes.cursor is None
    assert notes.steps == {}


def test_a_new_generation_clears_the_failure():
    notes = TurnNotes()
    first = notes.next_generation()
    notes.apply(StreamFailed(first, "internal_error"))

    notes.next_generation()

    assert notes.failed is None


# -- B4: the reconnect log's status and the healthy-connection clock ---------------


class Timed(Source):
    """A ``Source`` whose callable items move the clock instead of yielding."""

    async def events(self, session_id: str, *, after: str | None):
        self.afters.append(after)
        if not self.connections:
            await asyncio.Event().wait()
        for item in self.connections.pop(0):
            if callable(item) and not isinstance(item, type):
                item()
                continue
            if isinstance(item, BaseException):
                raise item
            if item is CLOSE:
                return
            yield item
        if not self.connections:
            await asyncio.Event().wait()


async def test_a_server_error_logs_its_status(caplog):
    caplog.set_level(logging.INFO)
    source = Source([StreamDropped(503)], [StreamDropped()], [])
    reader, _notes, clock = _reader(source)
    reader.start()

    for _ in range(2):
        await clock.parked(1)
        clock.advance_to_next()
    await until(lambda: len(source.afters) == 3)

    records = events(caplog, "chat_stream_reconnect")
    assert [(r.reason, getattr(r, "status", None)) for r in records] == [
        ("server_error", 503),
        ("dropped", None),
    ]
    await stop_reader(reader, TURN)


async def test_the_healthy_clock_starts_at_the_head_not_the_connect():
    """A head after 59 s, then 60 s open, resets the backoff; a head after
    59 s and a drop 2 s later does not, though the whole connection took
    61 s."""

    clock = ManualClock()

    def later(seconds: float):
        def move() -> None:
            clock.now += seconds

        return move

    source = Timed(
        [StreamDropped()],
        [later(59.0), StreamOpenedItem(), later(60.0), StreamDropped()],
        [StreamDropped()],
        [later(59.0), StreamOpenedItem(), later(2.0), StreamDropped()],
        [],
    )
    reader, notes, _clock = _reader(source, clock=clock)
    task = reader.start()

    delays = []
    for _ in range(4):
        await until(lambda: task.done() or clock.parked_count == 1)
        before = clock.now
        delays.append(clock.advance_to_next() - before)

    # Drop (0.5); healthy, reset (0.5); drop (1.0); unhealthy, doubled (2.0).
    assert delays == [0.5, 0.5, 1.0, 2.0]
    assert _failures(notes) == []
    await stop_reader(reader, TURN)


async def test_a_connection_with_no_head_never_counts_as_open():
    """A drop 61 s after the reader asked, before any head, is a failed
    connection."""

    clock = ManualClock()

    def later() -> None:
        clock.now += 61.0

    source = Timed([StreamDropped()], [later, StreamDropped()], [])
    reader, _notes, _clock = _reader(source, clock=clock)
    task = reader.start()

    delays = []
    for _ in range(2):
        await until(lambda: task.done() or clock.parked_count == 1)
        before = clock.now
        delays.append(clock.advance_to_next() - before)

    assert delays == [0.5, 1.0]
    await stop_reader(reader, TURN)
