"""A Step that was ending when its process died, read back through the Room."""

from __future__ import annotations

import logging
from datetime import timedelta

import pytest

from execution.orchestrator.models import (
    PendingTermination,
    TextPart,
    ToolObservation,
    ToolResult,
)
from tests._orchestrator_helpers import NOW, NeverCancelled
from tests._room_log import ProcessDied, RoomLog
from tests.test_orchestrator_passthrough import (
    AGENT,
    AgentRuntime,
    answer,
    make_passthrough_kernel,
    question,
    waiting,
)

SIGNAL = NeverCancelled()


async def passthrough():
    room = RoomLog()
    runtime = AgentRuntime()
    kernel, store, _, _history, run_id = await make_passthrough_kernel(runtime=runtime)
    kernel.canonical_event_reader = room.read
    await room.lifecycle("run_started", store.runs[run_id], {"mode": "passthrough"})
    return kernel, store, runtime, room, run_id


async def observe(kernel, room, run_id, observation):
    return await kernel.observe_tool(
        run_id, observation, signal=SIGNAL, lifecycle=room.lifecycle
    )


async def start(kernel, room, run_id):
    return await kernel.run(run_id, signal=SIGNAL, lifecycle=room.lifecycle)


def agent_result(run, text="done") -> ToolObservation:
    """The late result of a Step's one call."""
    (entry,) = run.tool_batches[0].entries
    return ToolObservation(
        observation_id=f"agent-result:{text}",
        invocation_id=entry.invocation.invocation_id,
        outcome=ToolResult(
            call_id=entry.call_id,
            tool_name=entry.tool_name,
            status="completed",
            content=[TextPart(text=text)],
            artifact_refs=[],
        ),
        observed_at=NOW,
    )


async def settled_turn(room, run):
    await room.settle(run)
    return await room.snapshot_turn(run)


async def _stop(store, run):
    requested = await store.request_cancellation(
        run.run_id,
        expected_state_version=run.state_version,
        command_id="stop-1",
        cause="user_requested",
        requested_at=NOW + timedelta(seconds=1),
    )
    assert requested.outcome == "accepted"


async def test_the_room_log_reads_a_steps_ordinary_call_back():
    kernel, _store, runtime, room, run_id = await passthrough()
    runtime.answers[AGENT] = [answer("Done.")]

    result = await start(kernel, room, run_id)

    assert result.outcome == "final_answer"
    turn = await settled_turn(room, result.run)
    assert turn["state"] == "completed"
    assert turn["final_committed"]


async def step_dead_while_failing(dies_at):
    """A Step whose acceptance failed; the process died at ``dies_at``."""
    kernel, store, runtime, room, run_id = await passthrough()
    runtime.fail_accept_for = {AGENT}
    checkpoint = kernel._checkpoint
    cas_mutate = store.cas_mutate

    async def die_in_checkpoint(run, *, updates, command_id, **kwargs):
        if command_id.startswith(dies_at):
            raise ProcessDied
        return await checkpoint(run, updates=updates, command_id=command_id, **kwargs)

    async def die_in_store(run, *, expected_state_version, command_id):
        if command_id.startswith(dies_at):
            raise ProcessDied
        return await cas_mutate(
            run, expected_state_version=expected_state_version, command_id=command_id
        )

    kernel._checkpoint = die_in_checkpoint
    store.cas_mutate = die_in_store
    with pytest.raises(ProcessDied):
        await start(kernel, room, run_id)
    kernel._checkpoint = checkpoint
    store.cas_mutate = cas_mutate
    return kernel, store, runtime, room, run_id


@pytest.mark.parametrize(
    "dies_at", ["complete-tool-batch:", "public-close-attempt:", "terminate:"]
)
async def test_a_restart_of_a_failing_step_still_fails_it(dies_at):
    kernel, _store, runtime, room, run_id = await step_dead_while_failing(dies_at)
    # The next accept would work: the restart must not call the Agent again.
    runtime.fail_accept_for = set()
    runtime.answers[AGENT] = [answer("Done.")]

    result = await start(kernel, room, run_id)

    assert result.outcome == "failed"
    assert result.run.status == "failed"
    assert result.run.terminal_reason == "tool_failure"
    assert runtime.accept_log == []
    assert runtime.execute_log == []
    turn = await settled_turn(room, result.run)
    assert turn["state"] == "failed"
    assert not [item for item in turn["activity"] if item["kind"] == "retry"]


