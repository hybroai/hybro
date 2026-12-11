"""The ingress while a call holds a client reply's command (plan 4.6).

Test 8b (the guard against rows without the reply's cursor), and the round
and answers that ``_to_tool_observation`` builds (tests 3, 7).
"""

from __future__ import annotations

import pytest

from execution.orchestrator.a2a_runtime.ingress import _to_tool_observation
from tests._reply_harness import (
    Flow,
    completed_receipt,
    interaction_observation,
    question_receipt,
    question_spec,
)


async def _hold_round(flow: Flow, round_: int) -> None:
    """Hold the entry at ``round_``, as the kernel does once it takes the row."""
    run = await flow.run()
    batches = list(run.tool_batches)
    entries = list(batches[0].entries)
    entries[0] = entries[0].model_copy(update={"client_question_round": round_})
    batches[0] = batches[0].model_copy(update={"entries": entries})
    changed = run.model_copy(
        update={"tool_batches": batches, "state_version": run.state_version + 1}
    )
    result = await flow.store.cas_mutate(
        changed,
        expected_state_version=run.state_version,
        command_id=f"test-round-{run.state_version}",
    )
    assert result.outcome in {"accepted", "replayed"}


async def _deliver(flow: Flow) -> str:
    call = await flow.call()
    return await flow.continuation.recover_call(call_record_id=call.call_record_id)


@pytest.mark.parametrize(
    "spec",
    [question_spec(), question_spec("interaction-2", prompt="Which date?")],
    ids=["held-question", "another-question"],
)
@pytest.mark.asyncio
async def test_a_row_without_the_reply_cursor_is_evidence_while_the_reply_waits(
    spec,
):
    flow = await Flow.start()
    commit = await flow.commit()
    command_id = commit.binding.command_id
    # Recorded before the reply, never applied (a crash between the inbox
    # record and the park).
    await flow.ingress.record(
        interaction_observation(spec, observation_id="unapplied-row")
    )

    await flow.observations_phase()

    row = await flow.ingress.inbox.load("unapplied-row")
    assert row.state == "completed"
    call = await flow.call()
    assert call.state == "resuming"
    assert call.continuation_command.command_id == command_id
    assert "unapplied-row" not in call.recent_observation_ids

    flow.agent.continuations.append(completed_receipt(cursor=command_id))
    assert await _deliver(flow) == "completed"
    assert len(flow.agent.messages) == 1


@pytest.mark.asyncio
async def test_a_re_ask_with_the_reply_cursor_carries_the_next_round():
    flow = await Flow.start()
    command_id = (await flow.commit()).binding.command_id
    flow.agent.continuations.append(
        question_receipt(question_spec(), observation_id="re-ask", cursor=command_id)
    )
    assert await _deliver(flow) == "input_required"
    call = await flow.call()
    row = await flow.ingress.inbox.load("re-ask")

    observation = _to_tool_observation(call, row.observation)

    assert observation.outcome.reply_round == 1
    assert observation.outcome.observation_cursor == command_id
    assert observation.interaction_answers is None


@pytest.mark.asyncio
async def test_a_row_without_a_cursor_carries_no_round():
    flow = await Flow.start()
    call = await flow.call()
    row = await flow.ingress.inbox.load("first-ask")
    assert row is not None

    observation = _to_tool_observation(call, row.observation)

    assert observation.outcome.reply_round is None


@pytest.mark.asyncio
async def test_the_second_reply_s_re_ask_is_round_two():
    flow = await Flow.start()
    first = (await flow.commit()).binding.command_id
    flow.agent.continuations.append(
        question_receipt(question_spec(), observation_id="re-ask-1", cursor=first)
    )
    assert await _deliver(flow) == "input_required"
    await _hold_round(flow, 1)
    second = (await flow.commit("r-2", "Rome, then.")).binding.command_id
    flow.agent.continuations.append(
        question_receipt(question_spec(), observation_id="re-ask-2", cursor=second)
    )
    assert await _deliver(flow) == "input_required"
    call = await flow.call()

    late = _to_tool_observation(
        call, (await flow.ingress.inbox.load("re-ask-1")).observation
    )
    current = _to_tool_observation(
        call, (await flow.ingress.inbox.load("re-ask-2")).observation
    )

    assert late.outcome.reply_round == 1
    assert current.outcome.reply_round == 2


@pytest.mark.asyncio
async def test_a_reply_result_builds_no_interaction_answers():
    flow = await Flow.start()
    command_id = (await flow.commit()).binding.command_id
    flow.agent.continuations.append(completed_receipt(cursor=command_id))
    assert await _deliver(flow) == "completed"
    call = await flow.call()
    assert call.continuation_command is not None
    row = await flow.ingress.inbox.load("result")

    observation = _to_tool_observation(call, row.observation)

    assert observation.interaction_answers is None
