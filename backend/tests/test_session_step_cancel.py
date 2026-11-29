"""Read and cancel one step of a Session.

The client reads one step by its id and cancels it. The cancel reaches the
engine only through the stored step's message, only while the step reads
working or waiting on the owner, and marks the step only when the engine
applied it; such a step reads ``failed``, ``canceled:client_canceled``.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from common.dto import CancellationAck, ExecutionAck
from common.errors import AppError, NotFoundError
from session.models import RecordedStep
from session.projection import CLIENT_CANCELED
from tests.test_session_facade import (
    AGENT,
    CI,
    NOW,
    OTHER,
    OWNER,
    REJECTED_FRAME,
    STARTED,
    WAITING,
    Harness,
    final_message,
    make_harness,
    settled,
    user_message,
)
from tests.test_session_questions import Setup, rule_ask

APPLIED = CancellationAck(status="canceled", cancellation_applied=True, reconciled=True)
NOT_APPLIED = CancellationAck(
    status="canceled", cancellation_applied=False, reconciled=False
)


def _ack(h: Harness, ack: Any) -> None:
    """Make the engine's cancel answer ``ack`` (or raise it)."""
    original = h.engine.cancel

    async def cancel(*args: Any, **kwargs: Any):
        await original(*args, **kwargs)
        if isinstance(ack, Exception):
            raise ack
        return ack

    h.engine.cancel = cancel  # type: ignore[method-assign]


async def _working(h: Harness, client=CI) -> str:
    h.engine.on_schedule = [STARTED]
    h.messages.add(user_message("msg-1", "Plan a weekend in Lyon"))
    receipt = await h.send(client=client, client_label=None)
    return receipt.session_id


async def _step(h: Harness, step_id: str = "cr-1", client=CI):
    return await h.facade.step_status("sess-1", step_id, owner=OWNER, client=client)


async def _cancel(h: Harness, step_id: str = "cr-1", client=CI):
    return await h.facade.cancel_step("sess-1", step_id, owner=OWNER, client=client)


async def _stored(h: Harness, step_id: str = "cr-1"):
    return await h.store.step("sess-1", step_id)


# -- Read one step ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_working_step_reads_working():
    h = make_harness()
    await _working(h)

    step = await _step(h)

    assert step.step_id == "cr-1"
    assert step.text == "Plan a weekend in Lyon"
    assert step.agent_id == AGENT
    assert step.agent_name == "Travel Planner"
    assert step.state == "working"
    assert step.reply is None
    assert step.question is None


@pytest.mark.asyncio
async def test_a_completed_step_reads_its_reply():
    h = make_harness()
    h.engine.on_schedule = [STARTED, settled("completed", final_message_id="f1")]
    h.messages.add(user_message("msg-1", "Plan a weekend in Lyon"))
    h.messages.add(final_message("f1", "conv-1", "Here is a plan"))
    await h.send(client=CI, client_label=None)

    step = await _step(h)

    assert step.state == "completed"
    assert step.reply == "Here is a plan"


@pytest.mark.asyncio
async def test_an_unknown_step_is_step_not_found():
    h = make_harness()
    await _working(h)

    for call in (_step, _cancel):
        with pytest.raises(AppError) as exc_info:
            await call(h, "cr-unknown")
        assert exc_info.value.code == "step_not_found"
    assert h.engine.canceled == []


@pytest.mark.asyncio
async def test_another_clients_session_is_session_not_found():
    h = make_harness()
    await _working(h)

    for call in (_step, _cancel):
        with pytest.raises(AppError) as exc_info:
            await call(h, client=OTHER)
        assert exc_info.value.code == "session_not_found"
    assert h.engine.canceled == []


@pytest.mark.asyncio
async def test_a_step_of_another_session_is_never_canceled():
    h = make_harness()
    await _working(h)
    # A second Session of the same client, whose step cr-2 is working.
    h.engine.on_schedule = [STARTED]
    await h.send(client=CI, client_label=None, client_request_id="cr-2")

    with pytest.raises(AppError) as exc_info:
        await _cancel(h, "cr-2")

    assert exc_info.value.code == "step_not_found"
    assert h.engine.canceled == []


