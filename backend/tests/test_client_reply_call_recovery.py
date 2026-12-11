"""General call recovery while a call holds a client reply's command.

Plan 4.6: the inspection carries the reply's cursor, a re-ask opens a round
only with proof, an untyped ask is not a completion, and the wait ceiling
counts from the reply (tests 9, 9c, 16, 20).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from execution.orchestrator.a2a_runtime.errors import AmbiguousRemoteEffectError
from execution.orchestrator.a2a_runtime.models import (
    A2ADispatchReceipt,
    NormalizedA2AObservation,
)
from execution.orchestrator.a2a_runtime.recovery import dispatch_command
from tests._reply_harness import (
    Flow,
    accepted_receipt,
    completed_receipt,
    question_receipt,
    question_spec,
)


async def _set_call(flow: Flow, **updates):
    call = await flow.call()
    changed = call.model_copy(
        update={**updates, "state_version": call.state_version + 1}
    )
    assert (
        await flow.ledger.cas(changed, expected_state_version=call.state_version)
        == "accepted"
    )
    return changed


async def _acknowledged(flow: Flow) -> str:
    """Commit a reply that the Agent accepted: the call is ``working``."""
    commit = await flow.commit()
    assert commit.outcome == "committed"
    flow.agent.continuations.append(accepted_receipt())
    call = await flow.call()
    assert (
        await flow.continuation.recover_call(call_record_id=call.call_record_id)
        == "working"
    )
    assert (await flow.call()).client_replies[0].acknowledged_at is not None
    return commit.binding.command_id


def _untyped_receipt(cursor: str) -> A2ADispatchReceipt:
    return A2ADispatchReceipt(
        outcome="interaction",
        task_id="task-1",
        context_id="context-1",
        interaction_observation=NormalizedA2AObservation(
            observation_id="untyped",
            source_kind="inspection",
            source_identity="inspection:untyped",
            binding_scope="endpoint",
            event_kind="input_required",
            observed_at=datetime.now(UTC),
            task_id="task-1",
            context_id="context-1",
            cursor=cursor,
        ),
    )


@pytest.mark.asyncio
async def test_the_inspection_command_carries_a_held_reply_cursor_only():
    flow = await Flow.start()
    assert dispatch_command(await flow.call()).observation_cursor is None

    commit = await flow.commit()

    command = dispatch_command(await flow.call())
    assert command.observation_cursor == commit.binding.command_id


@pytest.mark.asyncio
async def test_call_recovery_finds_the_result_of_an_acknowledged_reply():
    flow = await Flow.start()
    command_id = await _acknowledged(flow)
    flow.agent.inspections.append(completed_receipt(cursor=command_id))

    await flow.recover_one_call()

    assert (await flow.call()).state == "completed"
    assert flow.agent.inspected[-1].observation_cursor == command_id
    assert len(flow.agent.messages) == 1


@pytest.mark.asyncio
async def test_call_recovery_parks_a_re_ask_after_a_failed_poll():
    flow = await Flow.start()
    command_id = await _acknowledged(flow)

    flow.agent.inspections.append(AmbiguousRemoteEffectError("poll failed"))
    await flow.recover_one_call()
    call = await flow.call()
    assert call.state == "working"
    assert call.continuation_command is not None

    flow.agent.inspections.append(
        question_receipt(question_spec(), observation_id="re-ask", cursor=command_id)
    )
    await flow.recover_one_call()

    call = await flow.call()
    assert call.state == "input_required"
    assert call.pending_interaction_id == "interaction-1"
    assert call.continuation_command is None
    row = await flow.ingress.inbox.load("re-ask")
    assert row is not None
    assert row.observation.cursor == command_id


@pytest.mark.asyncio
async def test_a_probe_that_fails_leaves_the_re_ask_to_call_recovery():
    flow = await Flow.start()
    command_id = await _acknowledged(flow)

    # A follow-up probe goes through the coordinator and fails its poll.
    flow.agent.inspections.append(AmbiguousRemoteEffectError("poll failed"))
    call = await _set_call(flow, next_attempt_at=None)
    assert (
        await flow.continuation.recover_call(call_record_id=call.call_record_id)
        == "working"
    )
    call = await flow.call()
    assert call.continuation_state == "delivery_uncertain"
    # The continuation phase skips such a call.
    assert await flow.continuation_phase() == 0

    flow.agent.inspections.append(
        question_receipt(question_spec(), observation_id="re-ask", cursor=command_id)
    )
    await flow.recover_one_call()

    call = await flow.call()
    assert call.state == "input_required"
    assert call.pending_interaction_id == "interaction-1"


@pytest.mark.asyncio
async def test_call_recovery_records_no_re_ask_without_proof():
    flow = await Flow.start()
    commit = await flow.commit()
    command_id = commit.binding.command_id
    # Forced: a working call whose reply was never acknowledged.
    await _set_call(flow, state="working", continuation_state="accepted")
    flow.agent.inspections.append(
        question_receipt(question_spec(), observation_id="re-ask", cursor=command_id)
    )

    await flow.recover_one_call()

    assert await flow.ingress.inbox.load("re-ask") is None
    call = await flow.call()
    assert call.state == "working"
    assert call.continuation_command is not None
    assert call.claim_owner is None


@pytest.mark.asyncio
async def test_an_untyped_ask_found_by_call_recovery_fails_the_step():
    flow = await Flow.start()
    command_id = await _acknowledged(flow)
    flow.agent.inspections.append(_untyped_receipt(command_id))

    await flow.recover_one_call()

    call = await flow.call()
    assert call.state == "working"
    assert call.continuation_command is not None
    assert await flow.ingress.inbox.load("untyped") is not None

    await flow.observations_phase()

    call = await flow.call()
    assert call.state == "failed"
    assert call.error_code == "invalid_interaction_metadata"
    entry = await flow.entry()
    result = entry.buffered_terminal_result or entry.result
    texts = [getattr(part, "text", "") for part in getattr(result, "content", [])]
    assert "The Agent requested additional input." not in texts


@pytest.mark.asyncio
async def test_the_wait_ceiling_counts_from_the_reply():
    flow = await Flow.start()
    call = await flow.call()
    # The question was held for eight days; the Run's deadline has passed.
    await _set_call(
        flow,
        accepted_at=datetime.now(UTC) - timedelta(days=8),
        dispatch_snapshot=call.dispatch_snapshot.model_copy(
            update={"deadline_at": datetime.now(UTC) - timedelta(days=7)}
        ),
    )
    await _acknowledged(flow)
    committed_at = (await flow.call()).client_replies[0].committed_at

    flow.agent.inspections.append(accepted_receipt())
    await flow.recover_one_call()
    call = await flow.call()
    assert call.state == "working"
    assert call.error_code is None

    due = await _set_call(
        flow, claim_owner=None, claim_expires_at=None, next_attempt_at=None
    )
    await flow.call_recovery.recover_call(due, now=committed_at + timedelta(hours=169))
    call = await flow.call()
    assert call.state == "expired"
    assert call.error_code == "call_deadline_exceeded"
