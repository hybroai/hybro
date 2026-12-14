"""#332 path B: the Agent asks again a question its call superseded.

A response that parks the call on Y abandons the prior interaction X as
``superseded_by_new_interaction``. A later ask of X with the same id and
spec could never be activated again, so today the Step hangs. Each site that
meets such an ask fails the call through a terminal inbox row instead
(``agent_question_repeated``), and the kernel gets the failure once.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from approval.exceptions import HITLDeliveryUncertainError
from execution.orchestrator.a2a_runtime import recovery as recovery_module
from execution.orchestrator.a2a_runtime.errors import (
    AmbiguousRemoteEffectError,
    RecoverableAdapterError,
)
from execution.orchestrator.a2a_runtime.ingress import ObservationIngressError
from tests._reply_harness import (
    Flow,
    accepted_receipt,
    interaction_observation,
    question_receipt,
    question_spec,
)

X = "interaction-1"
Y = "interaction-2"


def _asks(spec, observation_id: str):
    return lambda command: question_receipt(
        spec, observation_id=observation_id, cursor=command.command_id
    )


async def _settle(flow: Flow) -> None:
    await flow.observations_phase()
    await flow.drive()


async def _owner_answers(flow: Flow, interaction_id: str) -> None:
    await flow.router.route_hitl_answer(
        interaction_id=interaction_id,
        answers=[{"request_id": "q1", "user_input": "Rome"}],
        responder_id="user-1",
        conversation_id="room-1",
    )


async def _owner_only_y_parked() -> Flow:
    """Nothing held: X goes to the owner; the answer's response parks Y.

    Y's park abandons X as superseded.
    """
    flow = await Flow.start(kinds=("policy_decision",))
    flow.agent.continuations.append(
        question_receipt(question_spec(Y, prompt="Which date?"), observation_id="ask-y")
    )
    await _owner_answers(flow, X)
    await _settle(flow)
    call = await flow.call()
    assert call.pending_interaction_id == Y
    assert (await flow.hitl.abandonment(X)).reason == "superseded_by_new_interaction"
    return flow


async def _reply_y_parked() -> tuple[Flow, str]:
    """X held and replied; the reply's response parks Y, abandoning X."""
    flow = await Flow.start()
    flow.agent.continuations.append(
        _asks(question_spec(Y, prompt="Which date?"), "ask-y")
    )
    assert await flow.reply("r-x") == "replied"
    await _settle(flow)
    assert (await flow.entry()).held_interaction_id == Y
    assert (await flow.hitl.abandonment(X)).reason == "superseded_by_new_interaction"
    command_id = (await flow.call()).client_replies[0].command_id
    return flow, command_id


async def _due(flow: Flow) -> None:
    """The call is due now, with no claim, for a recovery pass."""
    await flow.set_call(
        next_attempt_at=datetime.now(UTC), claim_owner=None, claim_expires_at=None
    )


async def _fails(flow: Flow, *, sent: int, requests: int) -> None:
    call = await flow.call()
    assert call.state == "failed"
    assert call.error_code == "agent_question_repeated"
    await _settle(flow)
    run = await flow.run()
    assert run.status == "failed"
    entry = await flow.entry()
    assert entry.buffered_terminal_result.error_code == "agent_question_repeated"
    await flow.cycle()
    assert len(flow.agent.messages) == sent
    assert len(flow.of_kind("hitl_request")) == requests
    # No remote cancel for path B (Q9).
    assert flow.agent.canceled == []


# -- Test 9, the owner-only case -------------------------------------------------


@pytest.mark.asyncio
async def test_an_owner_only_re_ask_of_a_superseded_question_fails():
    flow = await _owner_only_y_parked()
    assert (await flow.run()).status == "awaiting_user"
    requests = len(flow.of_kind("hitl_request"))
    flow.agent.continuations.append(
        question_receipt(question_spec(), observation_id="re-ask-x")
    )

    await _owner_answers(flow, Y)

    await _fails(flow, sent=len(flow.agent.messages), requests=requests)


# -- Test 9b: call recovery's inspection -----------------------------------------