@pytest.mark.asyncio
async def test_a_step_reads_the_question_of_its_own_with_the_grant():
    s = Setup()
    client = await s.granted_client()
    await s.open_session(client)
    s.pending(rule_ask())

    step = await s.h.facade.step_status("sess-1", "cr-1", owner=OWNER, client=client)

    assert step.state == "waiting_on_owner"
    assert step.question is not None
    assert step.question.question_id == "int-1"
    assert step.question.agent_id == AGENT


@pytest.mark.asyncio
async def test_a_step_shows_no_question_without_the_grant():
    h = make_harness(on_schedule=[STARTED, WAITING])
    await h.send(client=CI, client_label=None)
    h.approvals.pending = [rule_ask()]

    step = await _step(h)

    assert step.state == "waiting_on_owner"
    assert step.question is None


# -- Cancel one step --------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_cancels_the_stored_steps_message_as_the_client():
    h = make_harness()
    await _working(h)
    _ack(h, APPLIED)

    step = await _cancel(h)

    assert h.engine.canceled == [("conv-1", "msg-1", OWNER.user_id)]
    assert h.engine.causes == ["user_requested"]
    assert (await _stored(h)).client_canceled_at is not None
    assert (step.state, step.reason) == ("failed", CLIENT_CANCELED)


@pytest.mark.asyncio
async def test_a_canceled_step_keeps_the_clients_reason_after_its_run_settles():
    h = make_harness()
    await _working(h)
    _ack(h, APPLIED)
    await _cancel(h)
    h.engine.on_schedule = [
        settled("canceled", cancellation_code="user_requested"),
    ]
    h.engine.schedule_orchestration(h.engine.executed[0], None)
    await h.engine.flush()

    step = await _step(h)
    status = await h.check(client=CI)

    assert (step.state, step.reason) == ("failed", CLIENT_CANCELED)
    assert (status.state, status.reason) == ("failed", CLIENT_CANCELED)
    assert [(e.step_id, e.state, e.reason) for e in status.history] == [
        ("cr-1", "failed", CLIENT_CANCELED)
    ]
    [owner_step] = (await h.facade.steps_for_owner("sess-1", owner=OWNER)).steps
    assert (owner_step.state, owner_step.reason) == ("failed", CLIENT_CANCELED)


@pytest.mark.asyncio
async def test_a_cancel_before_the_run_reads_canceled_at_once_and_after_a_close():
    h = make_harness()
    # The run has not started: no events at all.
    await h.send(client=CI, client_label=None)
    h.engine.pending_messages.add("msg-1")
    _ack(h, APPLIED)

    step = await _cancel(h)

    assert (step.state, step.reason) == ("failed", CLIENT_CANCELED)
    assert (await h.check(client=CI)).state == "failed"
    await h.facade.close("sess-1", owner=OWNER, client=CI)
    status = await h.check(client=CI)
    assert status.state == "closed"
    assert [(e.state, e.reason) for e in status.history] == [
        ("failed", CLIENT_CANCELED)
    ]


@pytest.mark.asyncio
async def test_a_cancel_the_engine_did_not_apply_leaves_the_step_unmarked():
    h = make_harness()
    await _working(h)
    _ack(h, NOT_APPLIED)

    step = await _cancel(h)

    assert len(h.engine.canceled) == 1
    assert (await _stored(h)).client_canceled_at is None
    assert step.state == "working"


@pytest.mark.asyncio
async def test_an_ended_step_is_returned_unchanged():
    h = make_harness()
    h.engine.on_schedule = [STARTED, settled("completed", final_message_id="f1")]
    await h.send(client=CI, client_label=None)

    step = await _cancel(h)

    assert h.engine.canceled == []
    assert step.state == "completed"
    assert (await _stored(h)).client_canceled_at is None


