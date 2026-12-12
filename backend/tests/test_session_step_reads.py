"""Per-step reads: the Session's state over its steps, each step's grace, the
paused agent and the question label per step.

Several steps are active at once only after the busy check goes; these tests
reach that state through the fake engine, which refuses nothing, so the reads
are pinned before the sends allow it.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from common.dto import ExecutionAck, RoomMessageInfo, RunInfo, RunState
from common.errors import AppError
from tests.test_session_facade import (
    AGENT,
    OTHER_AGENT,
    OWNER,
    WAITING,
    Harness,
    make_harness,
    settled,
    started,
)
from tests.test_session_questions import Setup, rule_ask


def _message(message_id: str, agent_id: str) -> RoomMessageInfo:
    return RoomMessageInfo(
        conversation_id="conv-1",
        message_id=message_id,
        message_type="user",
        content={"message_text": message_id},
        metadata={"extend_info": {"candidate_agent_ids": [agent_id]}},
    )


def _run(run_id: str, state: RunState, trigger: str) -> RunInfo:
    return RunInfo(
        run_id=run_id, conversation_id="conv-1", state=state, trigger_message_id=trigger
    )


async def _step(
    h: Harness,
    step_id: str,
    events: list[tuple[str, dict[str, Any]]],
    *,
    agent_id: str = AGENT,
    at: float | None = None,
) -> None:
    """Send one step whose run emits ``events`` right after the receipt."""
    if at is not None:
        h.clock.now = at
    number = len(h.engine.scheduled) + 1
    h.engine.run_id = f"run-{number}"
    h.engine.on_schedule = list(events)
    h.messages.add(_message(f"msg-{number}", agent_id))
    values: dict[str, Any] = {"client_request_id": step_id, "agent_id": agent_id}
    if number > 1:
        values.update(session_id="sess-1", client_label=None)
    await h.send(**values)


async def _states(h: Harness) -> tuple[str, str, str]:
    """The Session's state on the client check, the owner record and the list."""
    status = await h.check()
    record = await h.facade.record_for_owner("sess-1", owner=OWNER)
    [summary] = (await h.facade.list_for_owner(owner=OWNER)).sessions
    return status.state, record.state, summary.state


# -- The Session's state over its steps -----------------------------------------


@pytest.mark.asyncio
async def test_a_step_waiting_on_the_owner_makes_the_session_wait():
    h = make_harness()
    await _step(h, "cr-a", [started("msg-1"), WAITING])
    await _step(h, "cr-b", [started("msg-2"), settled("completed")])
    h.engine.runs = [_run("run-1", RunState.AWAITING_INPUT, "msg-1")]

    # The latest step completed; the earlier one still waits on the owner.
    assert await _states(h) == ("waiting_on_owner",) * 3
    record = await h.facade.record_for_owner("sess-1", owner=OWNER)
    assert record.paused_agent_id == AGENT


@pytest.mark.asyncio
async def test_a_working_step_makes_the_session_work():
    h = make_harness()
    await _step(h, "cr-a", [started("msg-1")])
    await _step(h, "cr-b", [started("msg-2"), settled("completed")])
    h.engine.runs = [_run("run-1", RunState.PROCESSING, "msg-1")]

    assert await _states(h) == ("working",) * 3


@pytest.mark.asyncio
async def test_waiting_wins_over_working():
    h = make_harness()
    await _step(h, "cr-a", [started("msg-1")])
    await _step(h, "cr-b", [started("msg-2"), WAITING], agent_id=OTHER_AGENT)
    h.engine.runs = [
        _run("run-1", RunState.PROCESSING, "msg-1"),
        _run("run-2", RunState.AWAITING_INPUT, "msg-2"),
    ]

    assert await _states(h) == ("waiting_on_owner",) * 3
    record = await h.facade.record_for_owner("sess-1", owner=OWNER)
    assert record.paused_agent_id == OTHER_AGENT