@pytest.mark.asyncio
async def test_call_recovery_s_inspection_of_a_superseded_re_ask_fails_the_call():
    flow, _ = await _reply_y_parked()
    flow.agent.continuations.append(accepted_receipt())
    assert await flow.reply("r-y", interaction_id=Y) == "replied"
    assert (await flow.call()).state == "working"
    command_id = (await flow.call()).client_replies[-1].command_id
    flow.agent.inspections.append(AmbiguousRemoteEffectError("poll failed"))
    await flow.recover_one_call()
    flow.agent.inspections.append(
        question_receipt(question_spec(), observation_id="re-ask-x", cursor=command_id)
    )
    requests = len(flow.of_kind("hitl_request"))

    assert await flow.recover_one_call() is True

    await _fails(flow, sent=len(flow.agent.messages), requests=requests)
    # The re-ask itself was never recorded.
    assert await flow.ingress.inbox.load("re-ask-x") is None


async def _call_recovery_sees_the_re_ask(flow: Flow) -> None:
    """Y replied, a poll failed: the next inspection returns X again."""
    flow.agent.continuations.append(accepted_receipt())
    assert await flow.reply("r-y", interaction_id=Y) == "replied"
    command_id = (await flow.call()).client_replies[-1].command_id
    flow.agent.inspections.append(AmbiguousRemoteEffectError("poll failed"))
    await flow.recover_one_call()
    flow.agent.inspections.append(
        question_receipt(question_spec(), observation_id="re-ask-x", cursor=command_id)
    )


@pytest.mark.asyncio
async def test_call_recovery_releases_the_call_when_its_failure_cas_has_no_winner(
    monkeypatch,
):
    flow, _ = await _reply_y_parked()
    await _call_recovery_sees_the_re_ask(flow)
    recovery = flow.call_recovery
    load_or_cas = recovery._cas_or_load_winner
    lost: list[bool] = []

    async def no_winner_once(candidate, *, expected_state_version):
        if candidate.state == "failed" and not lost:
            lost.append(True)
            return None, False
        return await load_or_cas(
            candidate, expected_state_version=expected_state_version
        )

    monkeypatch.setattr(recovery, "_cas_or_load_winner", no_winner_once)
    emitted: list[tuple[str, dict]] = []
    emit = recovery_module.logger.emit

    def recording(spec, /, **fields):
        emitted.append((spec.name, fields))
        return emit(spec, **fields)

    monkeypatch.setattr(recovery_module.logger, "emit", recording)

    assert await flow.recover_one_call() is True

    call = await flow.call()
    assert call.state == "working"
    assert call.claim_owner is None
    assert call.next_attempt_at is not None
    assert [
        fields for name, fields in emitted if name.endswith("failure_deferred")
    ] == [
        {
            "call_record_id": call.call_record_id,
            "error_type": "RecoverableCheckpointError",
        }
    ]
    # The next pass inspects again and fails the call.
    flow.agent.inspections.append(
        question_receipt(
            question_spec(),
            observation_id="re-ask-x-2",
            cursor=call.client_replies[-1].command_id,
        )
    )
    assert await flow.recover_one_call() is True
    assert (await flow.call()).error_code == "agent_question_repeated"


@pytest.mark.asyncio
async def test_call_recovery_writes_no_failure_once_the_room_epoch_is_gone(
    monkeypatch,
):
    flow, _ = await _reply_y_parked()
    await _call_recovery_sees_the_re_ask(flow)
    epochs = flow.call_recovery.room_epochs
    verify = epochs.verify_active

    async def gone_at_the_failure_fence(conversation_id, room_epoch):
        if await flow.ingress.inbox.load("question-repeated-re-ask-x") is not None:
            return False
        return await verify(conversation_id, room_epoch)

    monkeypatch.setattr(epochs, "verify_active", gone_at_the_failure_fence)

    assert await flow.recover_one_call() is False

    call = await flow.call()
    assert call.state == "working"
    synthetic = await flow.ingress.inbox.load("question-repeated-re-ask-x")
    assert synthetic.state == "pending"


# -- Test 9d: continuation recovery's inspection (Q8 (a)) ------------------------