@pytest.mark.asyncio
async def test_a_step_whose_question_the_owner_canceled_is_not_canceled_again():
    h = make_harness(on_schedule=[STARTED, WAITING, REJECTED_FRAME])
    await h.send(client=CI, client_label=None)

    await _cancel(h)

    assert h.engine.canceled == []
    assert (await _stored(h)).client_canceled_at is None


@pytest.mark.asyncio
async def test_a_step_the_owner_rejected_keeps_rejected():
    h = make_harness(
        on_schedule=[
            STARTED,
            WAITING,
            REJECTED_FRAME,
            settled("canceled", cancellation_code="user_requested"),
        ]
    )
    await h.send(client=CI, client_label=None)

    step = await _cancel(h)

    assert h.engine.canceled == []
    assert step.state == "rejected"


@pytest.mark.asyncio
async def test_a_cancel_on_a_closed_session_returns_the_step_as_it_reads():
    h = make_harness()
    await _working(h)
    await h.facade.close("sess-1", owner=OWNER, client=CI)
    h.engine.canceled.clear()

    step = await _cancel(h)

    assert h.engine.canceled == []
    assert step.state == "closed"


@pytest.mark.asyncio
async def test_a_second_cancel_before_the_run_settles_asks_again_and_keeps_the_mark():
    h = make_harness()
    await _working(h)
    _ack(h, APPLIED)
    await _cancel(h)
    first = (await _stored(h)).client_canceled_at

    step = await _cancel(h)

    # The engine's cancel is idempotent; asking again recovers a first cancel
    # that failed after the mark.
    assert len(h.engine.canceled) == 2
    assert (await _stored(h)).client_canceled_at == first
    assert step.reason == CLIENT_CANCELED


@pytest.mark.asyncio
async def test_a_second_cancel_after_the_run_settled_does_not_reach_the_engine():
    h = make_harness()
    await _working(h)
    _ack(h, APPLIED)
    await _cancel(h)
    h.engine.on_schedule = [
        settled("canceled", cancellation_code="user_requested"),
    ]
    h.engine.schedule_orchestration(h.engine.executed[0], None)
    await h.engine.flush()

    step = await _cancel(h)

    assert len(h.engine.canceled) == 1
    assert step.reason == CLIENT_CANCELED


@pytest.mark.asyncio
async def test_a_retry_after_a_failed_cancel_of_a_marked_step_reaches_the_engine():
    h = make_harness()
    await h.send(client=CI, client_label=None)
    calls = _not_found_until_scheduled(h)
    h.engine.scheduled.clear()
    original = h.engine.cancel
    attempts = 0

    async def flaky(conversation_id, message_id, **kwargs: Any):
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            # The send scheduled the step after the first cancel; the cancel
            # after the mark fails.
            raise RuntimeError("down")
        return await original(conversation_id, message_id, **kwargs)

    h.engine.cancel = flaky  # type: ignore[method-assign]
    with pytest.raises(AppError):
        await _cancel(h)
    assert (await _stored(h)).client_canceled_at is not None
    assert len(calls) == 1
    h.engine.scheduled.append(
        (
            None,
            ExecutionAck(conversation_id="conv-1", message_id="msg-1", success=True),
        )
    )

    step = await _cancel(h)

    # The retry reaches the engine, which finds the scheduled step now.
    assert calls[1:] == [("msg-1", "user_requested")]
    assert (step.state, step.reason) == ("failed", CLIENT_CANCELED)


@pytest.mark.asyncio
async def test_a_failed_mark_before_any_cancel_says_the_step_was_not_canceled():
    h = make_harness()
    await h.send(client=CI, client_label=None)
    _not_found_until_scheduled(h)
    h.engine.scheduled.clear()

    async def broken(*args: Any, **kwargs: Any):
        raise RuntimeError("down")

    h.store.mark_step_canceled = broken  # type: ignore[method-assign]

    with pytest.raises(AppError) as exc_info:
        await _cancel(h)

    assert exc_info.value.message == "The step could not be canceled"