@pytest.mark.asyncio
async def test_with_no_active_step_the_session_reads_its_latest_step():
    h = make_harness()
    await _step(h, "cr-a", [started("msg-1"), settled("completed")])
    await _step(
        h, "cr-b", [started("msg-2"), settled("failed", error_summary="Agent down")]
    )

    status = await h.check()

    assert (status.state, status.reason) == ("failed", "Agent down")


@pytest.mark.asyncio
async def test_an_ended_step_reads_from_its_own_log_position():
    h = make_harness()
    await _step(h, "cr-a", [started("msg-1"), WAITING])
    await _step(h, "cr-b", [started("msg-2"), settled("completed")])
    # The waiting step's run is no longer active: it is not resolved, and the
    # Session reads its latest step.
    h.engine.runs = []
    h.clock.now = 60.0

    assert await _states(h) == ("completed",) * 3


@pytest.mark.asyncio
async def test_the_paused_agent_is_the_oldest_waiting_steps():
    h = make_harness()
    await _step(h, "cr-a", [started("msg-1"), WAITING], agent_id=OTHER_AGENT)
    await _step(h, "cr-b", [started("msg-2"), WAITING], agent_id=AGENT)
    h.engine.runs = [
        _run("run-2", RunState.AWAITING_INPUT, "msg-2"),
        _run("run-1", RunState.AWAITING_INPUT, "msg-1"),
    ]

    record = await h.facade.record_for_owner("sess-1", owner=OWNER)

    assert record.paused_agent_id == OTHER_AGENT


@pytest.mark.asyncio
async def test_a_copied_step_without_an_agent_is_named_from_its_message():
    h = make_harness()
    await _step(h, "cr-a", [started("msg-1"), WAITING], agent_id=OTHER_AGENT)
    h.engine.runs = [_run("run-1", RunState.AWAITING_INPUT, "msg-1")]
    [step] = h.store.steps_by_session["sess-1"]
    h.store.steps_by_session["sess-1"] = [step.model_copy(update={"agent_id": None})]

    record = await h.facade.record_for_owner("sess-1", owner=OWNER)

    assert record.paused_agent_id == OTHER_AGENT


# -- The grace, per step ------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_second_send_does_not_extend_the_first_steps_grace():
    h = make_harness(start_grace_seconds=10.0)
    await _step(h, "cr-a", [])
    await _step(h, "cr-b", [started("msg-2"), settled("completed")], at=8.0)

    h.clock.now = 9.0
    early = await h.check()
    h.clock.now = 12.0
    late = await h.check()

    # Within its own grace the first step is still starting.
    assert early.state == "working"
    assert [(e.client_request_id, e.state) for e in early.history] == [
        ("cr-a", "working"),
        ("cr-b", "completed"),
    ]
    # After it, the first step failed to start and the Session reads its latest.
    assert late.state == "completed"
    assert [(e.client_request_id, e.state, e.reason) for e in late.history] == [
        ("cr-a", "failed", "run_not_started"),
        ("cr-b", "completed", None),
    ]


@pytest.mark.asyncio
async def test_a_receipt_is_read_with_the_steps_own_grace():
    h = make_harness(start_grace_seconds=10.0)
    await _step(h, "cr-a", [])
    h.clock.now = 30.0
    h.engine.on_schedule = []
    h.messages.add(_message("msg-2", AGENT))
    real_record_step = h.store.record_step

    async def session_write_lost(step):
        # The step is stored; the session read back is missing, so the send
        # keeps the record it read before, whose activity is the first step's.
        return (await real_record_step(step))._replace(session=None)

    h.store.record_step = session_write_lost  # type: ignore[method-assign]
    receipt = await h.send(
        session_id="sess-1", client_request_id="cr-b", client_label=None
    )

    assert receipt.state == "working"


