"""A progress row observed at or before a call's park is evidence, not applied.

A streaming Agent's first dispatch records every frame as a pending inbox
row. A ``working`` or ``artifact`` frame received before the question can
still be due after the park. Applied then, it cleared a held question and
moved an answered call from ``resuming`` to ``working``. The call ledger
record keeps ``parked_at``; the ingress completes such a row as evidence.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from execution.orchestrator.a2a_runtime.errors import RecoverableTransportError
from execution.orchestrator.a2a_runtime.hitl import A2AContinuationCoordinator
from execution.orchestrator.a2a_runtime.ingress import (
    A2AObservationIngress,
    A2AObservationProcessor,
    RejectExternalIngressAuthenticator,
)
from execution.orchestrator.a2a_runtime.interaction_outcome import (
    park_call_for_interaction,
)
from execution.orchestrator.a2a_runtime.ledger import apply_observation, transition_call
from execution.orchestrator.a2a_runtime.models import (
    A2ADispatchReceipt,
    A2ARuntimePolicy,
    AgentCallLedgerRecord,
)
from tests.orchestrator_harness.a2a_in_memory import (
    InMemoryAgentToolBindingStore,
    InMemoryHITLApplicationPort,
    InMemoryObservationConflictStore,
    InMemoryObservationInboxStore,
    InMemoryRoomEpochStore,
)
from tests.test_orchestrator_a2a_hitl_recovery_auth import (
    Authorization,
    TrustedAuthReferences,
    make_due,
    questionnaire_answers,
)
from tests.test_orchestrator_a2a_ingress import (
    Outcomes,
    Sink,
    interaction_fingerprint,
    interaction_spec,
    lineage_ledger,
    observation,
)

from ._orchestrator_a2a_helpers import binding
from ._orchestrator_helpers import NOW

FRAME_AT = NOW
QUESTION_AT = NOW + timedelta(seconds=1)


class RecordingArtifacts:
    def __init__(self):
        self.calls = []

    async def materialize(self, *args, **kwargs):
        return []

    async def materialize_inbound_artifacts(self, **kwargs):
        self.calls.append(kwargs["artifact_refs"])
        return [f"room-file:{ref}" for ref in kwargs["artifact_refs"]]


class SwitchableCheckpoints:
    """Suspension proof that a test can switch, with a hook before delivery."""

    def __init__(self, *, suspended=True):
        self.suspended = suspended
        self.before_delivery = None

    async def is_suspension_checkpointed(self, *args):
        hook, self.before_delivery = self.before_delivery, None
        if hook is not None:
            await hook()
        return self.suspended

    async def is_acceptance_checkpointed(self, *args):
        return True


def frame(observation_id="frame-1", *, observed_at=FRAME_AT, **updates):
    return observation(
        observation_id=observation_id,
        source_kind="direct",
        source_identity=f"stream:{observation_id}",
        event_kind=updates.pop("event_kind", "working"),
        status=None,
        observed_at=observed_at,
        **updates,
    )


def question_row(observation_id="question-1", *, observed_at=QUESTION_AT, **updates):
    return observation(
        observation_id=observation_id,
        source_kind="direct",
        source_identity=f"stream:{observation_id}",
        event_kind="input_required",
        status=None,
        interaction_spec=updates.pop("interaction_spec", interaction_spec()),
        observed_at=observed_at,
        **updates,
    )


async def setup(*, ledger=None, checkpoints=None, policy=None):
    ledger = ledger or await lineage_ledger()
    inbox = InMemoryObservationInboxStore()
    conflicts = InMemoryObservationConflictStore()
    ingress = A2AObservationIngress(
        inbox=inbox,
        conflicts=conflicts,
        ledger=ledger,
        authenticator=RejectExternalIngressAuthenticator(),
    )
    epochs = InMemoryRoomEpochStore()
    await epochs.activate("room-1", "create-1", activated_at=NOW)
    sink = Sink()
    hitl = InMemoryHITLApplicationPort()
    artifacts = RecordingArtifacts()
    checkpoints = checkpoints or SwitchableCheckpoints()
    processor = A2AObservationProcessor(
        inbox=inbox,
        conflicts=conflicts,
        ledger=ledger,
        room_epochs=epochs,
        artifacts=artifacts,
        hitl=hitl,
        sink=sink,
        checkpoint_reader=checkpoints,
        outcome_reader=Outcomes(),
        observations=ingress,
        policy=policy,
    )
    return {
        "ledger": ledger,
        "inbox": inbox,
        "ingress": ingress,
        "processor": processor,
        "sink": sink,
        "hitl": hitl,
        "artifacts": artifacts,
        "epochs": epochs,
        "checkpoints": checkpoints,
    }


async def _call(ledger) -> AgentCallLedgerRecord:
    record = await ledger.load("run-1", "call-1")
    assert record is not None
    return record


def _delivered(sink) -> list[str]:
    return [value.observation_id for _run_id, value in sink.values]


async def test_a_frame_before_the_park_is_completed_as_evidence():
    h = await setup()
    await h["ingress"].record(frame())
    await h["ingress"].record(question_row())
    assert await h["processor"].process("question-1") == "accepted"
    parked = await _call(h["ledger"])
    assert parked.state == "input_required"
    assert parked.parked_at == QUESTION_AT

    await h["processor"].process("frame-1")

    after = await _call(h["ledger"])
    assert after == parked
    assert (await h["inbox"].load("frame-1")).state == "completed"
    assert _delivered(h["sink"]) == ["question-1"]


@pytest.mark.parametrize("event_kind", ["working", "artifact"])
async def test_a_frame_in_the_same_millisecond_is_dropped_one_later_is_applied(
    event_kind,
):
    h = await setup()
    await h["ingress"].record(question_row())
    await h["processor"].process("question-1")
    await h["ingress"].record(
        frame("same", event_kind=event_kind, observed_at=QUESTION_AT)
    )
    await h["ingress"].record(
        frame(
            "later",
            event_kind=event_kind,
            observed_at=QUESTION_AT + timedelta(milliseconds=1),
        )
    )

    await h["processor"].process("same")
    assert (await h["inbox"].load("same")).state == "completed"
    assert _delivered(h["sink"]) == ["question-1"]

    await h["processor"].process("later")
    assert "later" in (await _call(h["ledger"])).recent_observation_ids
    assert _delivered(h["sink"]) == ["question-1", "later"]


async def test_a_dropped_frame_with_a_remote_ref_fetches_nothing():
    h = await setup()
    await h["ingress"].record(frame(artifact_refs=["remote-ref"]))
    await h["ingress"].record(question_row())
    await h["processor"].process("question-1")

    await h["processor"].process("frame-1")

    assert h["artifacts"].calls == []
    assert (await _call(h["ledger"])).artifact_refs == []


async def test_the_park_does_not_merge_refs_and_the_final_task_carries_them():
    h = await setup()
    await h["ingress"].record(question_row(artifact_refs=["remote-ref"]))
    await h["processor"].process("question-1")
    assert (await _call(h["ledger"])).artifact_refs == []

    # The answer resumes the call; the final Task lists every artifact.
    parked = await _call(h["ledger"])
    resumed = transition_call(parked, to_state="resuming", updated_at=QUESTION_AT)
    assert (
        await h["ledger"].cas(resumed, expected_state_version=parked.state_version)
        == "accepted"
    )
    await h["ingress"].record(
        observation(
            observation_id="final-1",
            source_kind="direct",
            source_identity="final:1",
            artifact_refs=["remote-ref"],
            observed_at=QUESTION_AT + timedelta(seconds=5),
        )
    )
    await h["processor"].process("final-1")

    final = await _call(h["ledger"])
    assert final.state == "completed"
    assert final.terminal_result.artifact_refs == ["room-file:remote-ref"]


@pytest.mark.parametrize("kind", ["terminal", "question"])
async def test_terminal_and_question_rows_before_the_park_keep_todays_path(kind):
    h = await setup()
    await h["ingress"].record(question_row())
    await h["processor"].process("question-1")
    early = FRAME_AT - timedelta(seconds=5)
    # The answer resumed the call; rows other than progress keep today's path.
    parked = await _call(h["ledger"])
    resumed = transition_call(parked, to_state="resuming", updated_at=QUESTION_AT)
    assert (
        await h["ledger"].cas(resumed, expected_state_version=parked.state_version)
        == "accepted"
    )
    if kind == "terminal":
        await h["ingress"].record(
            observation(
                observation_id="early",
                source_kind="direct",
                source_identity="early",
                observed_at=early,
            )
        )
    else:
        await h["ingress"].record(
            question_row(
                "early",
                observed_at=early,
                interaction_spec={**interaction_spec(), "interaction_id": "i-2"},
            )
        )

    await h["processor"].process("early")

    call = await _call(h["ledger"])
    assert "early" in call.recent_observation_ids
    assert call.state == ("completed" if kind == "terminal" else "input_required")


async def test_a_frame_applied_before_the_park_and_left_pending_is_dropped():
    checkpoints = SwitchableCheckpoints(suspended=False)
    h = await setup(checkpoints=checkpoints)
    await h["ingress"].record(frame())
    # Applied while the Run was not suspended: outcome_pending, no digest.
    await h["processor"].process("frame-1")
    pending = await h["inbox"].load("frame-1")
    assert pending.state == "outcome_pending"
    assert pending.outcome_digest is None
    checkpoints.suspended = True
    await h["ingress"].record(question_row())
    await h["processor"].process("question-1")

    await h["processor"].process("frame-1")

    assert (await h["inbox"].load("frame-1")).state == "completed"
    assert _delivered(h["sink"]) == ["question-1"]


async def test_the_check_before_delivery_drops_a_frame_parked_mid_process():
    checkpoints = SwitchableCheckpoints(suspended=False)
    h = await setup(checkpoints=checkpoints)
    await h["ingress"].record(frame())
    await h["processor"].process("frame-1")
    pending = await h["inbox"].load("frame-1")
    assert pending.state == "outcome_pending"
    checkpoints.suspended = True

    async def park_now():
        # The park's CAS lands after the ingress loaded the call.
        current = await _call(h["ledger"])
        pending = apply_observation(
            current,
            question_row(call_record_id=current.call_record_id),
            recent_limit=128,
        )
        assert (
            await h["ledger"].cas(pending, expected_state_version=current.state_version)
            == "accepted"
        )
        parked = transition_call(
            pending,
            to_state="input_required",
            updated_at=QUESTION_AT,
            pending_interaction_id="interaction-1",
            interaction_revision=1,
            interaction_fingerprint=interaction_fingerprint("input_required"),
        )
        assert (
            await h["ledger"].cas(parked, expected_state_version=pending.state_version)
            == "accepted"
        )

    checkpoints.before_delivery = park_now
    await h["processor"].process("frame-1")

    assert (await h["inbox"].load("frame-1")).state == "completed"
    assert h["sink"].values == []


class FailingLoads:
    """A ledger whose ``load_by_record_id`` fails once ``failing`` is set."""

    def __init__(self, ledger):
        self._ledger = ledger
        self.failing = False

    def __getattr__(self, name):
        return getattr(self._ledger, name)

    async def load_by_record_id(self, call_record_id):
        if self.failing:
            raise RecoverableTransportError("ledger unavailable")
        return await self._ledger.load_by_record_id(call_record_id)


async def test_a_failed_read_before_delivery_releases_the_row_to_pending():
    checkpoints = SwitchableCheckpoints(suspended=False)
    ledger = FailingLoads(await lineage_ledger())
    h = await setup(ledger=ledger, checkpoints=checkpoints)
    await h["ingress"].record(frame())
    await h["processor"].process("frame-1")
    assert (await h["inbox"].load("frame-1")).state == "outcome_pending"

    async def fail_reads():
        ledger.failing = True

    checkpoints.before_delivery = fail_reads
    assert await h["processor"].process("frame-1") == "retryable"

    row = await h["inbox"].load("frame-1")
    assert row.state == "pending"
    assert row.claim_expires_at is None
    assert h["sink"].values == []


async def test_a_stale_frame_on_a_terminal_call_keeps_todays_path():
    h = await setup()
    await h["ingress"].record(frame())
    await h["ingress"].record(question_row())
    await h["processor"].process("question-1")
    parked = await _call(h["ledger"])
    resumed = transition_call(parked, to_state="resuming", updated_at=QUESTION_AT)
    assert (
        await h["ledger"].cas(resumed, expected_state_version=parked.state_version)
        == "accepted"
    )
    ended = apply_observation(
        resumed,
        observation(
            observation_id="end",
            call_record_id=parked.call_record_id,
            observed_at=QUESTION_AT + timedelta(seconds=2),
        ),
        recent_limit=128,
    )
    assert (
        await h["ledger"].cas(ended, expected_state_version=resumed.state_version)
        == "accepted"
    )

    await h["processor"].process("frame-1")

    # Today's path for a terminal call delivers the call's own result.
    assert _delivered(h["sink"]) == ["question-1", "frame-1"]
    assert h["sink"].values[-1][1].outcome.status == "completed"


def test_apply_observation_moves_parked_at_only_forward():
    record = transition_call(
        transition_call(
            transition_call(
                _base_record(), to_state="ready_to_dispatch", updated_at=NOW
            ),
            to_state="dispatching",
            updated_at=NOW,
        ),
        to_state="working",
        updated_at=NOW,
    )
    first = apply_observation(record, question_row(), recent_limit=128)
    assert first.parked_at == QUESTION_AT
    working = transition_call(
        transition_call(first, to_state="input_required", updated_at=QUESTION_AT),
        to_state="resuming",
        updated_at=QUESTION_AT,
    )
    replayed = apply_observation(
        working,
        question_row("question-0", observed_at=FRAME_AT),
        recent_limit=128,
    )
    assert replayed.parked_at == QUESTION_AT
    later = QUESTION_AT + timedelta(seconds=9)
    second = apply_observation(
        working, question_row("question-2", observed_at=later), recent_limit=128
    )
    assert second.parked_at == later


def _base_record():
    from ._orchestrator_a2a_helpers import ledger_record

    return ledger_record()


async def test_the_typed_park_sets_parked_at():
    ledger = await lineage_ledger()
    call = await _call(ledger)
    hitl = InMemoryHITLApplicationPort()

    async def cas(candidate, expected_state_version):
        assert (
            await ledger.cas(candidate, expected_state_version=expected_state_version)
            == "accepted"
        )
        return candidate

    parked, kind = await park_call_for_interaction(
        call=call,
        observation=question_row(call_record_id=call.call_record_id),
        hitl=hitl,
        cas=cas,
    )

    assert kind == "typed_waiting"
    assert parked.state == "input_required"
    assert parked.parked_at == QUESTION_AT


async def test_a_call_stored_without_parked_at_loads_and_keeps_todays_path():
    ledger = await lineage_ledger()
    call = await _call(ledger)
    raw = call.model_dump(mode="python")
    raw.pop("parked_at", None)
    assert AgentCallLedgerRecord.model_validate(raw).parked_at is None

    # A call parked before the upgrade: no parked_at.
    h = await setup(ledger=ledger)
    await h["ingress"].record(frame())
    await h["ingress"].record(question_row())
    await h["processor"].process("question-1")
    parked = await _call(ledger)
    legacy = parked.model_copy(
        update={"parked_at": None, "state_version": parked.state_version + 1}
    )
    assert (
        await ledger.cas(legacy, expected_state_version=parked.state_version)
        == "accepted"
    )

    await h["processor"].process("frame-1")

    assert "frame-1" in (await _call(ledger)).recent_observation_ids
    assert _delivered(h["sink"]) == ["question-1", "frame-1"]


# -- 3e: a stale row after an answer ------------------------------------------


class ScriptedContinuation:
    """The first send fails retry-safely; later sends are acknowledged."""

    def __init__(self, *, fail_first=True):
        self.fail_first = fail_first
        self.attempts = 0
        self.sent = 0
        self.during_send = None

    async def continue_task(self, command):
        del command
        self.attempts += 1
        if self.fail_first and self.attempts == 1:
            raise RecoverableTransportError("agent unavailable")
        hook, self.during_send = self.during_send, None
        if hook is not None:
            await hook()
        self.sent += 1
        return A2ADispatchReceipt(outcome="accepted")

    async def inspect_continuation(self, command):
        del command
        return A2ADispatchReceipt(outcome="accepted")


async def _answered(*, dispatch, policy=None):
    h = await setup(policy=policy)
    await h["ingress"].record(frame())
    await h["ingress"].record(question_row())
    await h["processor"].process("question-1")
    bindings = InMemoryAgentToolBindingStore()
    await bindings.insert(binding())
    coordinator = A2AContinuationCoordinator(
        ledger=h["ledger"],
        bindings=bindings,
        hitl=h["hitl"],
        room_epochs=h["epochs"],
        authorization=Authorization(),
        auth_references=TrustedAuthReferences(),
        dispatch=dispatch,
        observations=h["ingress"],
        inbox=h["inbox"],
        policy=policy,
    )
    _, route, _ = h["hitl"].read_interaction_for_test("interaction-1")
    await h["hitl"].publish("interaction-1", call_record_id=route.call_record_id)
    return h, coordinator, route


async def _resume(coordinator, route):
    return await coordinator.resume(
        call_record_id=route.call_record_id,
        interaction_id="interaction-1",
        interaction_revision=1,
        route_fingerprint=route.fingerprint,
        answers=questionnaire_answers(),
        authenticated_answerer_id="user-1",
    )


async def test_a_stale_frame_after_an_answer_leaves_the_call_resuming():
    dispatch = ScriptedContinuation()
    h, coordinator, route = await _answered(dispatch=dispatch)
    await _resume(coordinator, route)
    held = await _call(h["ledger"])
    assert held.state == "resuming"
    assert held.continuation_state == "pending"

    await h["processor"].process("frame-1")
    assert (await _call(h["ledger"])).state == "resuming"

    await make_due(h["ledger"], route.call_record_id)
    await coordinator.recover_call(call_record_id=route.call_record_id)

    sent = await _call(h["ledger"])
    assert sent.state == "working"
    assert sent.continuation_state == "accepted"
    assert dispatch.sent == 1


async def test_a_stale_frame_during_the_send_does_not_cancel_it():
    dispatch = ScriptedContinuation(fail_first=False)
    policy = A2ARuntimePolicy(claim_lease_seconds=5, claim_renew_interval_seconds=0.01)
    h, coordinator, route = await _answered(dispatch=dispatch, policy=policy)

    async def stale_frame_mid_send():
        await h["processor"].process("frame-1")
        # Let the heartbeat renew the claim at least once.
        await asyncio.sleep(0.05)

    dispatch.during_send = stale_frame_mid_send
    state = await _resume(coordinator, route)

    assert state == "working"
    call = await _call(h["ledger"])
    assert call.continuation_state == "accepted"
    assert dispatch.sent == 1
    assert (await h["inbox"].load("frame-1")).state == "completed"