@pytest.mark.asyncio
async def test_a_step_with_nothing_left_to_cancel_is_returned_as_it_reads():
    h = make_harness()
    await _working(h)
    _ack(h, NotFoundError("Message processing", "msg-1"))

    step = await _cancel(h)

    assert step.state == "working"
    assert (await _stored(h)).client_canceled_at is None


@pytest.mark.asyncio
async def test_a_failed_engine_cancel_is_an_execution_error(caplog):
    h = make_harness()
    await _working(h)
    _ack(h, RuntimeError("database down with secret detail"))

    with caplog.at_level(logging.WARNING), pytest.raises(AppError) as exc_info:
        await _cancel(h)

    assert exc_info.value.code == "execution_error"
    assert "secret" not in exc_info.value.message
    assert (await _stored(h)).client_canceled_at is None
    assert "session_step_cancel_failed" in caplog.text


@pytest.mark.asyncio
async def test_a_closed_session_whose_latest_step_its_client_canceled_reads_closed():
    h = make_harness()
    await _working(h)
    _ack(h, APPLIED)
    await _cancel(h)
    await h.facade.close("sess-1", owner=OWNER, client=CI)

    status = await h.check(client=CI)
    record = await h.facade.record_for_owner("sess-1", owner=OWNER)

    assert (status.state, status.reason) == ("closed", None)
    assert record.state == "closed"


@pytest.mark.asyncio
async def test_a_retry_of_a_canceled_step_reads_canceled():
    h = make_harness()
    await _working(h)
    _ack(h, APPLIED)
    await _cancel(h)
    # The engine replays the recorded request.
    h.engine.acks = [
        ExecutionAck(
            conversation_id="conv-1",
            message_id="msg-1",
            success=True,
            should_start_orchestration=False,
        )
    ]

    receipt = await h.send(
        client=CI, session_id="sess-1", client_label=None, client_request_id="cr-1"
    )

    assert receipt.step_id == "cr-1"
    assert receipt.state == "failed"


@pytest.mark.asyncio
async def test_a_canceled_step_that_waited_on_the_owner_reads_the_clients_cancel():
    h = make_harness(on_schedule=[STARTED, WAITING])
    await h.send(client=CI, client_label=None)
    _ack(h, APPLIED)

    await _cancel(h)
    # The engine canceled the step's question, then its Run settled.
    h.engine.on_schedule = [
        REJECTED_FRAME,
        settled("canceled", cancellation_code="user_requested"),
    ]
    h.engine.schedule_orchestration(h.engine.executed[0], None)
    await h.engine.flush()

    step = await _step(h)
    status = await h.check(client=CI)
    [owner_step] = (await h.facade.steps_for_owner("sess-1", owner=OWNER)).steps
    assert (step.state, step.reason) == ("failed", CLIENT_CANCELED)
    assert (status.state, status.reason) == ("failed", CLIENT_CANCELED)
    assert (owner_step.state, owner_step.reason) == ("failed", CLIENT_CANCELED)


@pytest.mark.asyncio
async def test_a_failed_mark_after_the_cancel_is_an_execution_error(caplog):
    h = make_harness()
    await _working(h)
    _ack(h, APPLIED)

    async def broken(*args: Any, **kwargs: Any):
        raise RuntimeError("database down with secret detail")

    h.store.mark_step_canceled = broken  # type: ignore[method-assign]

    with caplog.at_level(logging.WARNING), pytest.raises(AppError) as exc_info:
        await _cancel(h)

    assert exc_info.value.code == "execution_error"
    assert "secret" not in exc_info.value.message
    assert len(h.engine.canceled) == 1
    assert "session_step_cancel_failed" in caplog.text


