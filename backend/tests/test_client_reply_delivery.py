"""Delivering a committed reply: the proof on its binding, and the guards.

Plan R3 (``acknowledged_at``), R15 (an earlier answer on a re-parked call),
the untyped guard for a reply command and ``_resume`` (test 20).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from common.dto.hitl import HITLQuestionAnswer
from execution.orchestrator.a2a_runtime.errors import (
    AgentCardContractError,
    AmbiguousRemoteEffectError,
)
from execution.orchestrator.a2a_runtime.models import (
    A2AClientReplyBinding,
    A2ADispatchReceipt,
    DurableHITLAnswerRecord,
    NormalizedA2AObservation,
)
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


async def _due(flow: Flow) -> None:
    """Release any claim and make the call due now."""
    await _set_call(
        flow,
        claim_owner=None,
        claim_expires_at=None,
        next_attempt_at=datetime.now(UTC) - timedelta(seconds=1),
    )


async def _committed(flow: Flow) -> str:
    commit = await flow.commit()
    assert commit.outcome == "committed"
    return commit.binding.command_id


async def _deliver(flow: Flow) -> str:
    call = await flow.call()
    return await flow.continuation.recover_call(call_record_id=call.call_record_id)


async def _binding(flow: Flow) -> A2AClientReplyBinding:
    call = await flow.call()
    assert len(call.client_replies) == 1
    return call.client_replies[0]


def _untyped_receipt(cursor: str) -> A2ADispatchReceipt:
    return A2ADispatchReceipt(
        outcome="interaction",
        task_id="task-1",
        context_id="context-1",
        interaction_observation=NormalizedA2AObservation(
            observation_id="untyped",
            source_kind="direct",
            source_identity="direct:untyped",
            binding_scope="endpoint",
            event_kind="input_required",
            observed_at=datetime.now(UTC),
            task_id="task-1",
            context_id="context-1",
            cursor=cursor,
        ),
    )


def _artifact_receipt(cursor: str) -> A2ADispatchReceipt:
    receipt = completed_receipt(observation_id="with-refs", cursor=cursor)
    observation = receipt.terminal_observation.model_copy(
        update={"artifact_refs": ["artifact-1"]}
    )
    return receipt.model_copy(update={"terminal_observation": observation})


# -- Proof on a synchronous receipt (test 9b) --------------------------------


@pytest.mark.asyncio
async def test_a_synchronous_result_acknowledges_the_reply_and_ends_the_call():
    flow = await Flow.start()
    command_id = await _committed(flow)
    flow.agent.continuations.append(completed_receipt(cursor=command_id))

    assert await _deliver(flow) == "completed"

    binding = await _binding(flow)
    assert binding.acknowledged_at is not None
    call = await flow.call()
    assert call.continuation_command.reply_text is None
    assert len(flow.agent.messages) == 1


@pytest.mark.asyncio
async def test_a_synchronous_new_question_acknowledges_the_reply():
    flow = await Flow.start()
    command_id = await _committed(flow)
    flow.agent.continuations.append(
        question_receipt(
            question_spec("interaction-2", prompt="Which date?"),
            observation_id="second-ask",
            cursor=command_id,
        )
    )

    assert await _deliver(flow) == "input_required"

    call = await flow.call()
    assert call.pending_interaction_id == "interaction-2"
    assert call.continuation_command is None
    assert (await _binding(flow)).acknowledged_at is not None


@pytest.mark.asyncio
async def test_a_synchronous_re_ask_parks_again_and_acknowledges_the_reply():
    flow = await Flow.start()
    command_id = await _committed(flow)
    flow.agent.continuations.append(
        question_receipt(question_spec(), observation_id="re-ask", cursor=command_id)
    )

    assert await _deliver(flow) == "input_required"

    call = await flow.call()
    assert call.pending_interaction_id == "interaction-1"
    assert call.continuation_command is None
    assert (await _binding(flow)).acknowledged_at is not None
    assert await flow.ingress.inbox.load("re-ask") is not None


@pytest.mark.asyncio
async def test_a_synchronous_accepted_acknowledges_the_reply():
    flow = await Flow.start()
    await _committed(flow)
    flow.agent.continuations.append(accepted_receipt())

    assert await _deliver(flow) == "working"

    call = await flow.call()
    assert call.continuation_state == "accepted"
    assert (await _binding(flow)).acknowledged_at is not None


@pytest.mark.asyncio
async def test_a_synchronous_result_with_artifact_refs_acknowledges_the_reply():
    flow = await Flow.start()
    command_id = await _committed(flow)
    flow.agent.continuations.append(_artifact_receipt(command_id))

    assert await _deliver(flow) == "delivery_uncertain"

    assert (await _binding(flow)).acknowledged_at is not None


@pytest.mark.asyncio
async def test_an_untyped_ask_during_a_reply_stays_uncertain_and_records_nothing():
    flow = await Flow.start()
    command_id = await _committed(flow)
    flow.agent.continuations.append(_untyped_receipt(command_id))

    assert await _deliver(flow) == "delivery_uncertain"

    call = await flow.call()
    assert call.state == "delivery_uncertain"
    assert call.continuation_command is not None
    assert call.terminal_result is None
    assert await flow.ingress.inbox.load("untyped") is None
    assert (await _binding(flow)).acknowledged_at is not None


@pytest.mark.asyncio
async def test_a_send_without_a_usable_receipt_proves_nothing():
    flow = await Flow.start()
    await _committed(flow)
    flow.agent.continuations.append(
        A2ADispatchReceipt(outcome="delivery_uncertain", task_id="task-1")
    )

    assert await _deliver(flow) == "delivery_uncertain"

    assert (await _binding(flow)).acknowledged_at is None


# -- Proof on an inspection (tests 9b, 10) ----------------------------------


@pytest.mark.asyncio
async def test_an_inspection_after_an_ambiguous_send_needs_accepted_for_a_round():
    flow = await Flow.start()
    command_id = await _committed(flow)
    flow.agent.continuations.append(AmbiguousRemoteEffectError("timed out"))
    assert await _deliver(flow) == "delivery_uncertain"
    assert (await _binding(flow)).acknowledged_at is None

    # The same question in an inspection before any acknowledgement is a
    # stale snapshot: nothing is recorded and the call stays uncertain.
    flow.agent.inspections.append(
        question_receipt(question_spec(), observation_id="stale", cursor=command_id)
    )
    await _due(flow)
    assert await _deliver(flow) == "delivery_uncertain"
    call = await flow.call()
    assert call.continuation_command is not None
    assert call.continuation_command.reply_id == "r-1"
    assert await flow.ingress.inbox.load("stale") is None
    assert (await _binding(flow)).acknowledged_at is None

    # The task left the question: the Agent has the reply.
    flow.agent.inspections.append(accepted_receipt())
    await _due(flow)
    assert await _deliver(flow) == "working"
    acknowledged = (await _binding(flow)).acknowledged_at
    assert acknowledged is not None

    # Now the same question is a new round, and parks.
    flow.agent.inspections.append(
        question_receipt(question_spec(), observation_id="re-ask", cursor=command_id)
    )
    await _due(flow)
    assert await _deliver(flow) == "input_required"
    call = await flow.call()
    assert call.pending_interaction_id == "interaction-1"
    assert call.continuation_command is None
    # Set once; every later CAS keeps it.
    assert call.client_replies[0].acknowledged_at == acknowledged
    assert len(flow.agent.messages) == 1


@pytest.mark.asyncio
async def test_failed_inspections_prove_nothing_and_expire_the_call():
    flow = await Flow.start()
    await _committed(flow)
    flow.agent.continuations.append(AmbiguousRemoteEffectError("timed out"))
    assert await _deliver(flow) == "delivery_uncertain"

    for _ in range(2):
        flow.agent.inspections.append(AmbiguousRemoteEffectError("timed out"))
        await _due(flow)
        assert await _deliver(flow) == "delivery_uncertain"
        assert (await _binding(flow)).acknowledged_at is None

    await _due(flow)
    assert await _deliver(flow) == "expired"
    assert len(flow.agent.inspected) == 2
    call = await flow.call()
    assert call.client_replies[0].acknowledged_at is None
    assert call.continuation_command.reply_text is None
    assert len(flow.agent.messages) == 1
    # The Step fails through the expiry's row.
    await flow.observations_phase()
    await flow.drive()
    assert (await flow.run()).status == "failed"


@pytest.mark.asyncio
async def test_an_inspection_showing_a_new_question_parks_without_proof():
    flow = await Flow.start()
    command_id = await _committed(flow)
    flow.agent.continuations.append(AmbiguousRemoteEffectError("timed out"))
    assert await _deliver(flow) == "delivery_uncertain"

    flow.agent.inspections.append(
        question_receipt(
            question_spec("interaction-2", prompt="Which date?"),
            observation_id="second-ask",
            cursor=command_id,
        )
    )
    await _due(flow)
    assert await _deliver(flow) == "input_required"

    call = await flow.call()
    assert call.pending_interaction_id == "interaction-2"
    assert (await _binding(flow)).acknowledged_at is None


@pytest.mark.asyncio
async def test_acknowledged_at_survives_the_terminal_cas():
    flow = await Flow.start()
    command_id = await _committed(flow)
    flow.agent.continuations.append(accepted_receipt())
    assert await _deliver(flow) == "working"
    acknowledged = (await _binding(flow)).acknowledged_at

    flow.agent.inspections.append(completed_receipt(cursor=command_id))
    await _due(flow)
    assert await _deliver(flow) == "completed"

    assert (await _binding(flow)).acknowledged_at == acknowledged


# -- A finished failure (test 11a) ------------------------------------------


@pytest.mark.asyncio
async def test_a_recorded_failure_row_finishes_without_inspection_or_proof():
    flow = await Flow.start()
    await _committed(flow)
    flow.agent.continuations.append(AgentCardContractError("card gone"))
    finish = flow.continuation._finish_continuation_failure
    killed = []

    async def kill_once(*args, **kwargs):
        if not killed:
            killed.append(True)
            raise RuntimeError("process stopped")
        return await finish(*args, **kwargs)

    flow.continuation._finish_continuation_failure = kill_once
    with pytest.raises(RuntimeError):
        await _deliver(flow)
    assert (await flow.call()).continuation_state == "dispatching"

    await _due(flow)
    assert await _deliver(flow) == "failed"

    call = await flow.call()
    assert call.error_code == "agent_card_contract_error"
    assert flow.agent.inspected == []
    assert len(flow.agent.messages) == 1
    assert call.client_replies[0].acknowledged_at is None
    assert call.continuation_command.reply_text is None


# -- An answer request never drives a reply (test 20) ------------------------


@pytest.mark.asyncio
async def test_an_answer_request_does_not_deliver_a_reply_command():
    flow = await Flow.start()
    await _committed(flow)
    route = flow.hitl._interactions["interaction-1"][1]

    with pytest.raises(ValueError):
        await flow.continuation.resume(
            call_record_id=(await flow.call()).call_record_id,
            interaction_id="interaction-1",
            interaction_revision=1,
            route_fingerprint=route.fingerprint,
            answers=[_text_answer()],
            authenticated_answerer_id="user-1",
        )

    assert flow.agent.messages == []
    call = await flow.call()
    assert call.state == "resuming"
    assert call.continuation_state == "pending"


# -- An earlier answer on a re-parked call (R15, test 8f unit) ---------------


def _text_answer() -> HITLQuestionAnswer:
    return HITLQuestionAnswer.model_validate(
        {"question_id": "q1", "answer": {"kind": "text", "text": "Rome"}}
    )


async def _store_answer(flow: Flow, *, applied_at: datetime) -> None:
    route = flow.hitl._interactions["interaction-1"][1]
    answer = _text_answer()
    record = DurableHITLAnswerRecord(
        interaction_id="interaction-1",
        interaction_revision=1,
        route_fingerprint=route.fingerprint,
        authenticated_answerer_id="user-1",
        answer_digest="digest-of-rome",
        answers=[answer],
        verified_auth_reference_digests=[],
        verified_auth_references=[],
        applied_at=applied_at,
    )
    flow.hitl._answer_records[("interaction-1", 1)] = record


def _old_binding(call) -> A2AClientReplyBinding:
    return A2AClientReplyBinding(
        reply_id="r-0",
        command_id="continuation-reply-old",
        interaction_id="interaction-0",
        interaction_fingerprint="fingerprint-0",
        round=0,
        text_digest="digest",
        summary="earlier reply",
        committed_at=datetime.now(UTC) - timedelta(hours=1),
        acknowledged_at=datetime.now(UTC) - timedelta(hours=1),
    )


async def _reconcile(flow: Flow) -> str:
    call = await flow.call()
    return await flow.continuation.reconcile_answer(call_record_id=call.call_record_id)


@pytest.mark.asyncio
async def test_an_answer_older_than_the_park_is_not_sent_on_a_replied_call():
    flow = await Flow.start()
    parked_at = datetime.now(UTC)
    await _store_answer(flow, applied_at=parked_at - timedelta(seconds=1))
    call = await flow.call()
    await _set_call(flow, parked_at=parked_at, client_replies=[_old_binding(call)])

    assert await _reconcile(flow) == "input_required"

    assert flow.agent.messages == []
    call = await flow.call()
    assert call.continuation_command is None
    assert call.answer_applied is None


@pytest.mark.asyncio
async def test_an_answer_at_the_park_is_sent_on_a_replied_call():
    flow = await Flow.start()
    parked_at = datetime.now(UTC)
    await _store_answer(flow, applied_at=parked_at)
    call = await flow.call()
    await _set_call(flow, parked_at=parked_at, client_replies=[_old_binding(call)])
    flow.agent.continuations.append(completed_receipt())

    await _reconcile(flow)

    assert len(flow.agent.messages) == 1
    assert flow.agent.messages[0].reply_id is None


@pytest.mark.asyncio
async def test_an_older_answer_is_still_sent_on_a_call_with_no_reply():
    flow = await Flow.start()
    parked_at = datetime.now(UTC)
    await _store_answer(flow, applied_at=parked_at - timedelta(seconds=1))
    await _set_call(flow, parked_at=parked_at)
    flow.agent.continuations.append(completed_receipt())

    await _reconcile(flow)

    assert len(flow.agent.messages) == 1