@pytest.mark.asyncio
async def test_continuation_recovery_s_inspection_of_a_superseded_re_ask_fails():
    flow = await _owner_only_y_parked()
    flow.agent.continuations.append(accepted_receipt())
    await _owner_answers(flow, Y)
    call = await flow.call()
    assert call.state == "working"
    assert call.continuation_state == "accepted"
    await _due(flow)
    flow.agent.inspections.append(
        question_receipt(question_spec(), observation_id="re-ask-x")
    )
    requests = len(flow.of_kind("hitl_request"))
    sent = len(flow.agent.messages)

    await flow.continuation_phase()

    assert len(flow.agent.inspected) == 1
    await _fails(flow, sent=sent, requests=requests)


# -- Two failure rows for one re-ask ---------------------------------------------


@pytest.mark.asyncio
async def test_two_failure_rows_for_one_re_ask_settle_the_call_once(monkeypatch):
    """``_deliver``'s fence fails after its record; an inspection writes again.

    The second row is applied and marked; the first, drained later by the
    ingress, meets a call already terminal with the same digest.
    """
    flow = await _owner_only_y_parked()
    renew = flow.continuation._renew_and_verify
    failed_fences: list[int] = []

    async def fence_fails_once_after_the_record(call):
        row = await flow.ingress.inbox.load("question-repeated-re-ask-x")
        if row is not None and not failed_fences:
            failed_fences.append(call.state_version)
            return None
        return await renew(call)

    async def no_wake(*args, **kwargs):
        return None

    monkeypatch.setattr(
        flow.continuation, "_renew_and_verify", fence_fails_once_after_the_record
    )
    # The answer route's wake would drain the first row at once.
    monkeypatch.setattr(flow.router, "_wake_after_hitl_resume", no_wake)
    flow.agent.continuations.append(
        question_receipt(question_spec(), observation_id="re-ask-x")
    )
    with pytest.raises(HITLDeliveryUncertainError):
        await _owner_answers(flow, Y)
    assert len(failed_fences) == 1
    call = await flow.call()
    assert call.state == "resuming"
    first = await flow.ingress.inbox.load("question-repeated-re-ask-x")
    assert first.state == "pending"

    # Continuation recovery inspects the task and sees X under another id.
    await _due(flow)
    flow.agent.inspections.append(
        question_receipt(question_spec(), observation_id="inspect-x")
    )
    call = await flow.call()
    assert await flow.continuation.recover_call(call_record_id=call.call_record_id) in {
        "failed",
        "delivery_uncertain",
    }
    call = await flow.call()
    assert call.state == "failed"
    assert call.error_code == "agent_question_repeated"
    assert "question-repeated-inspect-x" in call.recent_observation_ids
    assert "question-repeated-re-ask-x" not in call.recent_observation_ids
    second = await flow.ingress.inbox.load("question-repeated-inspect-x")
    assert second.delivery_route == "executor"
    assert second.outcome_digest == call.terminal_result_digest
    # The first row got no executor mark.
    first = await flow.ingress.inbox.load("question-repeated-re-ask-x")
    assert (first.delivery_route, first.outcome_digest) == ("unresolved", None)

    for _ in range(4):
        await _settle(flow)
    run = await flow.run()
    assert run.status == "failed"
    first = await flow.ingress.inbox.load("question-repeated-re-ask-x")
    assert first.state == "completed"
    call = await flow.call()
    assert "question-repeated-re-ask-x" not in call.recent_observation_ids
    entry = await flow.entry()
    assert entry.buffered_terminal_result.error_code == "agent_question_repeated"
    # The kernel took the failure once, from whichever row drained first.
    assert (
        len(
            [
                observation_id
                for observation_id in entry.processed_observation_ids
                if observation_id.startswith("question-repeated-")
            ]
        )
        == 1
    )
    second = await flow.ingress.inbox.load("question-repeated-inspect-x")
    assert second.state == "completed"


# -- The ingress ------------------------------------------------------------------


async def _stuck_on_x(flow: Flow, *, row_id: str = "stuck-x") -> None:
    """A Run stuck before the upgrade: the call parked on the abandoned X.

    The old code CASed the call onto X before activation failed, so the row's
    id is in the call's recent ids and the row is still pending.
    """
    call = await flow.call()
    observation = interaction_observation(question_spec(), observation_id=row_id)
    await flow.ingress.record(observation)
    fingerprint = (await flow.hitl.abandonment(X)).fingerprint
    await flow.set_call(
        state="input_required",
        pending_interaction_id=X,
        interaction_revision=1,
        interaction_fingerprint=fingerprint,
        continuation_command=None,
        continuation_state=None,
        recent_observation_ids=[*call.recent_observation_ids, row_id],
        claim_owner=None,
        claim_expires_at=None,
    )