@pytest.mark.asyncio
async def test_canceling_one_step_leaves_the_other_steps_running():
    h = make_harness()
    await _working(h)
    h.engine.run_id = "run-2"
    h.engine.on_schedule = [STARTED]
    await h.send(
        client=CI, session_id="sess-1", client_label=None, client_request_id="cr-2"
    )
    _ack(h, APPLIED)

    await _cancel(h, "cr-1")

    assert h.engine.canceled == [("conv-1", "msg-1", OWNER.user_id)]
    assert (await _stored(h, "cr-2")).client_canceled_at is None
    assert (await _step(h, "cr-2")).state == "working"
    status = await h.check(client=CI)
    assert status.state == "working"
    assert [(e.step_id, e.state) for e in status.history] == [
        ("cr-1", "failed"),
        ("cr-2", "working"),
    ]
    owner_steps = (await h.facade.steps_for_owner("sess-1", owner=OWNER)).steps
    assert [(s.step_id, s.state) for s in owner_steps] == [
        ("cr-1", "failed"),
        ("cr-2", "working"),
    ]


# -- A cancel that lands before the send schedules the step -----------------------


def _not_found_until_scheduled(h: Harness) -> list[tuple[str, str]]:
    """The engine finds a message only once its send scheduled it."""
    calls: list[tuple[str, str]] = []

    async def cancel(conversation_id, message_id, **kwargs: Any):
        calls.append((message_id, kwargs["cause"]))
        if message_id not in {ack.message_id for _req, ack in h.engine.scheduled}:
            raise NotFoundError("Message processing", message_id)
        return APPLIED

    h.engine.cancel = cancel  # type: ignore[method-assign]
    return calls


@pytest.mark.asyncio
async def test_a_cancel_of_a_step_with_no_run_yet_marks_it_and_cancels_again():
    h = make_harness()
    await h.send(client=CI, client_label=None)
    calls = _not_found_until_scheduled(h)
    h.engine.scheduled.clear()

    step = await _cancel(h)

    # Marked first, then the engine is asked again, so a send that schedules
    # in between is either found by the second cancel or sees the mark.
    assert (step.state, step.reason) == ("failed", CLIENT_CANCELED)
    assert (await _stored(h)).client_canceled_at is not None
    assert calls == [("msg-1", "user_requested"), ("msg-1", "user_requested")]


@pytest.mark.asyncio
async def test_a_cancel_between_the_step_write_and_its_scheduling_stops_the_step():
    h = make_harness(on_schedule=[STARTED])
    calls = _not_found_until_scheduled(h)
    original = h.store.record_step

    async def record_then_cancel(step):
        written = await original(step)
        # The client cancels the recorded step before the send schedules it.
        await _cancel(h)
        return written

    h.store.record_step = record_then_cancel  # type: ignore[method-assign]

    receipt = await h.send(client=CI, client_label=None)

    # The send sees the client's mark after scheduling and cancels its Run.
    assert calls[-1] == ("msg-1", "user_requested")
    assert [request.client_request_id for request, _ack in h.engine.scheduled] == [
        "cr-1"
    ]
    assert receipt.state == "failed"
    assert ((await _step(h)).state, (await _step(h)).reason) == (
        "failed",
        CLIENT_CANCELED,
    )


@pytest.mark.asyncio
async def test_a_failed_step_read_after_scheduling_cancels_the_send_and_fails_it():
    h = make_harness(on_schedule=[STARTED])
    original_step = h.store.step
    scheduled = False
    original_schedule = h.engine.schedule_orchestration

    def schedule(request, ack):
        nonlocal scheduled
        scheduled = True
        original_schedule(request, ack)

    async def step(session_id, step_id):
        if scheduled:
            raise RuntimeError("down")
        return await original_step(session_id, step_id)

    h.engine.schedule_orchestration = schedule  # type: ignore[method-assign]
    h.store.step = step  # type: ignore[method-assign]

    with pytest.raises(RuntimeError):
        await h.send(client=CI, client_label=None)

    # Unknown whether the client canceled it: the send fails, so its step
    # does not run on.
    assert h.engine.canceled == [("conv-1", "msg-1", OWNER.user_id)]
    assert h.engine.causes == ["user_requested"]