@pytest.mark.asyncio
async def test_an_earlier_step_still_starting_past_its_grace_keeps_the_session_working():
    h = make_harness(start_grace_seconds=10.0)
    await _step(h, "cr-a", [])
    h.engine.pending_messages.add("msg-1")
    await _step(h, "cr-b", [started("msg-2"), settled("completed")], at=8.0)
    h.clock.now = 30.0

    # The first step's orchestration task has not created its Run yet: it is
    # still working, in the Session's state as in its history.
    assert await _states(h) == ("working",) * 3
    history = (await h.check()).history
    assert [(e.client_request_id, e.state) for e in history] == [
        ("cr-a", "working"),
        ("cr-b", "completed"),
    ]


@pytest.mark.asyncio
async def test_a_step_whose_run_starts_between_the_reads_keeps_the_session_working():
    h = make_harness(start_grace_seconds=10.0)
    await _step(h, "cr-a", [started("msg-1")])
    await _step(h, "cr-b", [started("msg-2"), settled("completed")], at=8.0)
    h.clock.now = 30.0
    run_reads = {
        "get_runs_for_room": h.engine.get_runs_for_room,
        "get_runs_for_rooms": h.engine.get_runs_for_rooms,
    }

    def run_created_after_the_read(name):
        async def read(*args):
            # The Runs are read before the first step's task creates its Run;
            # the task then ends, so the step is no longer pending.
            runs = await run_reads[name](*args)
            h.engine.pending_messages.clear()
            h.engine.runs = [_run("run-1", RunState.PROCESSING, "msg-1")]
            return runs

        return read

    for name in run_reads:
        setattr(h.engine, name, run_created_after_the_read(name))

    for read in (
        lambda: h.facade.record_for_owner("sess-1", owner=OWNER),
        h.check,
        lambda: _only_listed(h),
    ):
        h.engine.runs = []
        h.engine.pending_messages.add("msg-1")
        assert (await read()).state == "working"


async def _only_listed(h: Harness):
    [summary] = (await h.facade.list_for_owner(owner=OWNER)).sessions
    return summary


# -- A step recorded while the Session is read -----------------------------------


async def _failed_then_completed(h: Harness) -> None:
    """A failed step, then a completed one still within its grace."""
    await _step(h, "cr-a", [started("msg-1"), settled("failed", error_summary="down")])
    await _step(h, "cr-b", [started("msg-2"), settled("completed")], at=30.0)
    h.clock.now = 31.0


@pytest.mark.asyncio
async def test_a_step_recorded_after_the_latest_was_read_keeps_its_order():
    h = make_harness(start_grace_seconds=10.0)
    await _failed_then_completed(h)
    first = h.store.steps_by_session["sess-1"][0]

    async def latest_read_before_the_second_step(session_id):
        return first

    h.store.latest_step = latest_read_before_the_second_step  # type: ignore[method-assign]

    record = await h.facade.record_for_owner("sess-1", owner=OWNER)

    # The newer step is read after the latest; the Session reads the newest.
    assert (record.state, record.reason) == ("completed", None)


@pytest.mark.asyncio
async def test_the_client_check_reads_its_state_from_the_steps_its_history_shows():
    h = make_harness(start_grace_seconds=10.0)
    await _step(h, "cr-a", [started("msg-1"), settled("failed", error_summary="down")])
    await _step(h, "cr-b", [started("msg-2")], at=30.0)
    h.engine.runs = [_run("run-2", RunState.PROCESSING, "msg-2")]
    first = h.store.steps_by_session["sess-1"][0]

    async def steps_read_before_the_second_step(session_id):
        return [first]

    h.store.steps = steps_read_before_the_second_step  # type: ignore[method-assign]

    status = await h.check()

    # The state and the history come from one read of the steps.
    assert [(e.client_request_id, e.state) for e in status.history] == [
        ("cr-a", "failed")
    ]
    assert (status.state, status.reason) == ("failed", "down")


@pytest.mark.asyncio
async def test_a_grace_longer_than_a_date_can_hold_still_reads():
    h = make_harness(start_grace_seconds=1e11)
    await _step(h, "cr-a", [])

    assert await _states(h) == ("working",) * 3