@pytest.mark.asyncio
async def test_the_ingress_fails_a_call_stuck_on_a_superseded_question():
    flow = await _owner_only_y_parked()
    await _stuck_on_x(flow)
    delivered: list[object] = []
    sink = flow.processor.sink
    deliver = sink.deliver

    async def counting(run_id, observation):
        delivered.append(observation)
        return await deliver(run_id, observation)

    sink.deliver = counting

    await flow.observations_phase()
    await flow.observations_phase()

    stuck = await flow.ingress.inbox.load("stuck-x")
    assert stuck.state == "completed"
    synthetic = await flow.ingress.inbox.load("question-repeated-stuck-x")
    assert synthetic is not None
    assert synthetic.state == "completed"
    call = await flow.call()
    assert call.state == "failed"
    assert call.error_code == "agent_question_repeated"
    await flow.drive()
    assert (await flow.run()).status == "failed"
    assert [item.outcome.error_code for item in delivered] == [
        "agent_question_repeated"
    ]


@pytest.mark.asyncio
async def test_a_lost_inbox_claim_writes_no_failure(monkeypatch):
    flow = await _owner_only_y_parked()
    await _stuck_on_x(flow)
    before = await flow.call()
    renew = flow.processor._renew_and_verify_epoch
    calls: list[int] = []

    async def lose_the_claim_at_the_failure_fence(claimed, record, **kwargs):
        if await flow.ingress.inbox.load("question-repeated-stuck-x") is not None:
            calls.append(1)
            return None
        return await renew(claimed, record, **kwargs)

    monkeypatch.setattr(
        flow.processor, "_renew_and_verify_epoch", lose_the_claim_at_the_failure_fence
    )

    assert await flow.processor.process("stuck-x") == "conflict"

    assert calls == [1]
    call = await flow.call()
    assert call.state_version == before.state_version
    assert call.state == "input_required"
    synthetic = await flow.ingress.inbox.load("question-repeated-stuck-x")
    assert synthetic.state == "pending"


@pytest.mark.asyncio
async def test_a_call_moved_before_the_ingress_fence_keeps_its_row_pending(
    monkeypatch,
):
    """Call recovery claims the stuck call between the ingress's load and
    its fence: the failure's CAS loses to that claim, so this pass does not
    fail the call over it, and the row is retried. The failure row stays
    pending; whichever drain comes next settles the call failed, which holds
    because a call parked on an abandoned question can only end."""
    flow = await _owner_only_y_parked()
    await _stuck_on_x(flow)
    renew = flow.processor._renew_and_verify_epoch
    moved: list[int] = []

    async def claimed_by_call_recovery_at_the_failure_fence(claimed, record, **kwargs):
        if (
            not moved
            and await flow.ingress.inbox.load("question-repeated-stuck-x") is not None
        ):
            moved.append(
                (await flow.set_call(claim_owner="call-recovery")).state_version
            )
        return await renew(claimed, record, **kwargs)

    monkeypatch.setattr(
        flow.processor,
        "_renew_and_verify_epoch",
        claimed_by_call_recovery_at_the_failure_fence,
    )

    await flow.processor.process("stuck-x")

    call = await flow.call()
    assert (call.state, call.claim_owner) == ("input_required", "call-recovery")
    assert call.state_version == moved[0]
    assert (await flow.ingress.inbox.load("stuck-x")).state == "pending"

    # The failure row was recorded before the fence and is still pending.
    assert (
        await flow.ingress.inbox.load("question-repeated-stuck-x")
    ).state == "pending"
    # Once call recovery lets go, the retried row fails the call.
    await flow.set_call(claim_owner=None)
    await _drain_row(flow, "stuck-x")
    assert (await flow.call()).error_code == "agent_question_repeated"


