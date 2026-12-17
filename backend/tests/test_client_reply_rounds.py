"""The kernel's rounds: a re-ask after a reply is held again (plan 4.6).

Tests 7 (the round-1 hold), 8a (late rows change nothing), 8d (a stranded
round recovers) and 15 (a forced drive while the reply is in flight waits).
"""

from __future__ import annotations

import pytest

from execution.orchestrator.a2a_runtime.ingress import _to_tool_observation
from tests._orchestrator_helpers import NeverCancelled
from tests._reply_harness import (
    Flow,
    completed_receipt,
    interaction_observation,
    question_receipt,
    question_spec,
)


async def _reply_and_re_ask(flow: Flow, reply_id: str, observation_id: str) -> str:
    """Commit a reply whose synchronous response asks the same question."""
    commit = await flow.commit(reply_id, f"reply {reply_id}")
    assert commit.outcome == "committed", commit
    command_id = commit.binding.command_id
    flow.agent.continuations.append(
        question_receipt(
            question_spec(), observation_id=observation_id, cursor=command_id
        )
    )
    call = await flow.call()
    assert (
        await flow.continuation.recover_call(call_record_id=call.call_record_id)
        == "input_required"
    )
    return command_id


def _held(flow: Flow) -> list[dict]:
    return [
        record["payload_public"]
        for record in flow.of_kind("client_question")
        if record["payload_public"]["action"] == "held"
    ]


@pytest.mark.asyncio
async def test_an_identical_re_ask_after_a_reply_is_held_at_round_one():
    flow = await Flow.start()
    await _reply_and_re_ask(flow, "r-1", "re-ask-1")

    await flow.observations_phase()

    entry = await flow.entry()
    assert entry.client_question_round == 1
    assert entry.held_interaction_id == "interaction-1"
    run = await flow.run()
    assert run.status == "waiting_external"
    hold_ids = [
        command
        for command in run.processed_command_ids
        if command.startswith("passthrough-hold:")
    ]
    assert hold_ids == [
        f"passthrough-hold:{entry.call_id}:interaction-1",
        f"passthrough-hold:{entry.call_id}:interaction-1:1",
    ]
    held = _held(flow)
    assert [record["round"] for record in held] == [0, 1]
    assert all(record["client_request_id"] == flow.client_request_id for record in held)
    assert flow.of_kind("hitl_request") == []

    # The gate opens for the new round: a second reply commits.
    second = await flow.commit("r-2", "Rome, then.")
    assert second.outcome == "committed"
    assert second.binding.round == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cursor", [None, "reply"], ids=["first-ask", "round-0"])
async def test_a_late_row_of_x_never_reaches_the_kernel_while_parked_on_y(cursor):
    flow = await Flow.start()
    # A cycle took the first park's row before the client replied.
    await flow.observations_phase()
    commit = await flow.commit()
    command_id = commit.binding.command_id
    flow.agent.continuations.append(
        question_receipt(
            question_spec("interaction-2", prompt="Which date?"),
            observation_id="ask-y",
            cursor=command_id,
        )
    )
    call = await flow.call()
    await flow.continuation.recover_call(call_record_id=call.call_record_id)
    await flow.observations_phase()
    await flow.drive()
    entry = await flow.entry()
    assert (entry.held_interaction_id, entry.client_question_round) == (
        "interaction-2",
        1,
    )
    records = len(flow.records)

    # A row of X arrives late through the ingress.
    await flow.ingress.record(
        interaction_observation(
            question_spec(),
            observation_id="late-x",
            cursor=command_id if cursor else None,
        )
    )
    await flow.observations_phase()
    await flow.drive()

    entry = await flow.entry()
    assert "late-x" not in entry.processed_observation_ids
    assert (entry.held_interaction_id, entry.client_question_round) == (
        "interaction-2",
        1,
    )
    call = await flow.call()
    assert call.pending_interaction_id == "interaction-2"
    assert (await flow.run()).status == "waiting_external"
    assert len(flow.records) == records
    # X was superseded by Y's park: the row is evidence only, completed on
    # its first pass with no retry, and no failure row is written (#332, Q10).
    row = await flow.ingress.inbox.load("late-x")
    assert row.attempt_count == 1
    assert row.state == "completed"
    assert await flow.ingress.inbox.load("question-repeated-late-x") is None