# -- One step at a time reads as before -------------------------------------------


TRANSITIONS: list[tuple[str, list[tuple[str, dict[str, Any]]], RunState | None]] = [
    ("sent", [], None),
    ("started", [started("msg-1")], RunState.PROCESSING),
    ("waiting", [started("msg-1"), WAITING], RunState.AWAITING_INPUT),
    (
        "answered",
        [
            started("msg-1"),
            WAITING,
            ("run_resumed", {}),
        ],
        RunState.PROCESSING,
    ),
    ("completed", [started("msg-1"), settled("completed")], None),
    ("failed", [started("msg-1"), settled("failed", error_summary="down")], None),
    (
        "denied",
        [started("msg-1"), settled("canceled", cancellation_code="policy")],
        None,
    ),
    (
        "rejected",
        [started("msg-1"), settled("canceled", cancellation_code="owner_refused")],
        None,
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "events", "run_state"), TRANSITIONS)
async def test_a_session_and_its_only_step_read_the_same_at_rest(
    name, events, run_state
):
    h = make_harness(start_grace_seconds=10.0)
    await _step(h, "cr-1", events)
    h.engine.runs = [_run("run-1", run_state, "msg-1")] if run_state is not None else []

    status = await h.check()
    steps = (await h.facade.steps_for_owner("sess-1", owner=OWNER)).steps

    assert [(e.state, e.reason) for e in status.history] == [
        (status.state, status.reason)
    ]
    assert [(s.state, s.reason) for s in steps] == [(status.state, status.reason)]
    assert await _states(h) == (status.state,) * 3


@pytest.mark.asyncio
async def test_a_session_without_a_step_reads_as_before():
    h = make_harness()
    h.engine.ack = ExecutionAck(success=False, error="refused", status_code=400)
    with pytest.raises(AppError):
        await h.send()

    status = await h.check()

    # Only a Session the open route opened reads open without a step.
    assert (status.state, status.reason) == ("failed", "run_not_started")


# -- The waiting list ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_owner_list_keeps_a_session_whose_older_run_waits():
    h = make_harness()
    await _step(h, "cr-a", [started("msg-1"), WAITING])
    await _step(h, "cr-b", [started("msg-2")])
    h.engine.runs = [
        _run("run-2", RunState.PROCESSING, "msg-2"),
        _run("run-1", RunState.AWAITING_INPUT, "msg-1"),
    ]
    waiting = h.store.records["sess-1"]
    for index in range(100):
        newer = waiting.model_copy(
            update={
                "session_id": f"newer-{index}",
                "conversation_id": None,
                "creation_request_id": f"newer-{index}",
                "last_activity_at": waiting.last_activity_at
                + timedelta(minutes=index + 1),
            }
        )
        h.store.records[newer.session_id] = newer

    sessions = (await h.facade.list_for_owner(owner=OWNER)).sessions

    listed = {session.session_id: session.state for session in sessions}
    assert listed["sess-1"] == "waiting_on_owner"


# -- Questions across the Session's steps ----------------------------------------------


async def _granted_two_steps(*rows) -> tuple[Setup, Any]:
    s = Setup()
    client = await s.granted_client()
    h = s.h
    h.engine.on_schedule = [started("msg-1"), WAITING]
    h.messages.add(_message("msg-1", AGENT))
    await h.send(client=client, client_label=None)
    await h.engine.flush()
    h.engine.run_id = "run-2"
    h.engine.on_schedule = [started("msg-2")]
    h.messages.add(_message("msg-2", OTHER_AGENT))
    await h.send(
        client=client,
        session_id="sess-1",
        client_request_id="cr-2",
        agent_id=OTHER_AGENT,
        client_label=None,
    )
    h.engine.runs = [
        _run("run-1", RunState.AWAITING_INPUT, "msg-1"),
        _run("run-2", RunState.PROCESSING, "msg-2"),
    ]
    s.pending(*rows)
    return s, client