@pytest.mark.asyncio
async def test_a_send_whose_step_a_replay_recorded_reports_the_clients_cancel():
    h = make_harness()
    original = h.store.record_step

    async def replay_recorded_then_canceled(step):
        # A replay of the same request recorded the step first; the client
        # canceled it before this send's own step write.
        written = await original(step)
        await h.store.mark_step_canceled(step.session_id, step.step_id, NOW)
        return RecordedStep(session=written.session, step=written.step, created=False)

    h.store.record_step = replay_recorded_then_canceled  # type: ignore[method-assign]

    receipt = await h.send(client=CI, client_label=None)

    assert h.engine.causes == ["user_requested"]
    assert receipt.state == "failed"


# -- A Run that settled on its own after the client's mark ------------------------


async def _marked_then_settled(h: Harness, settlement: tuple[str, dict[str, Any]]):
    """Step cr-1 marked by its client, whose Run then settled as ``settlement``.

    The mark can land while the Run settles on its own: the cancel's mark comes
    before its second engine call, or before the send reads the step.
    """
    await _working(h)
    await h.store.mark_step_canceled("sess-1", "cr-1", NOW)
    h.engine.on_schedule = [settlement]
    h.engine.schedule_orchestration(h.engine.executed[0], None)
    await h.engine.flush()


@pytest.mark.asyncio
async def test_a_marked_step_whose_run_completed_reads_completed():
    h = make_harness()
    h.messages.add(final_message("f1", "conv-1", "Here is a plan"))
    await _marked_then_settled(h, settled("completed", final_message_id="f1"))

    step = await _step(h)
    status = await h.check(client=CI)

    assert (step.state, step.reason, step.reply) == (
        "completed",
        None,
        "Here is a plan",
    )
    assert (status.state, status.reason) == ("completed", None)
    [owner_step] = (await h.facade.steps_for_owner("sess-1", owner=OWNER)).steps
    assert owner_step.state == "completed"


@pytest.mark.asyncio
async def test_a_marked_step_whose_run_a_check_rule_denied_reads_denied():
    h = make_harness()
    await _marked_then_settled(
        h, settled("canceled", cancellation_code="policy", rule_id="r1")
    )

    assert (await _step(h)).state == "denied"


@pytest.mark.asyncio
async def test_a_marked_step_whose_run_failed_reads_its_failure():
    h = make_harness()
    await _marked_then_settled(
        h, settled("failed", failure_code="agent_error", error_summary="Boom")
    )

    step = await _step(h)

    assert (step.state, step.reason) == ("failed", "Boom")


@pytest.mark.asyncio
async def test_a_marked_step_whose_run_the_close_canceled_keeps_the_clients_reason():
    h = make_harness()
    await _marked_then_settled(h, settled("canceled", cancellation_code="room_closed"))

    step = await _step(h)

    assert (step.state, step.reason) == ("failed", CLIENT_CANCELED)


@pytest.mark.asyncio
async def test_a_failed_cancel_of_a_step_its_client_marked_fails_the_send(caplog):
    h = make_harness(on_schedule=[STARTED])
    original = h.store.record_step

    async def record_then_mark(step):
        written = await original(step)
        # The client canceled the recorded step before the send scheduled it.
        await h.store.mark_step_canceled(step.session_id, step.step_id, NOW)
        return written

    async def broken(*args: Any, **kwargs: Any):
        raise RuntimeError("down")

    h.store.record_step = record_then_mark  # type: ignore[method-assign]
    h.engine.cancel = broken  # type: ignore[method-assign]

    with caplog.at_level(logging.WARNING), pytest.raises(AppError) as exc_info:
        await h.send(client=CI, client_label=None)

    # The client was told the step is canceled; a Run that goes on is an error.
    assert exc_info.value.code == "execution_error"
    assert "session_step_cancel_failed" in caplog.text
