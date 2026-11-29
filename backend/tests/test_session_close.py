"""Close stops every step of a Session.

Close marks the session closed with ``close_pending_at``, cancels each step
without a terminal outcome by its message with the cause ``room_closed``, and
clears ``close_pending_at`` once every cancel succeeded. A send that recorded
its step after the close read the steps cancels its own step. The sweep
finishes a close that a crash or a failed cancel left pending.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

import pytest

from common.dto import CancellationAck, ExecutionAck, RunInfo, RunState
from common.errors import AppError, NotFoundError
from session.facade import CLOSE_FINISH_AFTER_SECONDS
from tests.test_session_facade import (
    CI,
    NOW,
    OTHER_AGENT,
    OWNER,
    STARTED,
    WAITING,
    Harness,
    make_harness,
)


def _run(run_id: str, state: RunState, trigger: str) -> RunInfo:
    return RunInfo(
        run_id=run_id, conversation_id="conv-1", state=state, trigger_message_id=trigger
    )


async def _two_steps(h: Harness, *, waiting_first: bool = False) -> None:
    """Steps cr-1 and cr-2 of sess-1, each with an active Run."""
    h.engine.on_schedule = [STARTED, WAITING] if waiting_first else [STARTED]
    await h.send(client=CI, client_label=None)
    h.engine.run_id = "run-2"
    h.engine.on_schedule = [STARTED]
    await h.send(
        client=CI, session_id="sess-1", client_label=None, client_request_id="cr-2"
    )
    h.engine.runs = [
        _run(
            "run-1",
            RunState.AWAITING_INPUT if waiting_first else RunState.PROCESSING,
            "msg-1",
        ),
        _run("run-2", RunState.PROCESSING, "msg-2"),
    ]


async def _close(h: Harness):
    return await h.facade.close("sess-1", owner=OWNER, client=CI)


def _fail_for(h: Harness, message_ids: set[str], error: Exception) -> None:
    original = h.engine.cancel

    async def cancel(conversation_id, message_id, **kwargs: Any):
        result = await original(conversation_id, message_id, **kwargs)
        if message_id in message_ids:
            raise error
        return result

    h.engine.cancel = cancel  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_close_cancels_every_active_step_with_the_close_cause():
    h = make_harness()
    await _two_steps(h)

    closed = await _close(h)

    assert closed.status == "closed"
    assert h.engine.canceled == [
        ("conv-1", "msg-1", OWNER.user_id),
        ("conv-1", "msg-2", OWNER.user_id),
    ]
    assert h.engine.causes == ["room_closed", "room_closed"]
    # The cancel by message cancels the steps' questions too.
    assert h.approvals.canceled == []
    record = h.store.records["sess-1"]
    assert record.status == "closed"
    assert record.close_pending_at is None


@pytest.mark.asyncio
async def test_close_stops_a_working_step_beside_one_waiting_on_the_owner():
    h = make_harness()
    await _two_steps(h, waiting_first=True)

    await _close(h)

    assert [call[1] for call in h.engine.canceled] == ["msg-1", "msg-2"]
    status = await h.check(client=CI)
    assert status.state == "closed"
    assert [(e.step_id, e.state) for e in status.history] == [
        ("cr-1", "closed"),
        ("cr-2", "closed"),
    ]


@pytest.mark.asyncio
async def test_close_cancels_a_step_whose_run_is_not_created_yet():
    h = make_harness()
    # No Run and no events: the step is within its grace.
    await h.send(client=CI, client_label=None)

    await _close(h)

    assert h.engine.canceled == [("conv-1", "msg-1", OWNER.user_id)]
    assert (await h.check(client=CI)).history[0].state == "closed"


@pytest.mark.asyncio
async def test_close_cancels_a_step_whose_task_outlasts_its_grace():
    h = make_harness()
    await h.send(client=CI, client_label=None)
    h.engine.pending_messages.add("msg-1")
    h.clock.now = 3600

    await _close(h)

    assert [call[1] for call in h.engine.canceled] == ["msg-1"]


@pytest.mark.asyncio
async def test_close_skips_a_step_its_client_canceled_before_its_run():
    h = make_harness()
    await h.send(client=CI, client_label=None)
    await h.store.mark_step_canceled("sess-1", "cr-1", NOW)

    await _close(h)

    assert h.engine.canceled == []
    assert h.store.records["sess-1"].close_pending_at is None


@pytest.mark.asyncio
async def test_close_skips_an_ended_step_past_its_grace():
    h = make_harness()
    await h.send(client=CI, client_label=None)
    h.clock.now = 3600

    await _close(h)

    assert h.engine.canceled == []


@pytest.mark.asyncio
async def test_a_run_that_is_gone_is_skipped_and_the_close_finishes():
    h = make_harness()
    await _two_steps(h)
    _fail_for(h, {"msg-1"}, NotFoundError("Message processing", "msg-1"))

    await _close(h)

    assert [call[1] for call in h.engine.canceled] == ["msg-1", "msg-2"]
    assert h.store.records["sess-1"].close_pending_at is None


@pytest.mark.asyncio
async def test_a_failed_cancel_keeps_the_close_pending_and_cancels_the_rest(caplog):
    h = make_harness()
    await _two_steps(h)
    _fail_for(h, {"msg-1"}, RuntimeError("database down with secret detail"))

    with caplog.at_level(logging.WARNING):
        closed = await _close(h)

    assert closed.status == "closed"
    assert [call[1] for call in h.engine.canceled] == ["msg-1", "msg-2"]
    assert h.store.records["sess-1"].close_pending_at is not None
    assert "session_close_step_cancel_failed" in caplog.text
    assert "secret" not in caplog.text


@pytest.mark.asyncio
async def test_closing_a_closed_session_finishes_a_pending_close():
    h = make_harness()
    await _two_steps(h)
    _fail_for(h, {"msg-1"}, RuntimeError("down"))
    await _close(h)
    h.engine.cancel = type(h.engine).cancel.__get__(h.engine)  # type: ignore[method-assign]
    h.engine.canceled.clear()

    again = await _close(h)

    assert again.status == "closed"
    assert [call[1] for call in h.engine.canceled] == ["msg-1", "msg-2"]
    assert h.store.records["sess-1"].close_pending_at is None


@pytest.mark.asyncio
async def test_closing_a_closed_session_without_a_pending_close_cancels_nothing():
    h = make_harness()
    await _two_steps(h)
    await _close(h)
    h.engine.canceled.clear()

    again = await _close(h)

    assert again.status == "closed"
    assert h.engine.canceled == []


@pytest.mark.asyncio
async def test_the_owners_close_stops_every_step():
    h = make_harness()
    await _two_steps(h)

    await h.facade.close_for_owner("sess-1", owner=OWNER)

    assert [call[1] for call in h.engine.canceled] == ["msg-1", "msg-2"]


@pytest.mark.asyncio
async def test_a_session_closed_without_a_container_finishes_its_close():
    h = make_harness()
    record = await h.store.reserve(_bare_record("sess-9"))
    assert record.conversation_id is None

    closed = await h.facade.close("sess-9", owner=OWNER, client=CI)

    assert closed.status == "closed"
    assert h.store.records["sess-9"].close_pending_at is None


def _bare_record(session_id: str):
    from session.models import SessionRecord

    return SessionRecord(
        session_id=session_id,
        owner_user_id=OWNER.user_id,
        client_id=CI.client_id,
        creation_request_id=f"{session_id}-cr",
        opened_at=NOW,
        last_activity_at=NOW,
    )


# -- A send that races the close ------------------------------------------------


@pytest.mark.asyncio
async def test_a_send_that_records_its_step_after_the_close_cancels_it():
    h = make_harness(on_schedule=[STARTED])
    await h.send(client=CI, client_label=None)
    original = h.store.record_step

    async def close_then_record(step):
        # The close marks the session and reads the steps before this write.
        await h.facade.close("sess-1", owner=OWNER, client=CI)
        h.engine.canceled.clear()
        h.engine.causes.clear()
        return await original(step)

    h.store.record_step = close_then_record  # type: ignore[method-assign]

    with pytest.raises(AppError) as exc_info:
        await h.send(
            client=CI, session_id="sess-1", client_label=None, client_request_id="cr-2"
        )

    assert exc_info.value.code == "session_closed"
    assert h.engine.canceled == [("conv-1", "msg-2", OWNER.user_id)]
    assert h.engine.causes == ["room_closed"]
    # The step is recorded, scheduled, and reads closed.
    assert [request.client_request_id for request, _ack in h.engine.scheduled][
        -1
    ] == "cr-2"
    history = (await h.check(client=CI)).history
    assert [(e.step_id, e.state) for e in history][-1] == ("cr-2", "closed")


# -- The sweep --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_sweep_finishes_a_close_pending_past_its_wait():
    h = make_harness()
    await _two_steps(h)
    _fail_for(h, {"msg-1"}, RuntimeError("down"))
    await _close(h)
    h.engine.cancel = type(h.engine).cancel.__get__(h.engine)  # type: ignore[method-assign]
    h.engine.canceled.clear()
    h.clock.now += CLOSE_FINISH_AFTER_SECONDS + 1

    finished = await h.facade.finish_closes()

    assert finished == 1
    assert [call[1] for call in h.engine.canceled] == ["msg-1", "msg-2"]
    assert h.store.records["sess-1"].close_pending_at is None


@pytest.mark.asyncio
async def test_the_sweep_leaves_a_close_still_within_its_wait():
    h = make_harness()
    await _two_steps(h)
    _fail_for(h, {"msg-1"}, RuntimeError("down"))
    await _close(h)
    h.engine.canceled.clear()

    assert await h.facade.finish_closes() == 0
    assert h.engine.canceled == []


@pytest.mark.asyncio
async def test_the_sweep_keeps_a_close_whose_cancel_still_fails():
    h = make_harness()
    await _two_steps(h)
    _fail_for(h, {"msg-1"}, RuntimeError("down"))
    await _close(h)
    h.clock.now += CLOSE_FINISH_AFTER_SECONDS + 1

    await h.facade.finish_closes()

    assert h.store.records["sess-1"].close_pending_at is not None


@pytest.mark.asyncio
async def test_the_sweep_reads_a_bounded_page():
    h = make_harness()
    later = NOW + timedelta(seconds=CLOSE_FINISH_AFTER_SECONDS + 1)
    for index in range(3):
        record = await h.store.reserve(_bare_record(f"sess-p{index}"))
        h.store.records[record.session_id] = record.model_copy(
            update={"status": "closed", "closed_at": NOW, "close_pending_at": NOW}
        )
    h.clock.now = (later - NOW).total_seconds()

    assert await h.facade.finish_closes(limit=2) == 2
    pending = [r for r in h.store.records.values() if r.close_pending_at is not None]
    assert len(pending) == 1


@pytest.mark.asyncio
async def test_the_sweep_goes_on_after_one_session_fails(caplog):
    h = make_harness()
    for index in range(2):
        record = await h.store.reserve(_bare_record(f"sess-f{index}"))
        h.store.records[record.session_id] = record.model_copy(
            update={"status": "closed", "closed_at": NOW, "close_pending_at": NOW}
        )
    original = h.store.clear_close_pending
    calls: list[str] = []

    async def flaky(session_id: str, **kwargs: Any):
        calls.append(session_id)
        if session_id == "sess-f0":
            raise RuntimeError("down")
        return await original(session_id, **kwargs)

    h.store.clear_close_pending = flaky  # type: ignore[method-assign]
    h.clock.now = CLOSE_FINISH_AFTER_SECONDS + 1

    with caplog.at_level(logging.WARNING):
        finished = await h.facade.finish_closes()

    assert sorted(calls) == ["sess-f0", "sess-f1"]
    assert finished == 1
    assert "session_close_finish_failed" in caplog.text


@pytest.mark.asyncio
async def test_a_close_after_the_step_write_read_back_is_seen_by_the_send():
    h = make_harness(on_schedule=[STARTED])
    await h.send(client=CI, client_label=None)
    original = h.store.record_step

    async def record_then_close(step):
        # The send reads the session back open; the close marks it before the
        # send schedules the step, so the close finds nothing to cancel yet.
        written = await original(step)
        await h.facade.close("sess-1", owner=OWNER, client=CI)
        h.engine.canceled.clear()
        h.engine.causes.clear()
        return written

    h.store.record_step = record_then_close  # type: ignore[method-assign]

    with pytest.raises(AppError) as exc_info:
        await h.send(
            client=CI, session_id="sess-1", client_label=None, client_request_id="cr-2"
        )

    assert exc_info.value.code == "session_closed"
    assert h.engine.canceled == [("conv-1", "msg-2", OWNER.user_id)]


@pytest.mark.asyncio
async def test_a_close_during_a_replayed_steps_engine_call_is_seen_by_the_send():
    h = make_harness(on_schedule=[STARTED])
    await h.send(client=CI, client_label=None)
    # The engine stores the recorded step's message only now and starts it.
    h.engine.acks = [
        ExecutionAck(
            conversation_id="conv-1",
            message_id="msg-1",
            success=True,
            should_start_orchestration=True,
            preflight_outcome="ready",
        )
    ]
    original = h.engine.execute

    async def close_then_execute(request):
        await h.facade.close("sess-1", owner=OWNER, client=CI)
        h.engine.canceled.clear()
        h.engine.causes.clear()
        return await original(request)

    h.engine.execute = close_then_execute  # type: ignore[method-assign]

    with pytest.raises(AppError) as exc_info:
        await h.send(client=CI, session_id="sess-1", client_label=None)

    assert exc_info.value.code == "session_closed"
    assert h.engine.canceled == [("conv-1", "msg-1", OWNER.user_id)]
    assert h.engine.causes == ["room_closed"]


@pytest.mark.asyncio
async def test_a_failed_cancel_by_a_send_after_the_close_marks_the_close_pending():
    h = make_harness(on_schedule=[STARTED])
    await h.send(client=CI, client_label=None)
    original = h.store.record_step

    async def close_then_record(step):
        await h.facade.close("sess-1", owner=OWNER, client=CI)
        assert h.store.records["sess-1"].close_pending_at is None
        h.engine.cancel_error = RuntimeError("down")
        return await original(step)

    h.store.record_step = close_then_record  # type: ignore[method-assign]

    with pytest.raises(AppError):
        await h.send(
            client=CI, session_id="sess-1", client_label=None, client_request_id="cr-2"
        )

    # The sweep finishes the cancel the send could not make.
    assert h.store.records["sess-1"].close_pending_at is not None


@pytest.mark.asyncio
async def test_a_step_without_a_run_that_is_not_found_keeps_the_close_pending():
    h = make_harness()
    await h.send(client=CI, client_label=None)
    # Another process may still be starting it: the sweep looks again after
    # the grace, when its Run exists or it has ended.
    h.engine.cancel_error = NotFoundError("Message processing", "msg-1")

    await _close(h)

    assert h.store.records["sess-1"].close_pending_at is not None
    h.clock.now += CLOSE_FINISH_AFTER_SECONDS + 1
    assert await h.facade.finish_closes() == 1
    assert h.store.records["sess-1"].close_pending_at is None


@pytest.mark.asyncio
async def test_the_sweep_moves_a_failing_close_behind_the_others():
    h = make_harness()
    await _two_steps(h)
    _fail_for(h, {"msg-1"}, RuntimeError("down"))
    await _close(h)
    first = h.store.records["sess-1"].close_pending_at
    h.clock.now += CLOSE_FINISH_AFTER_SECONDS + 1

    assert await h.facade.finish_closes() == 0

    later = h.store.records["sess-1"].close_pending_at
    assert first is not None and later is not None and later > first


@pytest.mark.asyncio
async def test_a_marker_set_during_the_close_survives_its_clear():
    h = make_harness()
    await _two_steps(h)
    original = h.engine.cancel

    async def cancel(conversation_id, message_id, **kwargs: Any):
        if message_id == "msg-1":
            # A send whose own cancel failed marks the close pending again,
            # at the same time as the close's own mark.
            await h.store.mark_close_pending("sess-1", NOW)
        return await original(conversation_id, message_id, **kwargs)

    h.engine.cancel = cancel  # type: ignore[method-assign]

    await _close(h)

    assert h.store.records["sess-1"].close_pending_at == NOW


@pytest.mark.asyncio
async def test_a_cancel_still_pending_in_execution_keeps_the_close_pending():
    h = make_harness()
    await _two_steps(h)
    original = h.engine.cancel

    async def cancel(conversation_id, message_id, **kwargs: Any):
        await original(conversation_id, message_id, **kwargs)
        return CancellationAck(
            status="cancellation_pending", cancellation_applied=True, reconciled=False
        )

    h.engine.cancel = cancel  # type: ignore[method-assign]

    await _close(h)

    assert h.store.records["sess-1"].close_pending_at is not None


@pytest.mark.asyncio
async def test_a_send_cancel_still_pending_after_the_close_marks_the_close_pending():
    h = make_harness(on_schedule=[STARTED])
    await h.send(client=CI, client_label=None)
    original = h.store.record_step
    pending = CancellationAck(
        status="cancellation_pending", cancellation_applied=True, reconciled=False
    )

    async def close_then_record(step):
        await h.facade.close("sess-1", owner=OWNER, client=CI)

        async def cancel(*_args: Any, **_kwargs: Any):
            return pending

        h.engine.cancel = cancel  # type: ignore[method-assign]
        return await original(step)

    h.store.record_step = close_then_record  # type: ignore[method-assign]

    with pytest.raises(AppError):
        await h.send(
            client=CI, session_id="sess-1", client_label=None, client_request_id="cr-2"
        )

    assert h.store.records["sess-1"].close_pending_at is not None


@pytest.mark.asyncio
async def test_a_failed_step_write_and_cancel_after_the_close_marks_it_pending():
    h = make_harness(on_schedule=[STARTED])
    await h.send(client=CI, client_label=None)

    async def close_then_fail(step):
        await h.facade.close("sess-1", owner=OWNER, client=CI)
        h.engine.cancel_error = RuntimeError("down")
        raise RuntimeError("write failed")

    h.store.record_step = close_then_fail  # type: ignore[method-assign]

    with pytest.raises(RuntimeError):
        await h.send(
            client=CI, session_id="sess-1", client_label=None, client_request_id="cr-2"
        )

    # The send's own cancel failed: the sweep finds the step's Run later.
    assert h.store.records["sess-1"].close_pending_at is not None


@pytest.mark.asyncio
async def test_the_sweep_moves_a_close_that_raises_behind_the_others():
    h = make_harness()
    record = await h.store.reserve(_bare_record("sess-r"))
    h.store.records["sess-r"] = record.model_copy(
        update={"status": "closed", "closed_at": NOW, "close_pending_at": NOW}
    )

    async def broken(session_id: str, **kwargs: Any):
        raise RuntimeError("down")

    h.store.clear_close_pending = broken  # type: ignore[method-assign]
    h.clock.now = CLOSE_FINISH_AFTER_SECONDS + 1

    assert await h.facade.finish_closes() == 0

    later = h.store.records["sess-r"].close_pending_at
    assert later is not None and later > NOW


@pytest.mark.asyncio
async def test_a_close_cancels_a_pending_start_whose_step_write_failed():
    h = make_harness(on_schedule=[STARTED])
    await h.send(client=CI, client_label=None)
    original = h.store.record_step

    async def fail(step):
        raise RuntimeError("write failed")

    h.store.record_step = fail  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        await h.send(
            client=CI, session_id="sess-1", client_label=None, client_request_id="cr-2"
        )
    h.store.record_step = original  # type: ignore[method-assign]
    # The send started msg-2; it has no step record and no Run yet.
    h.engine.pending_messages.add("msg-2")
    h.clock.now = 3600

    await _close(h)

    assert [call[1] for call in h.engine.canceled] == ["msg-2"]
    assert h.engine.causes == ["room_closed"]


@pytest.mark.asyncio
async def test_a_close_cancels_a_pending_start_of_a_step_its_client_marked():
    h = make_harness()
    await h.send(client=CI, client_label=None)
    await h.store.mark_step_canceled("sess-1", "cr-1", NOW)
    # The client's cancel marked it, but its start is still pending.
    h.engine.pending_messages.add("msg-1")

    await _close(h)

    assert [call[1] for call in h.engine.canceled] == ["msg-1"]


@pytest.mark.asyncio
async def test_a_failed_session_read_after_scheduling_marks_the_close_pending():
    h = make_harness(on_schedule=[STARTED])
    await h.send(client=CI, client_label=None)
    original_record = h.store.record_step
    original_get = h.store.get
    closed = False

    async def record_then_close(step):
        nonlocal closed
        written = await original_record(step)
        await h.facade.close("sess-1", owner=OWNER, client=CI)
        closed = True
        return written

    async def get(session_id):
        if closed:
            raise RuntimeError("down")
        return await original_get(session_id)

    h.store.record_step = record_then_close  # type: ignore[method-assign]
    h.store.get = get  # type: ignore[method-assign]

    with pytest.raises(RuntimeError):
        await h.send(
            client=CI, session_id="sess-1", client_label=None, client_request_id="cr-2"
        )

    assert h.store.records["sess-1"].close_pending_at is not None


@pytest.mark.asyncio
async def test_a_failed_step_write_during_a_close_cancels_the_started_step_at_once():
    h = make_harness(on_schedule=[STARTED])
    await h.send(client=CI, client_label=None)

    async def close_then_fail(step):
        await h.facade.close("sess-1", owner=OWNER, client=CI)
        h.engine.canceled.clear()
        h.engine.causes.clear()
        raise RuntimeError("write failed")

    h.store.record_step = close_then_fail  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="write failed"):
        await h.send(
            client=CI, session_id="sess-1", client_label=None, client_request_id="cr-2"
        )

    # The send reads the session after scheduling, as on the normal path, and
    # cancels the step it started instead of leaving it to the sweep.
    assert h.engine.canceled == [("conv-1", "msg-2", OWNER.user_id)]
    assert h.engine.causes == ["room_closed"]


@pytest.mark.asyncio
async def test_a_failed_step_write_keeps_its_error_when_the_recheck_fails(caplog):
    h = make_harness(on_schedule=[STARTED])
    await h.send(client=CI, client_label=None)

    original_get = h.store.get
    written = False

    async def fail(step):
        nonlocal written
        written = True
        raise RuntimeError("write failed")

    async def get(session_id):
        if written:
            raise RuntimeError("read failed")
        return await original_get(session_id)

    h.store.record_step = fail  # type: ignore[method-assign]
    h.store.get = get  # type: ignore[method-assign]

    with (
        caplog.at_level(logging.WARNING),
        pytest.raises(RuntimeError, match="write failed"),
    ):
        await h.send(
            client=CI, session_id="sess-1", client_label=None, client_request_id="cr-2"
        )

    # The swallowed read failure is logged, without its message.
    assert "session_close_step_cancel_failed" in caplog.text
    assert "read failed" not in caplog.text


@pytest.mark.asyncio
async def test_a_send_refused_for_a_close_adds_no_agent_to_the_room():
    h = make_harness(on_schedule=[STARTED])
    await h.send(client=CI, client_label=None)
    original = h.store.record_step

    async def close_then_record(step):
        await h.facade.close("sess-1", owner=OWNER, client=CI)
        return await original(step)

    h.store.record_step = close_then_record  # type: ignore[method-assign]
    adds_before = list(h.rooms.agent_adds)

    with pytest.raises(AppError) as exc_info:
        await h.send(
            client=CI,
            session_id="sess-1",
            client_label=None,
            client_request_id="cr-2",
            agent_id=OTHER_AGENT,
        )

    assert exc_info.value.code == "session_closed"
    assert h.rooms.agent_adds == adds_before


@pytest.mark.asyncio
async def test_a_send_that_fails_after_scheduling_in_an_open_session_adds_its_agent():
    # The read after scheduling fails while the session is open: the send
    # fails, but its Run goes on, so its agent is still a member.
    h = make_harness(on_schedule=[STARTED])
    await h.send(client=CI, client_label=None)
    original_schedule = h.engine.schedule_orchestration
    original_get = h.store.get
    scheduled = False

    def schedule(request, ack):
        nonlocal scheduled
        scheduled = True
        original_schedule(request, ack)

    async def get(session_id):
        if scheduled:
            raise RuntimeError("down")
        return await original_get(session_id)

    h.engine.schedule_orchestration = schedule  # type: ignore[method-assign]
    h.store.get = get  # type: ignore[method-assign]

    with pytest.raises(RuntimeError):
        await h.send(
            client=CI,
            session_id="sess-1",
            client_label=None,
            client_request_id="cr-2",
            agent_id=OTHER_AGENT,
        )

    assert ("conv-1", OTHER_AGENT) in h.rooms.agent_adds


@pytest.mark.asyncio
async def test_a_send_whose_cancel_of_its_marked_step_fails_still_adds_its_agent():
    # The Run may go on after the failed cancel, so its agent is a member.
    h = make_harness(on_schedule=[STARTED])
    await h.send(client=CI, client_label=None)
    original = h.store.record_step

    async def record_then_mark(step):
        written = await original(step)
        await h.store.mark_step_canceled(step.session_id, step.step_id, NOW)
        return written

    async def broken(*args: Any, **kwargs: Any):
        raise RuntimeError("down")

    h.store.record_step = record_then_mark  # type: ignore[method-assign]
    h.engine.cancel = broken  # type: ignore[method-assign]

    with pytest.raises(AppError) as exc_info:
        await h.send(
            client=CI,
            session_id="sess-1",
            client_label=None,
            client_request_id="cr-2",
            agent_id=OTHER_AGENT,
        )

    assert exc_info.value.code == "execution_error"
    assert ("conv-1", OTHER_AGENT) in h.rooms.agent_adds