@pytest.mark.asyncio
async def test_the_question_of_an_earlier_step_is_shown_with_its_agent():
    s, client = await _granted_two_steps(rule_ask())

    status = await s.check("sess-1", client)

    assert status.state == "waiting_on_owner"
    assert status.question is not None
    assert status.question.question_id == "int-1"
    # Labeled by the step that asked, not by the latest step.
    assert status.question.agent_id == AGENT
    assert status.question.agent_name == "Travel Planner"


@pytest.mark.asyncio
async def test_a_question_of_a_step_that_is_not_the_latest_can_be_answered():
    s, client = await _granted_two_steps(rule_ask())

    answered = await s.answer("sess-1", "int-1", "approve", client)

    assert answered.question_id == "int-1"
    assert [call["interaction_id"] for call in s.answers.resolved] == ["int-1"]


@pytest.mark.asyncio
async def test_questions_of_two_steps_show_none():
    s, client = await _granted_two_steps(
        rule_ask(),
        rule_ask(
            request_id="req-2",
            user_message_id="msg-2",
            interaction_id="int-2",
            client_request_id="cr-2",
            orchestration_run_id="run-2",
        ),
    )

    status = await s.check("sess-1", client)

    assert status.question is None
    await s.answer("sess-1", "int-2", "approve", client)
    assert [call["interaction_id"] for call in s.answers.resolved] == ["int-2"]


@pytest.mark.asyncio
async def test_the_owner_list_names_the_paused_agent_from_the_waiting_message():
    h = make_harness()
    await _step(h, "cr-a", [started("msg-1"), WAITING], agent_id=AGENT)
    [step] = h.store.steps_by_session["sess-1"]
    h.store.steps_by_session["sess-1"] = [
        step.model_copy(update={"agent_id": OTHER_AGENT})
    ]
    h.engine.runs = [_run("run-1", RunState.AWAITING_INPUT, "msg-1")]

    [summary] = (await h.facade.list_for_owner(owner=OWNER)).sessions

    assert summary.state == "waiting_on_owner"
    assert summary.paused_agent_id == AGENT


@pytest.mark.asyncio
async def test_a_step_read_bounded_at_its_settlement_equals_the_step_read():
    from tests.test_session_facade import CLIENT, append_event, final_message

    h = make_harness(
        on_schedule=[started("msg-1"), settled("completed", final_message_id="f1")]
    )
    h.messages.add(final_message("f1", "conv-1", "Here is your plan."))
    await h.send()
    settled_seq = await h.events.latest_seq("conv-1")
    # A later Step's records follow the settlement.
    await append_event(h.events, "conv-1", "run_started", {}, "cr-2", "run-2")
    record = h.store.records["sess-1"]
    step = await h.store.step("sess-1", "cr-1")
    assert step is not None

    bounded, outcome = await h.facade._step_status(
        record, step, CLIENT, until=settled_seq
    )

    full = await h.facade.step_status("sess-1", "cr-1", owner=OWNER, client=CLIENT)
    assert bounded == full
    assert bounded.state == "completed"
    assert bounded.reply == "Here is your plan."
    assert outcome.last_seq == settled_seq


# -- A step's result: reply_files and error ---------------------------------------

FILE_X = "1" * 32
FILE_Y = "2" * 32
FILE_GONE = "3" * 32
FAILED = settled(
    "failed",
    failure_code="internal_error",
    error_summary="The run could not be completed.",
)


def _results_harness(*file_ids: str) -> Harness:
    from tests.test_session_files import FakeFiles

    files = FakeFiles()
    for file_id in file_ids:
        files.add("conv-1", file_id, 7)
    return make_harness(files=files)


def _file(file_id: str):
    from models.session import SessionFile

    return SessionFile(
        file_id=file_id, name="report.pdf", mime_type="application/pdf", size_bytes=7
    )