@pytest.mark.asyncio
async def test_late_rows_of_earlier_rounds_change_nothing():
    flow = await Flow.start()
    await _reply_and_re_ask(flow, "r-1", "re-ask-1")
    await flow.observations_phase()
    await _reply_and_re_ask(flow, "r-2", "re-ask-2")
    await flow.observations_phase()
    entry = await flow.entry()
    assert entry.client_question_round == 2
    run = await flow.run()
    records = len(flow.records)

    # The round-1 row and the first ask's row, delivered again.
    call = await flow.call()
    late = []
    for observation_id in ("re-ask-1", "first-ask"):
        row = await flow.ingress.inbox.load(observation_id)
        late.append(
            _to_tool_observation(call, row.observation).model_copy(
                update={"observation_id": f"late-{observation_id}"}
            )
        )
    # A round-1 row of another question: the round alone keeps it out.
    other = late[0].outcome.model_copy(
        update={"interaction_id": "interaction-9", "interaction_fingerprint": "f9"}
    )
    late.append(
        late[0].model_copy(update={"observation_id": "late-other", "outcome": other})
    )
    for observation in late:
        await flow.kernel.observe_tool(
            flow.run_id, observation, signal=NeverCancelled(), lifecycle=None
        )

    after = await flow.run()
    entry = await flow.entry()
    assert after.status == "waiting_external"
    assert entry.client_question_round == 2
    assert entry.held_interaction_id == "interaction-1"
    assert {"late-re-ask-1", "late-first-ask", "late-other"} <= set(
        entry.processed_observation_ids
    )
    assert entry.interaction_id == "interaction-1"
    assert len(flow.records) == records
    assert after.state_version > run.state_version


@pytest.mark.asyncio
async def test_a_forced_drive_while_the_reply_is_in_flight_waits():
    flow = await Flow.start()
    commit = await flow.commit()
    assert commit.outcome == "committed"
    run = await flow.run()
    running = run.model_copy(
        update={"status": "running", "state_version": run.state_version + 1}
    )
    result = await flow.store.cas_mutate(
        running, expected_state_version=run.state_version, command_id="force-run"
    )
    assert result.outcome in {"accepted", "replayed"}

    await flow.drive()

    run = await flow.run()
    assert run.status == "waiting_external"
    # The held entry waits; no surface entry is opened.
    assert len(run.tool_batches) == 1
    entry = await flow.entry()
    assert entry.held_interaction_id == "interaction-1"
    assert any(
        command.startswith(f"passthrough-wait-call:{entry.call_id}:interaction-1:")
        for command in run.processed_command_ids
    )
    assert flow.of_kind("hitl_request") == []
    assert [r["payload_public"]["action"] for r in flow.of_kind("client_question")] == [
        "held"
    ]

    # The outcome later completes the Step.
    flow.agent.continuations.append(completed_receipt(cursor=commit.binding.command_id))
    call = await flow.call()
    assert (
        await flow.continuation.recover_call(call_record_id=call.call_record_id)
        == "completed"
    )
    await flow.observations_phase()
    assert (await flow.run()).status == "completed"


@pytest.mark.asyncio
async def test_a_stranded_round_is_held_after_run_recovery():
    flow = await Flow.start()
    await _reply_and_re_ask(flow, "r-1", "re-ask-1")
    hold = flow.kernel._passthrough_hold
    stopped = []

    async def stop_once(*args, **kwargs):
        if not stopped:
            stopped.append(True)
            raise RuntimeError("process stopped")
        return await hold(*args, **kwargs)

    flow.kernel._passthrough_hold = stop_once
    with pytest.raises(RuntimeError):
        await flow.observations_phase()
    assert stopped
    entry = await flow.entry()
    assert entry.client_question_round == 1
    assert "re-ask-1" in entry.processed_observation_ids
    assert [record["round"] for record in _held(flow)] == [0]

    await flow.drive()

    run = await flow.run()
    assert run.status == "waiting_external"
    entry = await flow.entry()
    assert entry.held_interaction_id == "interaction-1"
    assert [record["round"] for record in _held(flow)] == [0, 1]
