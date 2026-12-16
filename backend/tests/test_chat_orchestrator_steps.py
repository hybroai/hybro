"""A model turn's agent calls as Steps (plan sections 9.1 to 9.6)."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import pytest

from chat.orchestrator import steps
from chat.orchestrator.client import (
    ClientApiError,
    ClientApiUnavailable,
    StepRefused,
    StepStateItem,
    StreamEndItem,
)
from chat.orchestrator.contracts.models import TextPart, ToolResult
from chat.orchestrator.contracts.run_state import (
    _AGENT_CALL_DENIED_TEXT,
    AGENT_CALL_DENIED,
)
from chat.orchestrator.host import HostWriteError
from chat.orchestrator.steps import (
    FIXED_TEXT,
    parallel_limit,
    refused_tool_result,
    step_tool_result,
)
from chat.orchestrator.task import TurnWriteConflict
from execution.orchestrator.models import StoredStepResult
from execution.orchestrator_routing import step_result_from_stored
from models.session import SessionStepError, SessionStepEvent, SessionStepStatus
from session import projection
from tests._chat_model_helpers import final_events, profile, tool_events
from tests._chat_orchestrator_helpers import (  # noqa: F401
    NOW,
    events,
    five_second_limit,
    until,
)
from tests._chat_turn_harness import (
    FakeCore,
    agent,
    ended,
    profiles_for,
    task_call,
    tool_name,
    wire,
)

QUESTION_REPEATED_TEXT = (
    "The agent asked again a question it had already asked in this step, so "
    "the step cannot go on. Start a new step."
)

# -- 9.6: the result the model sees -------------------------------------------------


def _core_step(
    state: str,
    *,
    reason: str | None = None,
    stored: ToolResult | None = None,
    terminal_reason: str | None = None,
    reply: str | None = None,
) -> SessionStepStatus:
    """A Step as the core builds it from a kernel result (``step_result_from_stored``
    and ``session/facade.py``'s ``SessionStepError``)."""

    error = None
    if stored is not None:
        result = step_result_from_stored(
            StoredStepResult(
                run_id="run-1",
                status="completed" if stored.status == "completed" else "failed",
                terminal_reason=terminal_reason,
                result_status=stored.status,
                error_code=stored.error_code,
                agent_error_code=stored.agent_error_code,
                agent_error_message=stored.agent_error_message,
            )
        )
        if result.error is not None:
            error = SessionStepError(**result.error.model_dump())
    return SessionStepStatus(
        step_id="step-1",
        text="task",
        state=state,  # type: ignore[arg-type]
        reason=reason,
        reply=reply,
        sent_at=NOW,
        error=error,
    )


def _kernel(status: str, code: str | None = None, **agent: str) -> ToolResult:
    return ToolResult(
        call_id="model-1",
        tool_name="agent_x",
        status=status,  # type: ignore[arg-type]
        content=[TextPart(text="the kernel's own message")],
        artifact_refs=[],
        error_code=code,
        error_message="the kernel's own message" if code else None,
        **agent,
    )


def _seen(result: ToolResult) -> tuple[Any, ...]:
    return (
        result.status,
        [part.text for part in result.content if isinstance(part, TextPart)],
        result.error_code,
        result.error_message,
        result.agent_error_code,
        result.agent_error_message,
    )


@pytest.mark.parametrize(
    ("step", "expected"),
    [
        pytest.param(
            _core_step("completed", reply="the answer"),
            ("completed", ["the answer"], None, None, None, None),
            id="completed",
        ),
        pytest.param(
            _core_step(
                "failed",
                reason="dispatch failed",
                stored=_kernel(
                    "failed",
                    "dispatch_failed",
                    agent_error_code="E42",
                    agent_error_message="the agent's words",
                ),
            ),
            (
                "failed",
                [FIXED_TEXT],
                "dispatch_failed",
                FIXED_TEXT,
                "E42",
                "the agent's words",
            ),
            id="failed-with-stored-code",
        ),
        pytest.param(
            _core_step(
                "failed",
                reason="secret free text from a settlement",
                stored=_kernel("failed", None, agent_error_code="E7"),
            ),
            ("failed", [], "agent_failed", None, "E7", None),
            id="failed-without-stored-code",
        ),
        pytest.param(
            _core_step(
                "failed",
                reason="dispatch failed",
                stored=_kernel("failed", "dispatch_failed"),
                terminal_reason="passthrough_file_not_accepted",
            ),
            (
                "failed",
                ["The agent does not accept one of the step's files."],
                "file_not_accepted",
                "The agent does not accept one of the step's files.",
                None,
                None,
            ),
            id="file-not-accepted",
        ),
        pytest.param(
            _core_step(
                "failed",
                reason="x",
                stored=_kernel("failed", "dispatch_failed"),
                terminal_reason="passthrough_skill_not_found",
            ),
            (
                "failed",
                ["The agent has no skill with this id."],
                "skill_not_found",
                "The agent has no skill with this id.",
                None,
                None,
            ),
            id="skill-not-found",
        ),
        pytest.param(
            _core_step(
                "failed",
                reason="The run could not be completed.",
                stored=_kernel("canceled", "interaction_abandoned"),
                terminal_reason="agent_question_repeated",
            ),
            (
                "failed",
                [QUESTION_REPEATED_TEXT],
                "agent_question_repeated",
                QUESTION_REPEATED_TEXT,
                None,
                None,
            ),
            id="agent-question-repeated",
        ),
        pytest.param(
            _core_step("failed", reason=projection.RUN_NOT_STARTED),
            ("failed", [FIXED_TEXT], "run_not_started", FIXED_TEXT, None, None),
            id="run-not-started",
        ),
        pytest.param(
            # A canceled Step carries an error too; the reason row wins.
            _core_step(
                "failed",
                reason=projection.CLIENT_CANCELED,
                stored=_kernel("canceled", None, agent_error_code="E1"),
            ),
            ("canceled", [FIXED_TEXT], "step_canceled", FIXED_TEXT, None, None),
            id="canceled-with-error",
        ),
        pytest.param(
            _core_step("failed", reason="canceled"),
            ("canceled", [FIXED_TEXT], "step_canceled", FIXED_TEXT, None, None),
            id="bare-canceled",
        ),
        pytest.param(
            _core_step("failed", reason="the settlement's free text summary"),
            ("failed", [FIXED_TEXT], "step_failed", FIXED_TEXT, None, None),
            id="failed-free-text-no-error",
        ),
        pytest.param(
            _core_step("closed"),
            ("canceled", [FIXED_TEXT], "session_closed", FIXED_TEXT, None, None),
            id="closed",
        ),
        pytest.param(
            _core_step("rejected"),
            ("canceled", [FIXED_TEXT], "owner_rejected", FIXED_TEXT, None, None),
            id="rejected",
        ),
        pytest.param(
            _core_step("denied", reason=projection.denied_reason("rule-1")),
            (
                "rejected",
                [_AGENT_CALL_DENIED_TEXT],
                AGENT_CALL_DENIED,
                _AGENT_CALL_DENIED_TEXT,
                None,
                None,
            ),
            id="denied",
        ),
    ],
)
def test_step_result_follows_the_table_over_the_cores_projection(step, expected):
    result = step_tool_result("model-1", "agent_x", step)

    assert result.call_id == "model-1"
    assert result.tool_name == "agent_x"
    assert _seen(result) == expected


def test_a_free_text_reason_never_becomes_a_code():
    reason = "Agent crashed: token sk-abc in the trace"
    for error in (None, SessionStepError(code="agent_failed")):
        step = SessionStepStatus(
            step_id="s",
            text="t",
            state="failed",
            reason=reason,
            sent_at=NOW,
            error=error,
        )
        result = step_tool_result("m", "t", step)
        dumped = json.dumps(result.model_dump(mode="json"))
        assert reason not in dumped
        assert "sk-abc" not in dumped


def test_a_refused_send_carries_the_cores_code():
    result = refused_tool_result("m", "t", "agent_not_found")

    assert _seen(result) == (
        "failed",
        [FIXED_TEXT],
        "agent_not_found",
        FIXED_TEXT,
        None,
        None,
    )


def test_run_not_started_matches_the_core():
    assert steps.RUN_NOT_STARTED == projection.RUN_NOT_STARTED


def test_the_new_codes_are_listed_once():
    assert set(steps.STEP_RESULT_CODES) == {
        "run_not_started",
        "step_canceled",
        "step_failed",
        "session_closed",
        "owner_rejected",
        "file_not_found",
        "file_too_large",
        "files_too_large",
        "agent_question_unsupported",
    }


@pytest.mark.parametrize(
    ("profile_id", "tool_execution", "max_calls", "expected"),
    [
        ("fast", "parallel", 10, 3),
        ("ultimate", "parallel", 10, 4),
        ("ultimate", "parallel", 2, 2),
        ("fast", "sequential", 10, 1),
    ],
)
def test_parallel_limit(profile_id, tool_execution, max_calls, expected):
    snapshot = profile(
        profile_id, tool_execution=tool_execution, max_agent_calls=max_calls
    )

    assert parallel_limit(snapshot) == expected


# -- frames -------------------------------------------------------------------------


async def _run_events(wired) -> list[dict[str, Any]]:
    return [
        {"type": row["payload_public"]["type"], **row["payload_public"]["payload"]}
        for row in await wired.rows()
        if row["kind"] == "run_event"
    ]


async def _ends(wired) -> list[dict[str, Any]]:
    return [
        event
        for event in await _run_events(wired)
        if event["type"] == "tool_execution_end"
    ]


async def _starts(wired) -> list[dict[str, Any]]:
    return [
        event
        for event in await _run_events(wired)
        if event["type"] == "tool_execution_start"
    ]


def _model_results(wired, request_index: int) -> list[Any]:
    """The tool results the model saw in its ``request_index``-th request."""

    request = wired.runtime.requests[request_index]
    return [
        message
        for message in request.messages
        if getattr(message, "role", None) == "tool"
    ]


@pytest.mark.parametrize(
    ("state", "outcome", "failure_reason"),
    [
        ("completed", "completed", None),
        ("failed", "failed", "execution"),
        ("closed", "canceled", None),
        ("rejected", "canceled", None),
        ("denied", "failed", "rejected"),
    ],
)
async def test_end_frame_follows_the_result_status(state, outcome, failure_reason):
    core = FakeCore()
    core.auto_end = state
    wired = await wire([tool_events(task_call("c1")), final_events("done")], core=core)

    await wired.run()

    (end,) = await _ends(wired)
    assert end["outcome"] == outcome
    assert end.get("failure_reason") == failure_reason
    stored = await wired.stored()
    # A ``closed`` Step means its Session's close ended it: the turn ends
    # ``failed`` ``session_closed`` (O1, D4); every other end is a result.
    expected = (
        ("failed", "session_closed")
        if state == "closed"
        else (
            "completed",
            "completed",
        )
    )
    assert (stored.status, stored.reason) == expected


async def test_a_denied_call_is_not_a_declaration_failure():
    core = FakeCore()
    core.auto_end = "denied"
    wired = await wire([tool_events(task_call("c1")), final_events("done")], core=core)

    await wired.run()

    kinds = await wired.kinds()
    assert "tool_execution_start" in kinds
    assert "retry_scheduled" not in kinds
    call = (await wired.stored()).calls[0]
    assert call.result is not None
    assert call.result["status"] == "rejected"
    assert call.result["error_code"] == AGENT_CALL_DENIED
    entry = (await wired.stored()).loop_state.tool_batches[0].entries[0]
    assert entry.denied_by_rule is None or entry.denied_by_rule is False


# -- 9.1: checks before sending ----------------------------------------------------


async def test_unknown_tool_and_later_call_are_rejected_without_a_send():
    wired = await wire(
        [
            tool_events(
                ("c1", "agent_not_listed", json.dumps({"task": "x"})),
                task_call("c2"),
            ),
            final_events("done"),
        ]
    )

    await wired.run()

    assert wired.core.sends == []
    entries = (await wired.stored()).loop_state.tool_batches[0].entries
    first, second = (entry.buffered_terminal_result for entry in entries)
    assert first.error_code == "invalid_tool_call"
    assert first.error_message == (
        "Unknown tool. Choose a tool from the current catalog and retry."
    )
    assert second.error_code == "skipped_due_to_prior_rejection"
    assert "retry_scheduled" in await wired.kinds()
    assert (await wired.stored()).status == "completed"


@pytest.mark.parametrize("arguments", [{}, {"task": "   "}, {"task": 3}])
async def test_a_schema_error_is_rejected_before_any_send(arguments):
    wired = await wire(
        [
            tool_events(("c1", tool_name(), json.dumps(arguments))),
            final_events("done"),
        ]
    )

    await wired.run()

    assert wired.core.sends == []
    entry = (await wired.stored()).loop_state.tool_batches[0].entries[0]
    assert entry.buffered_terminal_result.error_code == "invalid_tool_call"


async def test_the_call_budget_refuses_the_extra_call():
    wired = await wire(
        [tool_events(task_call("c1"), task_call("c2")), final_events("done")],
        profiles=profiles_for(max_agent_calls=1),
    )

    await wired.run()

    assert len(wired.core.sends) == 1
    entries = (await wired.stored()).loop_state.tool_batches[0].entries
    assert entries[1].buffered_terminal_result.error_code == (
        "tool_call_budget_exhausted"
    )


async def test_the_deadline_before_a_send_ends_budget_exhausted():
    wired = await wire([tool_events(task_call("c1"))])
    # The model turn runs past the profile's 120 s deadline.
    original = wired.runtime.stream_turn

    async def slow(request, *, signal):
        wired.clock.extra += __import__("datetime").timedelta(seconds=500)
        async for event in original(request, signal=signal):
            yield event

    wired.runtime.stream_turn = slow  # type: ignore[method-assign]

    await wired.run()

    stored = await wired.stored()
    assert wired.core.sends == []
    assert stored.status == "budget_exhausted"


# -- 9.2 and 9.3: store, send, wait --------------------------------------------------


async def test_the_sent_body_is_the_stored_body():
    core = FakeCore(agents=[agent("agent-a", skills=["plan"])])
    wired = await wire(
        [
            tool_events(task_call("c1", task="Plan a trip", skill_id="plan")),
            final_events("done"),
        ],
        core=core,
    )

    await wired.run()

    call = (await wired.stored()).calls[0]
    assert core.sends == [call.send_body]
    assert call.send_body == {
        "session_id": "session-1",
        "agent_id": "agent-a",
        # D17: the person's message after the task (B6 3.6).
        "text": "Plan a trip\n\n[The user's original message]\nhello",
        "client_request_id": call.step_id,
        "time_limit_seconds": 120,
        "skill_id": "plan",
    }


@pytest.mark.parametrize(("profile_id", "limit"), [("fast", 3), ("ultimate", 4)])
async def test_open_step_limit_with_a_batch_of_six(profile_id, limit):
    core = FakeCore()
    core.auto_end = None
    calls = [task_call(f"c{index}", task=f"task {index}") for index in range(6)]
    mode = "direct" if profile_id == "fast" else "supervisor"
    wired = await wire(
        [tool_events(*calls), final_events("done")], core=core, mode=mode
    )
    runner = asyncio.create_task(wired.run())

    await until(lambda: len(core.sends) == limit)
    await asyncio.sleep(0)
    assert len(core.sends) == limit
    step_ids = [send["client_request_id"] for send in core.sends]
    core.end(step_ids[0])
    await until(lambda: len(core.sends) == limit + 1)
    for step_id in [send["client_request_id"] for send in core.sends][1:]:
        core.end(step_id)
    await until(lambda: len(core.sends) == 6)
    for step_id in [send["client_request_id"] for send in core.sends][limit + 1 :]:
        core.end(step_id)
    await runner

    assert [send["text"] for send in core.sends] == [
        f"task {index}\n\n[The user's original message]\nhello" for index in range(6)
    ]
    starts = await _starts(wired)
    assert [start["tool_call_id"] for start in starts] == [
        call.call_id for call in (await wired.stored()).calls
    ]
    assert (await wired.stored()).status == "completed"


async def test_a_sequential_profile_sends_one_at_a_time():
    core = FakeCore()
    core.auto_end = None
    wired = await wire(
        [tool_events(task_call("c1"), task_call("c2")), final_events("done")],
        core=core,
        profiles=profiles_for(tool_execution="sequential"),
    )
    runner = asyncio.create_task(wired.run())

    await until(lambda: len(core.sends) == 1)
    await asyncio.sleep(0)
    assert len(core.sends) == 1
    core.end(core.sends[0]["client_request_id"])
    await until(lambda: len(core.sends) == 2)
    core.end(core.sends[1]["client_request_id"])
    await runner

    assert (await wired.stored()).status == "completed"


async def test_a_refused_send_ends_the_call_and_the_batch_goes_on():
    core = FakeCore(agents=[agent("agent-a"), agent("agent-b")])
    core.refused["agent-b"] = StepRefused(404, "agent_not_found")
    wired = await wire(
        [
            tool_events(task_call("c1"), task_call("c2", agent_id="agent-b")),
            final_events("done"),
        ],
        core=core,
        room_agents=["agent-a", "agent-b"],
    )

    await wired.run()

    calls = (await wired.stored()).calls
    assert calls[0].result["status"] == "completed"
    assert calls[1].result["error_code"] == "agent_not_found"
    assert calls[1].step_state == "refused"
    assert (await wired.stored()).status == "completed"


async def test_a_receipt_already_ended_is_read_at_once():
    core = FakeCore()
    core.auto_end = None
    core.receipt_state = "completed"
    original = core.send_step

    async def send(body, **kwargs):
        receipt = await original(body, **kwargs)
        core.steps[body["client_request_id"]] = __import__(
            "tests._chat_turn_harness", fromlist=["ended"]
        ).ended(body["client_request_id"], reply="read reply")
        return receipt

    core.send_step = send  # type: ignore[method-assign]
    wired = await wire([tool_events(task_call("c1")), final_events("done")], core=core)

    await wired.run()

    assert core.reads == [core.sends[0]["client_request_id"]]
    call = (await wired.stored()).calls[0]
    assert call.result["content"][0]["text"] == "read reply"


# -- 9.5: the 60-s read --------------------------------------------------------------


async def test_a_step_with_no_event_is_read_once_at_sixty_seconds():
    core = FakeCore()
    core.auto_end = None
    wired = await wire([tool_events(task_call("c1")), final_events("done")], core=core)
    runner = asyncio.create_task(wired.run())

    await until(lambda: len(core.sends) == 1)
    await wired.manual.parked(1)
    wired.manual.advance_to_next()
    await until(lambda: len(core.reads) == 1)
    assert wired.manual.now == 60
    # Still working: no timer is set for a second read.
    for _ in range(20):
        await asyncio.sleep(0)
    assert wired.manual.parked_count == 0
    assert len(core.reads) == 1
    step_id = core.sends[0]["client_request_id"]
    core.end(step_id)
    await runner

    assert core.reads == [step_id]
    assert (await wired.stored()).status == "completed"


async def test_an_ended_state_from_the_read_applies():
    core = FakeCore()
    core.auto_end = None
    wired = await wire([tool_events(task_call("c1")), final_events("done")], core=core)
    runner = asyncio.create_task(wired.run())

    await until(lambda: len(core.sends) == 1)
    step_id = core.sends[0]["client_request_id"]
    from tests._chat_turn_harness import ended

    core.steps[step_id] = ended(step_id, reply="from the read")
    await wired.manual.parked(1)
    wired.manual.advance_to_next()
    await runner

    call = (await wired.stored()).calls[0]
    assert call.result["content"][0]["text"] == "from the read"


# -- O6: a held Step -----------------------------------------------------------------


@pytest.mark.parametrize("held", ["waiting_on_owner", "waiting_on_client"])
async def test_a_held_step_keeps_the_batch_waiting(held):
    from chat.orchestrator.client import StepStateItem
    from models.session import SessionStepEvent

    core = FakeCore()
    core.auto_end = None
    wired = await wire([tool_events(task_call("c1")), final_events("done")], core=core)
    runner = asyncio.create_task(wired.run())

    await until(lambda: len(core.sends) == 1)
    step_id = core.sends[0]["client_request_id"]
    core.push(
        StepStateItem(
            event=SessionStepEvent(
                session_id="session-1",
                step_id=step_id,
                client_request_id=step_id,
                state=held,  # type: ignore[arg-type]
            ),
            event_id=1,
        )
    )
    await until(lambda: wired.notes.steps.get(step_id) is not None)
    await asyncio.sleep(0)
    assert not runner.done()
    assert (await wired.stored()).status == "waiting"
    core.end(step_id)
    await runner

    assert (await wired.stored()).status == "completed"


# -- the turn ends mid-batch ---------------------------------------------------------


async def test_queued_calls_have_no_public_id_when_the_turn_ends():
    core = FakeCore()
    core.auto_end = None
    calls = [task_call(f"c{index}") for index in range(6)]
    wired = await wire([tool_events(*calls)], core=core)
    runner = asyncio.create_task(wired.run())

    await until(lambda: len(core.sends) == 3)
    core.push(StreamEndItem(reason="unauthorized"))
    await runner

    stored = await wired.stored()
    assert stored.status == "failed"
    assert stored.reason == "client_api_unauthorized"
    entries = stored.loop_state.tool_batches[0].entries
    assert [entry.opaque_public_call_id is not None for entry in entries] == [
        True,
        True,
        True,
        False,
        False,
        False,
    ]
    starts = await _starts(wired)
    assert len(starts) == 3
    kinds = await wired.kinds()
    assert kinds[-2:] == ["run_settled", "processing_status:failed"]
    assert await wired.folded() == "failed"
    # The open Steps are canceled after the turn settled.
    assert sorted(step for step, _ in core.cancels) == sorted(
        send["client_request_id"] for send in core.sends
    )


async def test_an_end_that_arrives_with_the_stream_failure_is_written_first():
    """A Step's end and the stream's end applied in one drain: the call is
    written completed, and the ended Step is not canceled."""

    core = FakeCore()
    core.auto_end = None
    wired = await wire([tool_events(task_call("c1"))], core=core)
    runner = asyncio.create_task(wired.run())

    await until(lambda: len(core.sends) == 1)
    core.end(core.sends[0]["client_request_id"])
    core.push(StreamEndItem(reason="unauthorized"))
    await runner

    stored = await wired.stored()
    assert stored.status == "failed"
    assert stored.reason == "client_api_unauthorized"
    assert stored.calls[0].result is not None
    (entry,) = stored.loop_state.tool_batches[0].entries
    assert entry.buffered_terminal_result.status == "completed"
    assert core.cancels == []


async def test_an_end_that_arrives_during_a_raising_send_is_written_first():
    """c1's Step ends while c2's send is retrying; the send then gives up.
    c1 is written completed and only c2's Step is canceled."""

    class SlowSecondSend(FakeCore):
        def __init__(self) -> None:
            super().__init__()
            self.auto_end = None
            self.release = asyncio.Event()

        async def send_step(self, body, *, waits, deadline):
            if len(self.sends) == 1:
                self.sends.append(dict(body))
                await waits.wait(self.release.wait())
                raise ClientApiUnavailable("deadline")
            return await super().send_step(body, waits=waits, deadline=deadline)

    core = SlowSecondSend()
    wired = await wire([tool_events(task_call("c1"), task_call("c2"))], core=core)
    runner = asyncio.create_task(wired.run())

    await until(lambda: len(core.sends) == 2)
    first, second = (send["client_request_id"] for send in core.sends)
    core.end(first)
    await until(lambda: first in wired.notes.steps)
    core.release.set()
    await runner

    stored = await wired.stored()
    assert stored.status == "failed"
    assert stored.reason == "client_api_unavailable"
    assert stored.calls[0].result is not None
    entries = stored.loop_state.tool_batches[0].entries
    assert [entry.buffered_terminal_result.status for entry in entries] == [
        "completed",
        "failed",
    ]
    assert [step for step, _ in core.cancels] == [second]


class _SecondSendGivesUp(FakeCore):
    """The second send waits through the task, as the client's retries do,
    then raises ``error``; before it raises, ``on_release`` runs."""

    def __init__(self, error: ClientApiError) -> None:
        super().__init__()
        self.auto_end = None
        self.error = error
        self.release = asyncio.Event()
        self.on_release: Any = None

    async def send_step(self, body, *, waits, deadline):
        if len(self.sends) != 1:
            return await super().send_step(body, waits=waits, deadline=deadline)
        self.sends.append(dict(body))

        async def give_up():
            await self.release.wait()
            if self.on_release is not None:
                await self.on_release()
            raise self.error

        return await waits.wait(give_up())


async def test_an_end_queued_behind_another_note_is_written_before_the_turn_ends():
    """c1's ``working`` and ``completed`` notes are both queued when c2's send
    gives up: the task applies one, and the rest is drained before the
    ended calls are written."""

    core = _SecondSendGivesUp(ClientApiUnavailable("deadline"))
    wired = await wire([tool_events(task_call("c1"), task_call("c2"))], core=core)
    queued: list[object] = []
    enqueue = wired.task.enqueue

    def counting(message: object) -> None:
        queued.append(message)
        enqueue(message)

    wired.task.enqueue = counting  # type: ignore[method-assign]

    async def both_queued() -> None:
        first = core.sends[0]["client_request_id"]
        working = SessionStepEvent(
            session_id="session-1",
            step_id=first,
            client_request_id=first,
            state="working",
        )
        core.push(StepStateItem(event=working, event_id=100))
        core.push(StepStateItem(event=ended(first, "completed"), event_id=101))
        while len(queued) < 2:
            await asyncio.sleep(0)

    core.on_release = both_queued
    runner = asyncio.create_task(wired.run())
    await until(lambda: len(core.sends) == 2)
    second = core.sends[1]["client_request_id"]
    core.release.set()
    await runner

    stored = await wired.stored()
    assert stored.reason == "client_api_unavailable"
    entries = stored.loop_state.tool_batches[0].entries
    assert [entry.buffered_terminal_result.status for entry in entries] == [
        "completed",
        "failed",
    ]
    assert [step for step, _ in core.cancels] == [second]


async def _a_failing_end_write(monkeypatch, error: Exception, caplog):
    """c1 ends during c2's retrying send; c2's send then raises a Client API
    error with a code, and writing c1's end raises ``error``."""

    caplog.set_level(logging.INFO)
    core = _SecondSendGivesUp(ClientApiError(502, "core_unavailable"))
    wired = await wire([tool_events(task_call("c1"), task_call("c2"))], core=core)

    async def failing_end_call(*args: Any, **kwargs: Any) -> None:
        raise error

    monkeypatch.setattr(steps, "_end_call", failing_end_call)
    runner = asyncio.create_task(wired.run())
    await until(lambda: len(core.sends) == 2)
    first = core.sends[0]["client_request_id"]
    core.end(first)
    await until(lambda: first in wired.notes.steps)
    core.release.set()
    await asyncio.wait({runner})
    return wired, runner


async def test_a_failing_end_write_keeps_the_client_api_error(monkeypatch, caplog):
    wired, runner = await _a_failing_end_write(
        monkeypatch, RuntimeError("write failed"), caplog
    )

    assert runner.exception() is None
    stored = await wired.stored()
    assert stored.status == "failed"
    assert stored.reason == "internal_error"
    failed = [
        (r.error_class, getattr(r, "stage", None), getattr(r, "code", None))
        for r in events(caplog, "chat_turn_failed")
    ]
    assert failed == [
        ("RuntimeError", "write_ended", None),
        ("ClientApiError", None, "core_unavailable"),
    ]


async def test_a_lost_end_write_still_names_the_client_api_error(monkeypatch, caplog):
    wired, _runner = await _a_failing_end_write(
        monkeypatch, TurnWriteConflict(), caplog
    )

    stored = await wired.stored()
    assert stored.status not in {"failed", "completed"}
    failed = [
        (r.error_class, getattr(r, "stage", None), getattr(r, "code", None))
        for r in events(caplog, "chat_turn_failed")
    ]
    assert ("ClientApiError", "write_ended", "core_unavailable") in failed


async def test_a_refused_end_write_leaves_the_turn_open(monkeypatch, caplog):
    """A refused host write leaves the turn open (O10), the Client API error
    or not: no end and no Step cancel."""

    wired, runner = await _a_failing_end_write(
        monkeypatch, HostWriteError("the turn's write was refused"), caplog
    )

    assert runner.exception() is None
    stored = await wired.stored()
    assert stored.status not in {"failed", "completed"}
    assert wired.core.cancels == []
    failed = [
        (r.error_class, getattr(r, "stage", None), getattr(r, "code", None))
        for r in events(caplog, "chat_turn_failed")
    ]
    assert failed == [
        ("ClientApiError", "write_ended", "core_unavailable"),
        ("HostWriteError", None, None),
    ]


async def test_a_mid_batch_end_publishes_the_ended_calls_end_frame():
    core = FakeCore()
    core.auto_end = None
    wired = await wire([tool_events(task_call("c1"), task_call("c2"))], core=core)
    runner = asyncio.create_task(wired.run())

    await until(lambda: len(core.sends) == 2)
    first = core.sends[0]["client_request_id"]
    core.end(first)
    await until(lambda: wired.turn.calls[0].result is not None)
    core.push(StreamEndItem(reason="unauthorized"))
    await runner

    stored = await wired.stored()
    assert stored.status == "failed"
    ends = await _ends(wired)
    assert [end["outcome"] for end in ends][0] == "completed"
    assert {end["tool_call_id"] for end in ends} == {
        call.call_id for call in stored.calls
    }
    assert (await wired.kinds())[-2:] == ["run_settled", "processing_status:failed"]
    assert await wired.folded() == "failed"
    assert [step for step, _ in core.cancels] == [core.sends[1]["client_request_id"]]


async def test_a_retried_send_carries_the_stored_body_byte_for_byte():
    """B2's stored-body test, through the host and the real client."""

    import httpx

    from chat.orchestrator.client import ClientApi
    from tests._chat_turn_harness import TURN_ID

    step_id = f"{TURN_ID}:0"
    sent = asyncio.Event()
    sends: list[bytes] = []
    listing = {
        "agents": [agent("agent-a").model_dump(mode="json")],
    }

    async def events_body():
        await sent.wait()
        data = {
            "session_id": "session-1",
            "step_id": step_id,
            "client_request_id": step_id,
            "state": "completed",
            "reason": None,
            "text": "do it",
            "reply": "done",
            "sent_at": "2030-01-01T12:00:00Z",
        }
        yield (f"id: 3\nevent: step_state\ndata: {json.dumps(data)}\n\n").encode()
        await asyncio.Event().wait()

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if path == "/api/v1/sessions":
            return httpx.Response(200, json={"session_id": "session-1"})
        if path == "/api/v1/agents/discovery":
            return httpx.Response(200, json=listing)
        if path == "/api/v1/sessions/messages":
            sends.append(request.content)
            if len(sends) == 1:
                return httpx.Response(503, json={"detail": {"code": "busy"}})
            sent.set()
            return httpx.Response(200, json={"step_id": step_id, "state": "working"})
        if path == "/api/v1/sessions/session-1/events":
            return httpx.Response(
                200,
                content=events_body(),
                headers={"content-type": "text/event-stream"},
            )
        raise AssertionError(path)

    wired = await wire([tool_events(task_call("c1")), final_events("done")])
    api = ClientApi(
        origin="http://127.0.0.1:9",
        api_prefix="/api/v1",
        token="tok_fixture",
        transport=httpx.MockTransport(handler),
        clock=wired.manual,
        sleep=wired.manual.sleep,
    )
    object.__setattr__(wired.deps, "client", api)
    runner = asyncio.create_task(wired.run())

    await until(lambda: len(sends) == 1)
    await wired.manual.parked(1)
    wired.manual.advance_to_next()
    await runner
    await api.aclose()

    stored = await wired.stored()
    assert stored.status == "completed"
    assert len(sends) == 2
    assert sends[0] == sends[1]
    assert json.loads(sends[0]) == stored.calls[0].send_body