async def _step_status(h: Harness, step_id: str = "cr-a"):
    from tests.test_session_facade import CLIENT

    return await h.facade.step_status("sess-1", step_id, owner=OWNER, client=CLIENT)


@pytest.mark.asyncio
async def test_a_completed_step_reads_its_reply_files_and_no_error():
    from common.dto import StepResult

    h = _results_harness(FILE_X, FILE_Y)
    h.engine.step_result_map["run-1"] = StepResult(
        run_id="run-1", file_ids=[FILE_Y, FILE_X]
    )
    await _step(h, "cr-a", [started("msg-1"), settled("completed")])

    status = await _step_status(h)
    [entry] = (await h.check()).history

    assert status.state == "completed"
    assert status.reply_files == [_file(FILE_Y), _file(FILE_X)]
    assert status.error is None
    assert entry.reply_files == status.reply_files
    assert entry.error is None


@pytest.mark.asyncio
async def test_a_failed_step_reads_its_error_and_keeps_its_reason():
    from common.dto import StepResult, StepResultError
    from models.session import SessionStepError

    h = _results_harness()
    h.engine.step_result_map["run-1"] = StepResult(
        run_id="run-1",
        error=StepResultError(
            code="agent_failed", agent_code="quota", agent_message="No quota."
        ),
    )
    await _step(h, "cr-a", [started("msg-1"), FAILED])

    status = await _step_status(h)
    [entry] = (await h.check()).history

    assert (status.state, status.reason) == (
        "failed",
        "The run could not be completed.",
    )
    expected = SessionStepError(
        code="agent_failed", message=None, agent_code="quota", agent_message="No quota."
    )
    assert status.error == expected
    assert entry.error == expected
    assert status.reply_files == []


@pytest.mark.asyncio
async def test_a_returned_file_the_store_no_longer_has_is_left_out_and_logged(caplog):
    import logging

    from common.dto import StepResult

    h = _results_harness(FILE_X)
    h.engine.step_result_map["run-1"] = StepResult(
        run_id="run-1", file_ids=[FILE_GONE, FILE_X]
    )
    await _step(h, "cr-a", [started("msg-1"), settled("completed")])

    with caplog.at_level(logging.DEBUG):
        status = await _step_status(h)

    assert status.reply_files == [_file(FILE_X)]
    [record] = [
        r for r in caplog.records if r.getMessage() == "session_reply_file_missing"
    ]
    assert record.levelno == logging.DEBUG
    assert record.session_id == "sess-1"
    assert record.step_id == "cr-a"
    assert record.file_id == FILE_GONE


@pytest.mark.asyncio
async def test_a_running_step_makes_no_results_read():
    h = _results_harness()
    await _step(h, "cr-a", [started("msg-1")])
    h.engine.runs = [_run("run-1", RunState.PROCESSING, "msg-1")]

    status = await _step_status(h)
    await h.check()

    assert status.state == "working"
    assert (status.reply_files, status.error) == ([], None)
    assert h.engine.step_result_reads == []


@pytest.mark.asyncio
async def test_a_canceled_step_makes_no_results_read():
    h = _results_harness()
    await _step(
        h,
        "cr-a",
        [started("msg-1"), settled("canceled", cancellation_code="user_requested")],
    )

    await _step_status(h)

    assert h.engine.step_result_reads == []


@pytest.mark.asyncio
async def test_a_step_without_a_result_reads_empty_fields():
    h = _results_harness()
    await _step(h, "cr-a", [started("msg-1"), settled("completed")])

    status = await _step_status(h)

    assert (status.reply_files, status.error) == ([], None)
    assert h.engine.step_result_reads == [("conv-1", ["run-1"])]