async def _drain_row(flow: Flow, row_id: str) -> None:
    row = await flow.ingress.inbox.load(row_id)
    if row.claim_owner is not None or row.next_attempt_at is not None:
        await flow.ingress.inbox.cas(
            row.model_copy(
                update={
                    "claim_owner": None,
                    "claim_expires_at": None,
                    "next_attempt_at": None,
                    "state_version": row.state_version + 1,
                }
            ),
            expected_state_version=row.state_version,
        )
    await flow.processor.process(row_id)


@pytest.mark.asyncio
async def test_an_applied_row_of_x_after_y_s_park_stays_evidence():
    """Regression pin: the guard for an already-applied row runs first."""
    flow = await _owner_only_y_parked()
    # The first park's row was applied and drained; process it again.
    row = await flow.ingress.inbox.load("first-ask")
    if row.state == "completed":
        updated = row.model_copy(
            update={"state": "pending", "state_version": row.state_version + 1}
        )
        await flow.ingress.inbox.cas(updated, expected_state_version=row.state_version)
    records = len(flow.records)

    await flow.processor.process("first-ask")

    assert (await flow.ingress.inbox.load("first-ask")).state == "completed"
    call = await flow.call()
    assert call.pending_interaction_id == Y
    assert await flow.ingress.inbox.load("question-repeated-first-ask") is None
    assert len(flow.records) == records


@pytest.mark.asyncio
async def test_a_late_row_of_x_with_the_call_working_is_evidence_only():
    """No reply held: the owner's answer to Y was accepted (Q10 (a))."""
    flow = await _owner_only_y_parked()
    flow.agent.continuations.append(accepted_receipt())
    await _owner_answers(flow, Y)
    before = await flow.call()
    assert before.state == "working"
    await flow.ingress.record(
        interaction_observation(question_spec(), observation_id="late-x")
    )

    await flow.observations_phase()

    assert (await flow.ingress.inbox.load("late-x")).state == "completed"
    assert await flow.ingress.inbox.load("question-repeated-late-x") is None
    call = await flow.call()
    assert call.state == "working"
    assert call.state_version == before.state_version


@pytest.mark.asyncio
async def test_an_injected_re_ask_row_is_caught_by_the_next_inspection():
    """Defensive: a re-ask row recorded before #332, not yet applied."""
    flow = await _owner_only_y_parked()
    flow.agent.continuations.append(accepted_receipt())
    await _owner_answers(flow, Y)
    await flow.ingress.record(
        interaction_observation(question_spec(), observation_id="old-re-ask")
    )
    await flow.observations_phase()
    assert (await flow.ingress.inbox.load("old-re-ask")).state == "completed"
    assert (await flow.call()).state == "working"
    requests = len(flow.of_kind("hitl_request"))
    sent = len(flow.agent.messages)

    # The next call-recovery pass inspects the task and sees X.
    flow.agent.inspections.append(
        question_receipt(question_spec(), observation_id="poll-x")
    )
    await flow.recover_one_call()

    await _fails(flow, sent=sent, requests=requests)


# -- The predicate's reads fail ----------------------------------------------------


class _FailingAbandonment:
    def __init__(self, flow: Flow) -> None:
        self.reads = 0
        self._original = flow.hitl.abandonment
        flow.hitl.abandonment = self

    async def __call__(self, interaction_id: str):
        self.reads += 1
        raise RecoverableAdapterError("transient")


@pytest.mark.asyncio
async def test_a_failed_read_at_the_answer_s_response_writes_nothing():
    flow = await _owner_only_y_parked()
    failing = _FailingAbandonment(flow)
    before = await flow.call()
    flow.agent.continuations.append(
        question_receipt(question_spec(), observation_id="re-ask-x")
    )

    # resume() returns delivery_uncertain; the answer route says so.
    with pytest.raises(HITLDeliveryUncertainError):
        await _owner_answers(flow, Y)

    assert failing.reads >= 1
    call = await flow.call()
    assert call.state not in {"failed", "input_required"}
    assert call.pending_interaction_id in {None, Y, before.pending_interaction_id}
    assert await flow.ingress.inbox.load("question-repeated-re-ask-x") is None
    assert await flow.ingress.inbox.load("re-ask-x") is None