async def test_recovery_of_a_failing_step_keeps_its_first_reason():
    # Recovery ends a Run whose driver died as "interrupted"; the stored
    # decision is older and wins.
    kernel, _store, _runtime, room, run_id = await step_dead_while_failing(
        "public-close-attempt:"
    )

    result = await kernel.terminalize(
        run_id, status="failed", reason="interrupted", lifecycle=room.lifecycle
    )

    assert result.run.status == "failed"
    assert result.run.terminal_reason == "tool_failure"


async def test_a_stop_of_a_failing_step_cancels_it():
    kernel, store, _runtime, room, run_id = await step_dead_while_failing(
        "public-close-attempt:"
    )
    run = await store.load(run_id)
    assert run.pending_termination is not None
    await _stop(store, run)

    result = await kernel.terminalize(
        run_id,
        status="canceled",
        reason="user_requested",
        cancellation_cause="user_requested",
        lifecycle=room.lifecycle,
    )

    assert result.run.status == "canceled"
    assert result.run.cancellation_cause == "user_requested"
    assert (await settled_turn(room, result.run))["state"] == "canceled"


async def test_a_late_result_of_a_failing_step_finishes_the_failure():
    kernel, _store, runtime, room, run_id = await passthrough()
    runtime.answers[AGENT] = [waiting()]
    parked = await start(kernel, room, run_id)
    assert parked.outcome == "waiting_external"
    # The Run decided to fail while it waited, and died before storing it.
    await kernel._checkpoint(
        parked.run,
        updates={
            "pending_termination": PendingTermination(
                status="failed", reason="tool_failure"
            )
        },
        command_id=f"terminate-intent:{run_id}",
    )

    # On its own this result would complete the Step.
    result = await observe(kernel, room, run_id, agent_result(parked.run))

    assert result.outcome == "failed"
    assert result.run.terminal_reason == "tool_failure"
    assert (await settled_turn(room, result.run))["state"] == "failed"


async def step_with_a_question():
    """A Step whose Agent asked its owner."""
    kernel, store, runtime, room, run_id = await passthrough()
    runtime.answers[AGENT] = [question()]
    asked = await start(kernel, room, run_id)
    assert asked.outcome == "awaiting_user"
    return kernel, store, runtime, room, run_id


async def test_a_restart_of_a_waiting_step_that_was_ending_ends_it():
    kernel, store, runtime, room, run_id = await step_with_a_question()
    checkpoint = kernel._checkpoint

    async def die_at_the_close(run, *, updates, command_id):
        if command_id.startswith("public-close-attempt:"):
            raise ProcessDied
        return await checkpoint(run, updates=updates, command_id=command_id)

    kernel._checkpoint = die_at_the_close
    with pytest.raises(ProcessDied):
        await kernel.terminalize(
            run_id,
            status="failed",
            reason="Human input request expired",
            lifecycle=room.lifecycle,
        )
    kernel._checkpoint = checkpoint

    # The Run still reads as waiting for the owner; it must not wait again.
    assert (await store.load(run_id)).status == "awaiting_user"
    result = await start(kernel, room, run_id)

    assert result.outcome == "failed"
    assert result.run.terminal_reason == "Human input request expired"
    assert len(runtime.execute_log) == 1
    assert (await settled_turn(room, result.run))["state"] == "failed"


async def test_a_waiting_steps_failed_question_closeout_is_logged_and_it_ends(caplog):
    kernel, _store, _runtime, room, run_id = await step_with_a_question()

    async def closeout(_run):
        raise RuntimeError("closeout secret-detail")

    kernel.run_question_closeout = closeout
    with caplog.at_level(logging.WARNING):
        ended = await kernel.terminalize(
            run_id, status="failed", reason="interrupted", lifecycle=room.lifecycle
        )

    assert ended.run.status == "failed"
    [record] = [
        r for r in caplog.records if r.getMessage() == "run_question_closeout_failed"
    ]
    assert record.run_id == run_id
    assert "secret-detail" not in caplog.text