@pytest.mark.asyncio
async def test_the_history_reads_every_settled_steps_result_at_once():
    from common.dto import StepResult

    h = _results_harness(FILE_X, FILE_Y)
    h.engine.step_result_map["run-1"] = StepResult(run_id="run-1", file_ids=[FILE_X])
    h.engine.step_result_map["run-2"] = StepResult(run_id="run-2", file_ids=[FILE_Y])
    await _step(h, "cr-a", [started("msg-1"), settled("completed")])
    await _step(h, "cr-b", [started("msg-2"), settled("completed")])
    await _step(h, "cr-c", [started("msg-3")])
    h.engine.runs = [_run("run-3", RunState.PROCESSING, "msg-3")]
    h.engine.step_result_reads.clear()

    history = (await h.check()).history

    assert [entry.reply_files for entry in history] == [
        [_file(FILE_X)],
        [_file(FILE_Y)],
        [],
    ]
    assert h.engine.step_result_reads == [("conv-1", ["run-1", "run-2"])]


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["engine", "files"])
async def test_a_failed_results_read_is_results_unavailable(failing, caplog):
    from common.dto import StepResult
    from tests.test_session_facade import CLIENT

    h = _results_harness(FILE_X)
    h.engine.step_result_map["run-1"] = StepResult(run_id="run-1", file_ids=[FILE_X])
    await _step(h, "cr-a", [started("msg-1"), settled("completed")])
    if failing == "engine":
        h.engine.step_results_error = RuntimeError("mongo down")
    else:

        async def broken(conversation_id, file_ids):
            raise RuntimeError("file store down")

        h.facade._files.get_for_room_files = broken

    for read in (
        lambda: h.check(),
        lambda: _step_status(h),
        lambda: h.facade.cancel_step("sess-1", "cr-a", owner=OWNER, client=CLIENT),
    ):
        with pytest.raises(AppError) as raised:
            await read()
        assert raised.value.code == "results_unavailable"
        assert "mongo" not in raised.value.message
        assert "file store" not in raised.value.message
    assert [
        r for r in caplog.records if r.getMessage() == "session_results_read_failed"
    ]


@pytest.mark.asyncio
async def test_a_cancel_applied_before_a_failed_result_read_can_be_retried():
    from common.dto import StepResult
    from tests.test_session_facade import CLIENT, append_event

    h = _results_harness()
    h.engine.step_result_map["run-1"] = StepResult(run_id="run-1")
    await _step(h, "cr-a", [started("msg-1")])
    h.engine.runs = [_run("run-1", RunState.PROCESSING, "msg-1")]
    real_cancel = h.engine.cancel

    async def cancel_and_settle(conversation_id, message_id, **kwargs):
        applied = await real_cancel(conversation_id, message_id, **kwargs)
        # The Run settled failed while the cancel reached it.
        kind, payload = FAILED
        await append_event(h.events, "conv-1", kind, payload, "cr-a", "run-1")
        h.engine.runs = []
        return applied

    h.engine.cancel = cancel_and_settle
    h.engine.step_results_error = RuntimeError("mongo down")

    with pytest.raises(AppError) as raised:
        await h.facade.cancel_step("sess-1", "cr-a", owner=OWNER, client=CLIENT)
    assert raised.value.code == "results_unavailable"
    assert len(h.engine.canceled) == 1

    h.engine.step_results_error = None
    status = await h.facade.cancel_step("sess-1", "cr-a", owner=OWNER, client=CLIENT)

    assert status.state == "failed"
    assert (status.reply_files, status.error) == ([], None)


# -- The owner's step view: the newest, or from a step ---------------------------


async def _five_steps(h: Harness) -> None:
    for index in range(5):
        await _step(
            h,
            f"cr-{index}",
            [started(f"msg-{index + 1}"), settled("completed")],
            at=float(index),
        )


def _spy_outcomes(h: Harness) -> list[tuple[list[str], int]]:
    calls: list[tuple[list[str], int]] = []
    real = h.facade._waiter.outcomes

    async def outcomes(conversation_id, correlation_ids, *, after):
        calls.append((list(correlation_ids), after))
        return await real(conversation_id, correlation_ids, after=after)

    h.facade._waiter.outcomes = outcomes  # type: ignore[method-assign]
    return calls