@pytest.mark.asyncio
async def test_a_failed_read_in_call_recovery_skips_the_call_and_keeps_its_claim():
    flow, _ = await _reply_y_parked()
    flow.agent.continuations.append(accepted_receipt())
    assert await flow.reply("r-y", interaction_id=Y) == "replied"
    failing = _FailingAbandonment(flow)
    flow.agent.inspections.append(
        question_receipt(question_spec(), observation_id="re-ask-x")
    )
    call = await flow.call()
    due = call.model_copy(
        update={
            "next_attempt_at": datetime.now(UTC),
            "state_version": call.state_version + 1,
        }
    )
    assert (
        await flow.ledger.cas(due, expected_state_version=call.state_version)
        == "accepted"
    )

    await flow.call_recovery.recover_due(due_at=datetime.now(UTC))

    assert failing.reads == 1
    call = await flow.call()
    assert call.state == "working"
    assert call.claim_owner is not None
    assert await flow.ingress.inbox.load("question-repeated-re-ask-x") is None
    assert await flow.ingress.inbox.load("re-ask-x") is None


@pytest.mark.asyncio
async def test_a_failed_read_at_the_ingress_releases_the_row_pending():
    flow = await _owner_only_y_parked()
    await _stuck_on_x(flow)
    before = await flow.call()
    failing = _FailingAbandonment(flow)

    assert await flow.processor.process("stuck-x") == "retryable"

    assert failing.reads == 1
    assert (await flow.ingress.inbox.load("stuck-x")).state == "pending"
    assert await flow.ingress.inbox.load("question-repeated-stuck-x") is None
    assert (await flow.call()).state_version == before.state_version


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["record", "fence", "mark"])
async def test_a_transient_error_in_the_ingress_s_failure_write_releases_the_row(
    monkeypatch, step
):
    """Any transient error inside the write releases the claimed row pending,
    not only one from the CAS."""
    flow = await _owner_only_y_parked()
    await _stuck_on_x(flow)
    before = await flow.call()
    if step == "record":
        record = flow.processor.observations.record

        async def transient(observation):
            if observation.observation_id.startswith("question-repeated-"):
                raise RecoverableAdapterError("transient")
            return await record(observation)

        monkeypatch.setattr(flow.processor.observations, "record", transient)
    elif step == "mark":
        mark = flow.processor.observations.mark_executor_outcome

        async def transient(observation_id, *, outcome_digest):
            if observation_id.startswith("question-repeated-"):
                raise RecoverableAdapterError("transient")
            return await mark(observation_id, outcome_digest=outcome_digest)

        monkeypatch.setattr(
            flow.processor.observations, "mark_executor_outcome", transient
        )
    else:
        renew = flow.processor._renew_and_verify_epoch

        async def transient(claimed, record, **kwargs):
            if await flow.ingress.inbox.load("question-repeated-stuck-x") is not None:
                raise RecoverableAdapterError("transient")
            return await renew(claimed, record, **kwargs)

        monkeypatch.setattr(flow.processor, "_renew_and_verify_epoch", transient)

    assert await flow.processor.process("stuck-x") == "retryable"

    row = await flow.ingress.inbox.load("stuck-x")
    assert row.state == "pending"
    assert row.claim_owner is None
    call = await flow.call()
    if step == "mark":
        # The mark comes after the call's CAS: the call is already failed.
        assert call.error_code == "agent_question_repeated"
    else:
        assert call.state_version == before.state_version


@pytest.mark.asyncio
async def test_a_failure_row_taken_before_its_mark_still_ends_the_step(monkeypatch):
    """The observations phase routed the failure row before ``_deliver``
    marked it: the owner's answer is still accepted, and the row ends the
    Step."""
    flow = await _owner_only_y_parked()
    requests = len(flow.of_kind("hitl_request"))
    flow.agent.continuations.append(
        question_receipt(question_spec(), observation_id="re-ask-x")
    )
    mark = flow.ingress.mark_executor_outcome

    async def taken(observation_id, *, outcome_digest):
        if observation_id.startswith("question-repeated-"):
            raise ObservationIngressError("observation already routed to sink")
        return await mark(observation_id, outcome_digest=outcome_digest)

    monkeypatch.setattr(flow.ingress, "mark_executor_outcome", taken)

    await _owner_answers(flow, Y)

    await _fails(flow, sent=len(flow.agent.messages), requests=requests)
