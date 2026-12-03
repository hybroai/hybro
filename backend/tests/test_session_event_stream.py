"""The client event stream of a Session: order, resume, holes, the end rules,
the caller's re-check, the slots and the logs.

The facade runs on the fakes of ``test_session_facade``; the event log is the
real in-memory store and the clock is virtual: a wait the stream does moves
it on, and ``clock.on_sleep`` hooks append records at a given moment.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from typing import Any

import pytest

from common.dto import RunInfo, RunState
from common.errors import AppError
from session.events import (
    HEARTBEAT_SECONDS,
    HOLE_SEAL_SECONDS,
    READ_PAGE,
    ClientFrame,
    SessionEventStream,
    StreamSlots,
)
from tests.test_session_facade import (
    CLIENT,
    OWNER,
    STARTED,
    WAITING,
    Harness,
    append_event,
    final_message,
    make_harness,
    settled,
)

CONV = "conv-1"


async def _current() -> bool:
    return True


async def follow(
    h: Harness, *, after: int = 0, still_current=_current, session_id="sess-1"
) -> SessionEventStream:
    return await h.facade.follow(
        session_id,
        after=after,
        still_current=still_current,
        owner=OWNER,
        client=CLIENT,
    )


async def read(
    frames: AsyncIterator[ClientFrame], *, events: int | None = None, limit: int = 60
) -> list[ClientFrame]:
    """Frames until the stream ends, ``events`` non-heartbeat frames were
    read, or ``limit`` frames in all."""
    out: list[ClientFrame] = []
    async for frame in frames:
        out.append(frame)
        if frame.event == "stream_end" or len(out) >= limit:
            break
        if events is not None and len(_events(out)) >= events:
            break
    return out


def _events(frames: list[ClientFrame]) -> list[ClientFrame]:
    return [frame for frame in frames if frame.event is not None]


def _states(frames: list[ClientFrame]) -> list[tuple[str, str]]:
    return [
        (frame.data["step_id"], frame.data["state"])
        for frame in frames
        if frame.event == "step_state"
    ]


async def run(h: Harness, kind_payload: tuple[str, dict[str, Any]], step="cr-1"):
    kind, payload = kind_payload
    await append_event(h.events, CONV, kind, payload, step, f"run-{step}")
    return await h.events.latest_seq(CONV)


async def status(h: Harness, value: str, step: str = "cr-1") -> int:
    await h.events.append(
        conversation_id=CONV,
        kind="processing_status",
        payload_public={
            "status": value,
            "message_id": "msg-1",
            "client_request_id": step,
            "details": "SECRET details",
        },
    )
    return await h.events.latest_seq(CONV)


async def opened() -> Harness:
    """sess-1 with Step cr-1 sent; no record of it in the log yet."""
    h = make_harness()
    await h.send()
    return h


# -- One Step, several Steps ---------------------------------------------------


@pytest.mark.asyncio
async def test_one_step_from_send_to_completed():
    h = await opened()
    h.messages.add(final_message("f1", CONV, "Here is your plan."))
    await run(h, STARTED)
    settled_seq = await run(h, settled("completed", final_message_id="f1"))
    stream = await follow(h)

    frames = await read(stream.frames(), events=2)

    assert _states(frames) == [("cr-1", "working"), ("cr-1", "completed")]
    ended = frames[-1]
    assert ended.id == settled_seq
    assert ended.data["reply"] == "Here is your plan."
    assert ended.data["client_request_id"] == "cr-1"
    assert ended.data["session_id"] == "sess-1"


@pytest.mark.asyncio
async def test_two_steps_interleave_in_log_order():
    h = await opened()
    await h.send(session_id="sess-1", client_request_id="cr-2", text="Second")
    await run(h, STARTED, "cr-2")
    await run(h, STARTED, "cr-1")
    await run(h, WAITING, "cr-1")
    await run(h, settled("completed"), "cr-2")
    stream = await follow(h)

    frames = await read(stream.frames(), events=4)

    assert _states(frames) == [
        ("cr-2", "working"),
        ("cr-1", "working"),
        ("cr-1", "waiting_on_owner"),
        ("cr-2", "completed"),
    ]
    ids = [frame.id for frame in _events(frames)]
    assert ids == sorted(ids)


@pytest.mark.asyncio
async def test_a_question_and_its_answer_show_as_states_only():
    h = await opened()
    await run(h, STARTED)
    await h.events.append(
        conversation_id=CONV,
        kind="hitl_request",
        payload_public={
            "client_request_id": "cr-1",
            "interaction_id": "int-1",
            "request_id": "req-1",
            "prompt": "SECRET Allow the booking?",
        },
    )
    await run(h, WAITING)
    await h.events.append(
        conversation_id=CONV,
        kind="hitl_response",
        payload_public={
            "client_request_id": "cr-1",
            "run_id": "run-cr-1",
            "status": "responded",
            "answer_text": "SECRET yes",
            "interaction_id": "int-1",
            "request_id": "req-1",
        },
    )
    await run(h, ("run_resumed", {}))
    await run(h, settled("completed"))
    stream = await follow(h)

    frames = await read(stream.frames(), events=4)

    assert _states(frames) == [
        ("cr-1", "working"),
        ("cr-1", "waiting_on_owner"),
        ("cr-1", "working"),
        ("cr-1", "completed"),
    ]
    assert "SECRET" not in str([frame.data for frame in frames])


@pytest.mark.asyncio
async def test_a_check_rules_deny_and_an_owners_rejection():
    h = await opened()
    await h.send(session_id="sess-1", client_request_id="cr-2", text="Second")
    await run(h, STARTED)
    await run(h, settled("canceled", cancellation_code="policy", rule_id="r1"))
    await run(h, STARTED, "cr-2")
    await h.events.append(
        conversation_id=CONV,
        kind="hitl_response",
        payload_public={"run_id": "run-cr-2", "status": "canceled"},
    )
    await run(h, settled("canceled", cancellation_code="user_requested"), "cr-2")
    stream = await follow(h)

    frames = await read(stream.frames(), events=4)

    ended = [f.data for f in frames if f.data and "reply" in f.data]
    assert [(d["step_id"], d["state"], d["reason"]) for d in ended] == [
        ("cr-1", "denied", "The owner's check rule r1 denied this agent call."),
        ("cr-2", "rejected", None),
    ]


@pytest.mark.asyncio
async def test_a_cancel_before_the_run_ends_the_step_when_the_log_says_so():
    h = await opened()
    await h.facade.cancel_step("sess-1", "cr-1", owner=OWNER, client=CLIENT)
    await status(h, "canceled")
    stream = await follow(h)

    frames = await read(stream.frames(), events=1)

    [ended] = _events(frames)
    assert (ended.data["state"], ended.data["reason"]) == (
        "failed",
        "canceled:client_canceled",
    )
    assert "SECRET" not in str(ended.data)


# -- Resume --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resume_from_a_cursor_sends_only_what_follows_it():
    h = await opened()
    first = await run(h, STARTED)
    await run(h, WAITING)
    await run(h, ("run_resumed", {}))
    stream = await follow(h, after=first)

    frames = await read(stream.frames(), events=2)

    assert _states(frames) == [("cr-1", "waiting_on_owner"), ("cr-1", "working")]
    assert all(frame.id > first for frame in _events(frames))


@pytest.mark.asyncio
async def test_a_cursor_past_the_log_is_refused():
    h = await opened()
    latest = await run(h, STARTED)

    with pytest.raises(AppError) as refused:
        await follow(h, after=latest + 1)
    assert refused.value.code == "cursor_ahead"
    # The latest seq itself is fine: nothing after it yet.
    await follow(h, after=latest)


@pytest.mark.asyncio
async def test_another_clients_session_is_not_found():
    from tests.test_session_facade import CI

    h = await opened()

    with pytest.raises(AppError) as refused:
        await h.facade.follow(
            "sess-1", after=0, still_current=_current, owner=OWNER, client=CI
        )
    assert refused.value.code == "session_not_found"


# -- Holes ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_stream_stops_at_a_hole_until_the_late_record_lands():
    h = await opened()
    await run(h, STARTED)
    burned = h.events.burn_seq(CONV)
    await run(h, settled("completed"))
    stream = await follow(h)
    frames = stream.frames()

    first = await read(frames, events=1)
    assert _states(first) == [("cr-1", "working")]

    async def late_writer() -> None:
        if h.clock.now >= 2 and h.events.fill_seq(
            CONV,
            burned,
            "run_event",
            {"type": "run_waiting_input", "correlation_id": "cr-1", "payload": {}},
        ):
            h.wakeups.wake(CONV)

    h.clock.on_sleep.append(late_writer)
    rest = await read(frames, events=2)
    await frames.aclose()

    assert _states(rest) == [("cr-1", "waiting_on_owner"), ("cr-1", "completed")]
    assert [f.id for f in _events(rest)] == [burned, burned + 1]
    assert h.clock.now < HOLE_SEAL_SECONDS


@pytest.mark.asyncio
async def test_a_hole_that_never_heals_is_sealed_after_its_wait():
    h = await opened()
    await run(h, STARTED)
    burned = h.events.burn_seq(CONV)
    await run(h, settled("completed"))
    seals: list[tuple[float, int]] = []
    real_seal = h.events.seal_hole

    async def seal_hole(conversation_id: str, room_seq: int) -> bool:
        seals.append((h.clock.now, room_seq))
        return await real_seal(conversation_id, room_seq)

    h.events.seal_hole = seal_hole
    stream = await follow(h)

    frames = await read(stream.frames(), events=2)

    assert _states(frames) == [("cr-1", "working"), ("cr-1", "completed")]
    [(at, seq)] = seals
    assert seq == burned
    assert at >= HOLE_SEAL_SECONDS


@pytest.mark.asyncio
async def test_no_seal_at_the_end_of_the_log():
    h = await opened()
    await run(h, STARTED)
    seals: list[int] = []

    async def seal_hole(conversation_id: str, room_seq: int) -> bool:
        seals.append(room_seq)
        return False

    h.events.seal_hole = seal_hole
    stream = await follow(h)

    frames = await read(stream.frames(), limit=4)

    assert _states(frames) == [("cr-1", "working")]
    assert h.clock.now >= 3 * HEARTBEAT_SECONDS
    assert seals == []


# -- Close and delete -----------------------------------------------------------


@pytest.mark.asyncio
async def test_an_idle_session_closed_while_streaming_ends_without_a_heartbeat():
    h = await opened()
    await run(h, settled("completed"))
    stream = await follow(h)
    frames = stream.frames()
    assert _states(await read(frames, events=1)) == [("cr-1", "completed")]

    async def close_now() -> None:
        if not h.store.records["sess-1"].status == "closed":
            await h.facade.close("sess-1", owner=OWNER, client=CLIENT)

    h.clock.on_sleep.append(close_now)
    rest = await read(frames)
    await frames.aclose()

    assert [f.event for f in rest if f.event] == ["session_closed", "stream_end"]
    assert rest[-1].data == {"reason": "closed"}
    closed = next(f for f in rest if f.event == "session_closed")
    assert closed.data["session_id"] == "sess-1"
    assert closed.id is None
    # The wake-up ended it; no heartbeat was needed.
    assert h.clock.now < HEARTBEAT_SECONDS
    assert h.wakeups.listening == []


@pytest.mark.asyncio
async def test_a_failing_wake_is_logged_and_the_heartbeat_still_ends_the_stream(
    caplog,
):
    h = await opened()
    await run(h, settled("completed"))
    stream = await follow(h)
    frames = stream.frames()
    await read(frames, events=1)
    h.wakeups.wake_error = RuntimeError("wake failed")

    async def close_now() -> None:
        if h.store.records["sess-1"].status != "closed":
            with caplog.at_level(logging.WARNING):
                await h.facade.close("sess-1", owner=OWNER, client=CLIENT)

    h.clock.on_sleep.append(close_now)
    rest = await read(frames)

    assert rest[-1].data == {"reason": "closed"}
    assert h.clock.now >= HEARTBEAT_SECONDS
    failed = [
        r for r in caplog.records if r.getMessage() == "session_events_wake_failed"
    ]
    assert failed and failed[0].session_id == "sess-1"


@pytest.mark.asyncio
async def test_close_sends_session_closed_then_the_closed_steps_then_the_end():
    h = await opened()
    await run(h, STARTED)
    h.engine.runs = [
        RunInfo(
            run_id="run-cr-1",
            conversation_id=CONV,
            state=RunState.PROCESSING,
            trigger_message_id="msg-1",
        )
    ]
    stream = await follow(h)
    frames = stream.frames()
    assert _states(await read(frames, events=1)) == [("cr-1", "working")]

    async def close_then_settle() -> None:
        record = h.store.records["sess-1"]
        if record.status != "closed":
            await h.facade.close("sess-1", owner=OWNER, client=CLIENT)
        elif h.engine.runs and h.clock.now >= 2:
            await run(h, settled("canceled", cancellation_code="room_closed"))
            h.engine.runs = []
            h.wakeups.wake(CONV)

    h.clock.on_sleep.append(close_then_settle)
    rest = await read(frames)

    assert [f.event for f in rest if f.event] == [
        "session_closed",
        "step_state",
        "stream_end",
    ]
    assert rest[-1].data == {"reason": "closed"}
    assert _states(rest) == [("cr-1", "closed")]


@pytest.mark.asyncio
async def test_a_closed_and_finished_session_ends_at_once():
    h = await opened()
    await run(h, settled("completed"))
    await h.facade.close("sess-1", owner=OWNER, client=CLIENT)
    stream = await follow(h)

    frames = await read(stream.frames())

    assert [f.event for f in frames] == ["step_state", "session_closed", "stream_end"]
    assert h.clock.now == 0


@pytest.mark.asyncio
async def test_delete_while_streaming_ends_the_stream_and_the_session_is_gone():
    h = await opened()
    await run(h, settled("completed"))
    stream = await follow(h)
    frames = stream.frames()
    await read(frames, events=1)

    async def delete_now() -> None:
        if "sess-1" in h.store.records:
            await h.facade.delete("sess-1", owner=OWNER, client=CLIENT)

    h.clock.on_sleep.append(delete_now)
    rest = await read(frames)

    assert [f.event for f in rest if f.event] == ["stream_end"]
    assert rest[-1].data == {"reason": "deleted"}
    assert h.clock.now < HEARTBEAT_SECONDS
    with pytest.raises(AppError) as gone:
        await follow(h)
    assert gone.value.code == "session_not_found"


@pytest.mark.asyncio
async def test_a_draining_transport_ends_the_stream_with_restart():
    h = await opened()
    await run(h, STARTED)
    stream = await follow(h)
    frames = stream.frames()
    await read(frames, events=1)

    async def drain() -> None:
        h.wakeups.end_all()

    h.clock.on_sleep.append(drain)
    rest = await read(frames)

    assert rest[-1].data == {"reason": "restart"}

    h.wakeups.refuse = True
    refused = await read((await follow(h)).frames())
    assert [f.event for f in refused] == ["stream_end"]
    assert refused[-1].data == {"reason": "restart"}


# -- The caller's re-check --------------------------------------------------------


@pytest.mark.asyncio
async def test_a_caller_no_longer_current_ends_the_stream_at_the_next_heartbeat():
    h = await opened()
    await run(h, STARTED)
    checks: list[float] = []

    async def rotated() -> bool:
        checks.append(h.clock.now)
        return False

    stream = await follow(h, still_current=rotated)

    frames = await read(stream.frames())

    assert frames[-1].data == {"reason": "unauthorized"}
    assert checks == [HEARTBEAT_SECONDS]
    # The stream holds no token: only the client id and its check.
    assert "Bearer" not in repr(vars(stream))


@pytest.mark.asyncio
async def test_three_failed_rechecks_in_a_row_end_the_stream(caplog):
    h = await opened()
    await run(h, STARTED)
    answers = iter([RuntimeError("down"), True, RuntimeError("down")] * 1)
    calls = 0

    async def flaky() -> bool:
        nonlocal calls
        calls += 1
        answer = next(answers, RuntimeError("down"))
        if isinstance(answer, Exception):
            raise answer
        return answer

    stream = await follow(h, still_current=flaky)

    with caplog.at_level(logging.WARNING):
        frames = await read(stream.frames())

    assert frames[-1].data == {"reason": "unauthorized"}
    # A success resets the count: down, ok, down, down, down.
    assert calls == 5
    failed = [
        r
        for r in caplog.records
        if r.getMessage() == "session_events_caller_check_failed"
    ]
    assert len(failed) == 4


@pytest.mark.asyncio
async def test_heartbeats_are_comments_between_events():
    h = await opened()
    await run(h, STARTED)
    stream = await follow(h)

    frames = await read(stream.frames(), limit=3)

    assert [f.event for f in frames] == ["step_state", None, None]
    assert frames[1].data is None and frames[1].id is None


# -- Slots ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_fifth_stream_of_a_session_ends_the_oldest_with_replaced():
    h = await opened()
    await run(h, STARTED)
    slots = StreamSlots(per_session=4, per_instance=256)
    streams = []
    for _ in range(4):
        stream = await follow(h)
        slot = slots.acquire("sess-1")
        assert slot is not None
        stream.attach(slot)
        streams.append((stream, slot))

    newest = slots.acquire("sess-1")

    assert newest is not None
    assert slots.open_streams == 4
    oldest, oldest_slot = streams[0]
    assert oldest_slot.replaced is True
    frames = await read(oldest.frames())
    assert frames[-1].data == {"reason": "replaced"}
    # Releasing a replaced slot frees nothing twice.
    oldest_slot.release()
    assert slots.open_streams == 4
    assert all(not slot.replaced for _stream, slot in streams[1:])


def test_a_full_instance_refuses_and_a_released_slot_admits_again():
    slots = StreamSlots(per_session=4, per_instance=2)
    first = slots.acquire("a")
    assert slots.acquire("b") is not None

    assert slots.acquire("c") is None
    assert first is not None
    first.release()
    first.release()
    assert slots.acquire("c") is not None
    assert slots.open_streams == 2


def test_a_full_session_replaces_even_on_a_full_instance():
    slots = StreamSlots(per_session=1, per_instance=1)
    first = slots.acquire("a")

    second = slots.acquire("a")

    assert first is not None and first.replaced
    assert second is not None
    assert slots.open_streams == 1


# -- Costs and agreement with GET ---------------------------------------------------


@pytest.mark.asyncio
async def test_the_step_lookup_is_read_once_plus_once_per_ended_event():
    h = await opened()
    for _ in range(3):
        await run(h, STARTED)
        await run(h, WAITING)
        await run(h, ("run_resumed", {}))
    await run(h, settled("completed"))
    reads: list[str] = []
    real_step = h.store.step

    async def step(session_id: str, step_id: str):
        reads.append(step_id)
        return await real_step(session_id, step_id)

    h.store.step = step
    stream = await follow(h)

    frames = await read(stream.frames(), events=10)

    assert len(_events(frames)) == 10
    # One cached lookup, then one fresh read for the ended event.
    assert reads == ["cr-1", "cr-1"]


@pytest.mark.asyncio
async def test_an_ended_event_equals_get_and_a_replay_equals_the_live_run():
    h = await opened()
    await h.send(session_id="sess-1", client_request_id="cr-2", text="Second")
    h.messages.add(final_message("f1", CONV, "Plan A"))
    stream = await follow(h)
    live_frames = stream.frames()
    script = [
        (STARTED, "cr-1"),
        (STARTED, "cr-2"),
        (settled("completed", final_message_id="f1"), "cr-1"),
        (settled("failed", failure_code="agent_error"), "cr-2"),
    ]

    async def write_next() -> None:
        if script:
            event, step = script.pop(0)
            await run(h, event, step)
            h.wakeups.wake(CONV)

    h.clock.on_sleep.append(write_next)
    live = _events(await read(live_frames, events=4))
    await live_frames.aclose()
    replay = _events(await read((await follow(h)).frames(), events=4))

    assert [(f.id, f.data) for f in live] == [(f.id, f.data) for f in replay]
    for frame in live:
        if "reply" not in frame.data:
            continue
        got = await h.facade.step_status(
            "sess-1", frame.data["step_id"], owner=OWNER, client=CLIENT
        )
        expected = got.model_dump(mode="json", exclude={"question"})
        assert {k: frame.data[k] for k in expected} == expected


@pytest.mark.asyncio
async def test_a_replay_reads_each_ended_steps_stretch_once():
    h = await opened()
    for n in (2, 3):
        await h.send(session_id="sess-1", client_request_id=f"cr-{n}", text="More")
    ends = []
    for step in ("cr-1", "cr-2", "cr-3"):
        await run(h, STARTED, step)
        ends.append(await run(h, settled("completed"), step))
    reads: list[tuple[int, int, bool]] = []
    real = h.events.read_range

    async def read_range(conversation_id, *, after=0, limit=500, include_skipped=False):
        reads.append((after, limit, include_skipped))
        return await real(
            conversation_id, after=after, limit=limit, include_skipped=include_skipped
        )

    h.events.read_range = read_range
    stream = await follow(h)

    await read(stream.frames(), events=6)

    step_reads = [(after, limit) for after, limit, skipped in reads if not skipped]
    # One bounded read per ended Step, none past the record that ended it.
    assert len(step_reads) == 3
    assert [after + limit for after, limit in step_reads] == ends


# -- Logs ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_stream_logs_its_start_and_end_without_the_token(caplog):
    h = await opened()
    await run(h, settled("completed"))
    await h.facade.close("sess-1", owner=OWNER, client=CLIENT)
    stream = await follow(h, after=0)

    with caplog.at_level(logging.INFO):
        frames = stream.frames()
        await read(frames)
        await frames.aclose()

    by_name = {r.getMessage(): r for r in caplog.records}
    opened_log = by_name["session_events_stream_opened"]
    assert (opened_log.session_id, opened_log.client_id, opened_log.after) == (
        "sess-1",
        "no_token",
        0,
    )
    ended = by_name["session_events_stream_ended"]
    assert (ended.reason, ended.events_sent) == ("closed", 3)
    assert ended.duration_ms >= 0


@pytest.mark.asyncio
async def test_a_failing_read_ends_the_stream_and_is_logged(caplog):
    h = await opened()

    async def broken(*args, **kwargs):
        raise RuntimeError("store down")

    h.events.read_range = broken
    stream = await follow(h)

    with caplog.at_level(logging.INFO):
        frames = await read(stream.frames())

    assert frames == []
    names = [r.getMessage() for r in caplog.records]
    assert "session_events_stream_failed" in names
    ended = next(
        r for r in caplog.records if r.getMessage() == "session_events_stream_ended"
    )
    assert ended.reason == "failed"
    assert h.wakeups.listening == []


# -- Review follow-ups --------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_close_that_finishes_after_the_stream_read_it_still_wakes_it():
    h = await opened()
    await run(h, settled("completed"))
    stream = await follow(h)
    frames = stream.frames()
    await read(frames, events=1)
    gate = asyncio.Event()
    real_clear = h.store.clear_close_pending

    async def clear_later(session_id: str, *, expected: int) -> None:
        await gate.wait()
        await real_clear(session_id, expected=expected)

    h.store.clear_close_pending = clear_later
    tasks: list[asyncio.Task] = []

    async def close_slowly() -> None:
        if not tasks:
            tasks.append(
                asyncio.create_task(
                    h.facade.close("sess-1", owner=OWNER, client=CLIENT)
                )
            )
        elif h.clock.now >= 1 and not gate.is_set():
            # The stream has read the record with the close still pending.
            assert h.store.records["sess-1"].close_pending_at is not None
            gate.set()
        for _ in range(5):
            await asyncio.sleep(0)

    h.clock.on_sleep.append(close_slowly)
    rest = await read(frames)
    await frames.aclose()
    await tasks[0]

    assert [f.event for f in rest if f.event] == ["session_closed", "stream_end"]
    assert rest[-1].data == {"reason": "closed"}
    assert h.clock.now < HEARTBEAT_SECONDS


@pytest.mark.asyncio
async def test_a_delete_seen_by_an_ended_read_stops_the_replay_at_once():
    h = await opened()
    await h.send(session_id="sess-1", client_request_id="cr-2", text="Second")
    for step in ("cr-1", "cr-2"):
        await run(h, STARTED, step)
        await run(h, settled("completed"), step)
    # A record after the delete was seen is never read.
    await run(h, WAITING, "cr-1")
    real = h.events.read_range
    step_reads = 0

    async def read_range(conversation_id, *, after=0, limit=500, include_skipped=False):
        nonlocal step_reads
        if not include_skipped:
            step_reads += 1
            if step_reads == 1:
                record = h.store.records["sess-1"]
                h.store.records["sess-1"] = record.model_copy(
                    update={"deleting_at": record.opened_at}
                )
        return await real(
            conversation_id, after=after, limit=limit, include_skipped=include_skipped
        )

    h.events.read_range = read_range
    stream = await follow(h)

    frames = await read(stream.frames())

    # cr-1's ended read was in flight; cr-2's ended read sees the delete.
    assert _states(frames) == [
        ("cr-1", "working"),
        ("cr-1", "completed"),
        ("cr-2", "working"),
    ]
    assert [f.event for f in frames][-1] == "stream_end"
    assert frames[-1].data == {"reason": "deleted"}
    assert h.clock.now == 0


@pytest.mark.asyncio
async def test_wakes_re_read_the_record_at_most_once_a_second():
    h = await opened()
    await run(h, STARTED)
    reads: list[float] = []
    real_get = h.store.get

    async def get(session_id: str):
        reads.append(h.clock.now)
        return await real_get(session_id)

    h.store.get = get
    stream = await follow(h)
    frames = stream.frames()
    await read(frames, events=1)
    reads.clear()
    wakes = 0

    async def wake_often() -> None:
        nonlocal wakes
        if wakes < 6:
            wakes += 1
            h.wakeups.wake(CONV)

    h.clock.on_sleep.append(wake_often)

    async def stop_after_the_re_read() -> None:
        if reads:
            stream.end("replaced")

    h.clock.on_sleep.append(stop_after_the_re_read)
    await read(frames)
    await frames.aclose()

    # Six wakes at t=0 take one deferred re-read at t=1, not six.
    assert reads == [1.0]


@pytest.mark.asyncio
async def test_a_wake_during_a_long_replay_still_reads_what_followed():
    h = await opened()
    for _ in range(READ_PAGE + 10):
        await run(h, STARTED)
    real = h.events.read_range
    woke = False

    async def read_range(conversation_id, *, after=0, limit=500, include_skipped=False):
        nonlocal woke
        page = await real(
            conversation_id, after=after, limit=limit, include_skipped=include_skipped
        )
        if include_skipped and not woke:
            # A record lands, and its wake fires, while the replay reads.
            woke = True
            page = list(page)
            await run(h, settled("completed"))
            h.wakeups.wake(CONV)
        return page

    h.events.read_range = read_range
    stream = await follow(h)

    frames = await read(stream.frames(), events=READ_PAGE + 11, limit=1000)

    assert _states(frames)[-1] == ("cr-1", "completed")
    assert h.clock.now < HEARTBEAT_SECONDS


@pytest.mark.asyncio
async def test_a_listener_that_fails_to_close_still_logs_the_streams_end(caplog):
    h = await opened()
    await run(h, settled("completed"))
    stream = await follow(h)
    frames = stream.frames()
    await read(frames, events=1)
    [subscription] = h.wakeups.listening

    async def broken_close() -> None:
        raise RuntimeError("unsubscribe failed")

    subscription.close = broken_close
    stream.end("replaced")

    with caplog.at_level(logging.INFO):
        assert (await read(frames))[-1].data == {"reason": "replaced"}
        await frames.aclose()

    names = [r.getMessage() for r in caplog.records]
    assert "session_events_stream_failed" in names
    ended = next(
        r for r in caplog.records if r.getMessage() == "session_events_stream_ended"
    )
    assert ended.reason == "replaced"


@pytest.mark.asyncio
async def test_a_delete_after_its_own_close_ends_the_stream_as_deleted():
    h = await opened()
    await run(h, settled("completed"))
    await h.facade.close("sess-1", owner=OWNER, client=CLIENT)
    real_get = h.store.get
    gets = 0

    async def get(session_id: str):
        # The follow, the first refresh and the ended read see the close;
        # the delete lands before the end check reads the record again.
        nonlocal gets
        gets += 1
        record = await real_get(session_id)
        if gets > 3 and record is not None:
            return record.model_copy(update={"deleting_at": record.opened_at})
        return record

    h.store.get = get
    stream = await follow(h)

    frames = await read(stream.frames())

    assert frames[-1].data == {"reason": "deleted"}


@pytest.mark.asyncio
async def test_a_disconnect_during_the_listener_close_still_leaves_the_room(caplog):
    h = await opened()
    await run(h, STARTED)
    stream = await follow(h)
    frames = stream.frames()
    await read(frames, events=1)
    [subscription] = h.wakeups.listening
    gate = asyncio.Event()
    real_close = subscription.close

    async def slow_close() -> None:
        await gate.wait()
        await real_close()

    subscription.close = slow_close
    stream.end("replaced")

    async def consume() -> None:
        async for _frame in frames:
            pass

    with caplog.at_level(logging.INFO):
        task = asyncio.create_task(consume())
        for _ in range(5):
            await asyncio.sleep(0)
        # The client goes away while the close waits for the transport.
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        gate.set()
        for _ in range(5):
            await asyncio.sleep(0)

    assert h.wakeups.listening == []
    ended = [
        r for r in caplog.records if r.getMessage() == "session_events_stream_ended"
    ]
    assert len(ended) == 1


# -- Review of PR 299 -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_close_waits_for_the_canceled_runs_settlement_to_reach_the_log():
    h = await opened()
    await run(h, STARTED)
    stream = await follow(h)
    frames = stream.frames()
    assert _states(await read(frames, events=1)) == [("cr-1", "working")]
    # The close canceled the Run: it is terminal, its run_settled not written.
    h.engine.settling = True

    async def close_then_project() -> None:
        if h.store.records["sess-1"].status != "closed":
            await h.facade.close("sess-1", owner=OWNER, client=CLIENT)
        elif h.engine.settling and h.clock.now >= 2:
            await run(h, settled("canceled", cancellation_code="room_closed"))
            h.engine.settling = False
            h.wakeups.wake(CONV)

    h.clock.on_sleep.append(close_then_project)
    rest = await read(frames)
    await frames.aclose()

    assert [f.event for f in rest if f.event] == [
        "session_closed",
        "step_state",
        "stream_end",
    ]
    assert _states(rest) == [("cr-1", "closed")]
    assert rest[-1].data == {"reason": "closed"}


@pytest.mark.asyncio
async def test_a_failure_before_the_run_within_its_start_grace_ends_the_step():
    h = await opened()
    # No time has passed since the send: the Step is within its start grace.
    await status(h, "failed")
    stream = await follow(h)

    frames = await read(stream.frames(), events=1)

    [ended] = _events(frames)
    assert (ended.data["state"], ended.data["reason"]) == ("failed", "run_not_started")
    got = await h.facade.step_status("sess-1", "cr-1", owner=OWNER, client=CLIENT)
    assert (got.state, got.reason) == ("failed", "run_not_started")


@pytest.mark.asyncio
async def test_a_failure_before_the_run_skips_the_pending_orchestration_check():
    h = await opened()
    # Its orchestration task still runs, which alone would read working.
    h.engine.pending_messages.add("msg-1")
    await status(h, "failed")
    stream = await follow(h)

    frames = await read(stream.frames(), events=1)

    [ended] = _events(frames)
    assert (ended.data["state"], ended.data["reason"]) == ("failed", "run_not_started")
    got = await h.facade.step_status("sess-1", "cr-1", owner=OWNER, client=CLIENT)
    assert (got.state, got.reason) == ("failed", "run_not_started")


@pytest.mark.asyncio
async def test_a_run_that_starts_after_an_early_terminal_status_is_followed():
    h = await opened()
    await status(h, "failed")
    await run(h, STARTED)
    await run(h, settled("completed"))
    stream = await follow(h)

    frames = await read(stream.frames(), events=3)

    assert _states(frames) == [
        ("cr-1", "failed"),
        ("cr-1", "working"),
        ("cr-1", "completed"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["replaced", "restart"])
async def test_an_ended_stream_stops_a_long_replay_at_once(stop):
    h = await opened()
    for _ in range(READ_PAGE + 10):
        await run(h, STARTED)
    stream = await follow(h)
    frames = stream.frames()
    await read(frames, events=1)

    if stop == "replaced":
        stream.end("replaced")
    else:
        h.wakeups.end_all()
    rest = await read(frames, limit=5)
    await frames.aclose()

    assert [f.event for f in rest] == ["stream_end"]
    assert rest[-1].data == {"reason": stop}


# -- Question events ----------------------------------------------------------


def _held_question():
    from common.dto.hitl import ClientQuestion, ClientQuestionItem, HITLAnswerKind

    return ClientQuestion(
        interaction_id="inter-1",
        interaction_revision=1,
        call_record_id="call-1",
        member_kinds=["questionnaire"],
        items=[
            ClientQuestionItem(
                item_id="q1",
                text="Which date?",
                answer_kind=HITLAnswerKind.TEXT,
            )
        ],
        run_id="run-cr-1",
        user_message_id="msg-1",
        client_request_id="cr-1",
        run_client_question_kinds=["questionnaire"],
        held=True,
    )


def _run_info() -> RunInfo:
    return RunInfo(
        run_id="run-cr-1",
        conversation_id=CONV,
        state=RunState.AWAITING_INPUT,
        trigger_message_id="msg-1",
    )


@pytest.mark.asyncio
async def test_a_held_question_sends_question_then_waiting_on_client():
    h = make_harness()
    await h.send(agent_questions="client")
    h.approvals.client_questions = [_held_question()]
    h.engine.runs = [_run_info()]
    await run(h, STARTED)
    await h.events.append(
        conversation_id=CONV,
        kind="client_question",
        payload_public={
            "client_request_id": "cr-1",
            "run_id": "run-cr-1",
            "interaction_id": "inter-1",
            "request_ids": ["q1"],
            "action": "held",
        },
    )
    seq = await h.events.latest_seq(CONV)

    frames = await read((await follow(h)).frames(), events=3)

    events = _events(frames)
    assert [frame.event for frame in events] == [
        "step_state",
        "question",
        "step_state",
    ]
    assert events[1].id is None
    assert events[1].data["question_id"] == "inter-1"
    assert events[1].data["status"] == "held"
    assert events[1].data["agent_id"] == "agent-travel"
    assert events[1].data["agent_name"] == "Travel Planner"
    assert events[2].id == seq
    assert events[2].data["state"] == "waiting_on_client"


@pytest.mark.asyncio
async def test_a_session_that_did_not_opt_in_gets_no_question_event():
    h = await opened()
    h.engine.runs = [_run_info()]
    await run(h, STARTED)
    await h.events.append(
        conversation_id=CONV,
        kind="client_question",
        payload_public={
            "client_request_id": "cr-1",
            "run_id": "run-cr-1",
            "interaction_id": "inter-1",
            "request_ids": ["q1"],
            "action": "held",
        },
    )

    frames = await read((await follow(h)).frames(), events=1)

    assert [frame.event for frame in _events(frames)] == ["step_state"]
    assert _events(frames)[0].data["state"] == "working"


@pytest.mark.asyncio
async def test_a_failed_question_read_sends_the_step_state_alone():
    h = make_harness()
    await h.send(agent_questions="client")
    h.approvals.client_questions_error = RuntimeError("down")
    h.engine.runs = [_run_info()]
    await run(h, STARTED)
    await h.events.append(
        conversation_id=CONV,
        kind="client_question",
        payload_public={
            "client_request_id": "cr-1",
            "run_id": "run-cr-1",
            "interaction_id": "inter-1",
            "request_ids": ["q1"],
            "action": "held",
        },
    )

    frames = await read((await follow(h)).frames(), events=2)

    events = _events(frames)
    assert [frame.event for frame in events] == ["step_state", "step_state"]
    assert events[1].data["state"] == "waiting_on_client"


@pytest.mark.asyncio
async def test_a_rule_ask_sends_question_before_run_waiting_input():
    from common.dto import HITLRequest

    h = make_harness(grants=_Granted())
    await h.send(agent_questions="client")
    h.approvals.pending = [
        HITLRequest(
            request_id="req-1",
            conversation_id=CONV,
            user_message_id="msg-1",
            source="system",
            prompt="Allow this call?",
            prompt_type="approval",
            interaction_id="inter-1",
            question_count=1,
            question_index=0,
        )
    ]
    h.engine.runs = [_run_info()]
    await run(h, STARTED)
    await h.events.append(
        conversation_id=CONV,
        kind="run_event",
        payload_public={
            "type": "run_waiting_input",
            "run_id": "run-cr-1",
            "correlation_id": "cr-1",
            "payload": {"interaction_id": "inter-1"},
        },
    )

    frames = await read((await follow(h)).frames(), events=3)

    events = _events(frames)
    assert [frame.event for frame in events] == [
        "step_state",
        "question",
        "step_state",
    ]
    assert events[1].data["status"] == "with_owner"
    assert events[1].data["agent_id"] == "agent-travel"
    assert events[1].data["agent_name"] == "Travel Planner"
    assert events[2].data["state"] == "waiting_on_owner"


class _Granted:
    async def may_answer_permission_questions(self, client) -> bool:
        return True


class _FailingGrant:
    def __init__(self) -> None:
        self.fail = False

    async def may_answer_permission_questions(self, client) -> bool:
        if self.fail:
            raise RuntimeError("clients down")
        return False


@pytest.mark.asyncio
async def test_a_resume_after_the_record_before_a_held_question_replays_it():
    h = make_harness()
    await h.send(agent_questions="client")
    h.approvals.client_questions = [_held_question()]
    h.engine.runs = [_run_info()]
    started = await run(h, STARTED)
    await h.events.append(
        conversation_id=CONV,
        kind="client_question",
        payload_public={
            "client_request_id": "cr-1",
            "run_id": "run-cr-1",
            "interaction_id": "inter-1",
            "request_ids": ["q1"],
            "action": "held",
        },
    )

    frames = await read((await follow(h, after=started)).frames(), events=2)

    assert [frame.event for frame in _events(frames)] == ["question", "step_state"]


@pytest.mark.asyncio
async def test_a_passed_on_question_sends_no_question_event():
    h = make_harness()
    await h.send(agent_questions="client")
    h.engine.runs = [_run_info()]
    await run(h, STARTED)
    await h.events.append(
        conversation_id=CONV,
        kind="client_question",
        payload_public={
            "client_request_id": "cr-1",
            "run_id": "run-cr-1",
            "interaction_id": "inter-1",
            "request_ids": ["q1"],
            "action": "passed_on",
        },
    )
    await h.events.append(
        conversation_id=CONV,
        kind="run_event",
        payload_public={
            "type": "run_waiting_input",
            "run_id": "run-cr-1",
            "correlation_id": "cr-1",
            "payload": {},
        },
    )

    frames = await read((await follow(h)).frames(), events=2)

    events = _events(frames)
    assert [frame.event for frame in events] == ["step_state", "step_state"]
    assert events[1].data["state"] == "waiting_on_owner"


@pytest.mark.asyncio
async def test_a_step_cancel_of_a_held_question_sends_no_question_event():
    h = make_harness()
    await h.send(agent_questions="client")
    h.approvals.client_questions = [_held_question()]
    h.engine.runs = [_run_info()]
    await run(h, STARTED)
    await h.events.append(
        conversation_id=CONV,
        kind="client_question",
        payload_public={
            "client_request_id": "cr-1",
            "run_id": "run-cr-1",
            "interaction_id": "inter-1",
            "request_ids": ["q1"],
            "action": "held",
        },
    )
    held_seq = await h.events.latest_seq(CONV)
    await h.events.append(
        conversation_id=CONV,
        kind="run_event",
        payload_public={
            "type": "run_settled",
            "run_id": "run-cr-1",
            "correlation_id": "cr-1",
            "payload": {"status": "canceled"},
        },
    )

    frames = await read((await follow(h, after=held_seq)).frames(), events=1)

    assert [frame.event for frame in _events(frames)] == ["step_state"]
    assert _events(frames)[0].data["state"] in {"failed", "rejected"}


@pytest.mark.asyncio
async def test_a_failed_grant_read_sends_no_with_owner_question():
    from common.dto import HITLRequest

    grants = _FailingGrant()
    h = make_harness(grants=grants)
    await h.send(agent_questions="client")
    grants.fail = True
    h.approvals.pending = [
        HITLRequest(
            request_id="req-1",
            conversation_id=CONV,
            user_message_id="msg-1",
            source="system",
            prompt="Allow this call?",
            prompt_type="approval",
            interaction_id="inter-1",
            question_count=1,
            question_index=0,
        )
    ]
    h.engine.runs = [_run_info()]
    await run(h, STARTED)
    await h.events.append(
        conversation_id=CONV,
        kind="run_event",
        payload_public={
            "type": "run_waiting_input",
            "run_id": "run-cr-1",
            "correlation_id": "cr-1",
            "payload": {},
        },
    )

    frames = await read((await follow(h)).frames(), events=2)

    events = _events(frames)
    assert [frame.event for frame in events] == ["step_state", "step_state"]


@pytest.mark.asyncio
async def test_a_question_already_passed_on_sends_no_question_frame():
    h = make_harness()
    await h.send(agent_questions="client")
    h.approvals.client_questions = [
        _held_question().model_copy(update={"held": False, "published": True})
    ]
    h.engine.runs = [_run_info()]
    started = await run(h, STARTED)
    await h.events.append(
        conversation_id=CONV,
        kind="client_question",
        payload_public={
            "client_request_id": "cr-1",
            "run_id": "run-cr-1",
            "interaction_id": "inter-1",
            "request_ids": ["q1"],
            "action": "held",
        },
    )
    await h.events.append(
        conversation_id=CONV,
        kind="client_question",
        payload_public={
            "client_request_id": "cr-1",
            "run_id": "run-cr-1",
            "interaction_id": "inter-1",
            "request_ids": ["q1"],
            "action": "passed_on",
        },
    )
    await h.events.append(
        conversation_id=CONV,
        kind="run_event",
        payload_public={
            "type": "run_waiting_input",
            "run_id": "run-cr-1",
            "correlation_id": "cr-1",
            "payload": {},
        },
    )

    frames = await read((await follow(h, after=started)).frames(), events=1)

    assert "question" not in [frame.event for frame in _events(frames)]


@pytest.mark.asyncio
async def test_a_held_record_before_the_hold_checkpoint_sends_the_question():
    h = make_harness()
    await h.send(agent_questions="client")
    h.approvals.client_questions = [
        _held_question().model_copy(update={"held": False, "published": False})
    ]
    h.engine.runs = [_run_info()]
    started = await run(h, STARTED)
    await h.events.append(
        conversation_id=CONV,
        kind="client_question",
        payload_public={
            "client_request_id": "cr-1",
            "run_id": "run-cr-1",
            "interaction_id": "inter-1",
            "request_ids": ["q1"],
            "action": "held",
        },
    )

    frames = await read((await follow(h, after=started)).frames(), events=2)

    assert [frame.event for frame in _events(frames)] == ["question", "step_state"]


@pytest.mark.asyncio
async def test_a_replay_sends_only_the_waitings_question():
    from common.dto import HITLRequest

    h = make_harness(grants=_Granted())
    await h.send(agent_questions="client")
    h.approvals.pending = [
        HITLRequest(
            request_id="req-1",
            conversation_id=CONV,
            user_message_id="msg-1",
            source="system",
            prompt="Allow this call?",
            prompt_type="approval",
            interaction_id="inter-1",
            question_count=1,
            question_index=0,
        ),
        HITLRequest(
            request_id="req-2",
            conversation_id=CONV,
            user_message_id="msg-1",
            source="system",
            prompt="Allow that call?",
            prompt_type="approval",
            interaction_id="inter-2",
            question_count=1,
            question_index=0,
        ),
    ]
    h.engine.runs = [_run_info()]
    started = await run(h, STARTED)
    for interaction_id in ("inter-1", "inter-2"):
        await h.events.append(
            conversation_id=CONV,
            kind="run_event",
            payload_public={
                "type": "run_waiting_input",
                "run_id": "run-cr-1",
                "correlation_id": "cr-1",
                "payload": {"interaction_id": interaction_id},
            },
        )

    frames = await read((await follow(h, after=started)).frames(), events=4)

    questions = [
        frame.data["question_id"]
        for frame in _events(frames)
        if frame.event == "question"
    ]
    assert questions == ["inter-1", "inter-2"]


@pytest.mark.asyncio
async def test_a_message_failure_keeps_the_question_on_the_stream(monkeypatch, caplog):
    h = make_harness()
    await h.send(agent_questions="client")
    h.approvals.client_questions = [_held_question()]
    h.engine.runs = [_run_info()]
    await run(h, STARTED)
    await h.events.append(
        conversation_id=CONV,
        kind="client_question",
        payload_public={
            "client_request_id": "cr-1",
            "run_id": "run-cr-1",
            "interaction_id": "inter-1",
            "request_ids": ["q1"],
            "action": "held",
        },
    )

    async def fail(_message_id):
        raise RuntimeError("message down")

    monkeypatch.setattr(h.messages, "get_message", fail)

    with caplog.at_level("WARNING"):
        frames = await read((await follow(h)).frames(), events=3)

    questions = [frame.data for frame in _events(frames) if frame.event == "question"]
    assert questions[0]["agent_id"] == "agent-travel"
    assert questions[0]["agent_name"] is None
    assert "session_questions_read_failed" in caplog.text


# -- A step's result on the ended event ------------------------------------------


@pytest.mark.asyncio
async def test_the_ended_event_carries_reply_files_and_error():
    from common.dto import StepResult, StepResultError
    from tests.test_session_files import FakeFiles

    files = FakeFiles()
    files.add(CONV, "1" * 32, 7)
    h = make_harness(files=files)
    await h.send()
    h.engine.step_result_map["run-cr-1"] = StepResult(
        run_id="run-cr-1",
        file_ids=["1" * 32],
        error=StepResultError(code="agent_failed", agent_code="quota"),
    )
    await run(h, STARTED)
    await run(h, settled("failed", failure_code="internal_error"))

    frames = await read((await follow(h)).frames(), events=2)

    ended = frames[-1].data
    assert ended["state"] == "failed"
    assert ended["reply_files"] == [
        {
            "file_id": "1" * 32,
            "name": "report.pdf",
            "mime_type": "application/pdf",
            "size_bytes": 7,
        }
    ]
    assert ended["error"] == {
        "code": "agent_failed",
        "message": None,
        "agent_code": "quota",
        "agent_message": None,
    }
    working = frames[0].data
    assert "reply_files" not in working


@pytest.mark.asyncio
async def test_a_failed_results_read_ends_the_stream_and_a_resume_delivers_it(
    caplog,
):
    from common.dto import StepResult

    h = await opened()
    h.engine.step_result_map["run-cr-1"] = StepResult(run_id="run-cr-1")
    started_seq = await run(h, STARTED)
    settled_seq = await run(h, settled("completed"))
    h.engine.step_results_error = RuntimeError("mongo down")

    with caplog.at_level(logging.INFO):
        frames = await read((await follow(h)).frames())

    assert _states(frames) == [("cr-1", "working")]
    assert frames[-1].event != "stream_end"
    ended = next(
        r for r in caplog.records if r.getMessage() == "session_events_stream_ended"
    )
    assert ended.reason == "failed"

    h.engine.step_results_error = None
    resumed = await read((await follow(h, after=started_seq)).frames(), events=1)

    [event] = _events(resumed)
    assert event.id == settled_seq
    assert event.data["state"] == "completed"
    assert (event.data["reply_files"], event.data["error"]) == ([], None)