@pytest.mark.asyncio
async def test_the_newest_steps_read_as_the_full_read_from_the_oldest_selected():
    h = make_harness()
    await _five_steps(h)
    full = await h.facade.steps_for_owner("sess-1", owner=OWNER)
    calls = _spy_outcomes(h)

    newest = await h.facade.steps_for_owner("sess-1", owner=OWNER, limit=2)

    assert [step.step_id for step in newest.steps] == ["cr-3", "cr-4"]
    assert newest.total_steps == full.total_steps == 5
    assert newest.steps == full.steps[3:]
    third = await h.store.step("sess-1", "cr-3")
    assert third is not None and third.event_seq > 0
    assert calls == [(["cr-3", "cr-4"], third.event_seq)]


@pytest.mark.asyncio
async def test_the_full_read_still_reads_from_the_start_of_the_log():
    h = make_harness()
    await _five_steps(h)
    calls = _spy_outcomes(h)

    full = await h.facade.steps_for_owner("sess-1", owner=OWNER)

    assert [step.step_id for step in full.steps] == [f"cr-{n}" for n in range(5)]
    assert full.total_steps == 5
    assert [after for _ids, after in calls] == [0]


@pytest.mark.asyncio
async def test_the_steps_since_one_read_it_and_every_later_step():
    h = make_harness()
    await _five_steps(h)
    full = await h.facade.steps_for_owner("sess-1", owner=OWNER)
    calls = _spy_outcomes(h)

    since = await h.facade.steps_for_owner("sess-1", owner=OWNER, since="cr-2")

    assert [step.step_id for step in since.steps] == ["cr-2", "cr-3", "cr-4"]
    assert since.steps == full.steps[2:]
    assert since.total_steps == 5
    anchor = await h.store.step("sess-1", "cr-2")
    assert anchor is not None
    assert calls == [(["cr-2", "cr-3", "cr-4"], anchor.event_seq)]


@pytest.mark.asyncio
async def test_a_since_that_is_no_step_of_the_session_is_step_not_found():
    h = make_harness()
    await _five_steps(h)
    other = (await h.store.step("sess-1", "cr-0")).model_copy(  # type: ignore[union-attr]
        update={"session_id": "sess-2", "step_id": "other-step"}
    )
    h.store.steps_by_session["sess-2"] = [other]

    for since in ("other-step", "cr-missing"):
        with pytest.raises(AppError) as raised:
            await h.facade.steps_for_owner("sess-1", owner=OWNER, since=since)
        assert raised.value.code == "step_not_found"


@pytest.mark.asyncio
async def test_another_owners_session_is_not_found_with_any_anchor():
    from session.protocols import SessionOwner

    h = make_harness()
    await _five_steps(h)
    other = SessionOwner(user_id="someone-else", name="x")

    for values in ({"since": "cr-2"}, {"since": "cr-missing"}, {"limit": 2}):
        with pytest.raises(AppError) as raised:
            await h.facade.steps_for_owner("sess-1", owner=other, **values)
        assert raised.value.code == "session_not_found"


@pytest.mark.asyncio
async def test_an_open_session_with_no_step_reads_an_empty_page_without_a_scan():
    from models.session import SessionOpenRequest
    from tests.test_session_facade import CI

    h = make_harness()
    await h.facade.open(
        SessionOpenRequest(client_request_id="open-1"), owner=OWNER, client=CI
    )
    assert h.store.records["sess-1"].conversation_id is not None
    calls = _spy_outcomes(h)

    newest = await h.facade.steps_for_owner("sess-1", owner=OWNER, limit=50)
    full = await h.facade.steps_for_owner("sess-1", owner=OWNER)

    assert (newest.steps, newest.total_steps) == ([], 0)
    assert (full.steps, full.total_steps) == ([], 0)
    assert [ids for ids, _after in calls if ids] == []
