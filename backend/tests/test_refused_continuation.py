"""A refused, unreachable or unauthorized continuation fails its call visibly.

The call ends through a recorded terminal inbox row, as an expired
continuation does, so the ingress delivers the failure to the Run instead
of leaving it waiting forever.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from execution.orchestrator.a2a_runtime.errors import (
    AgentCardContractError,
    RecoverableTransportError,
)
from execution.orchestrator.a2a_runtime.hitl import A2AContinuationCoordinator
from execution.orchestrator.a2a_runtime.ingress import (
    A2AObservationIngress,
    A2AObservationProcessor,
    RejectExternalIngressAuthenticator,
)
from execution.orchestrator.a2a_runtime.ledger import (
    ownership_alias_keys,
    transition_call,
)
from execution.orchestrator.a2a_runtime.models import (
    A2ADispatchReceipt,
    A2AOwnershipAlias,
    NormalizedA2AObservation,
)
from execution.orchestrator.a2a_runtime.recovery import A2AContinuationRecoveryService
from execution.orchestrator.models import ToolResult
from tests.orchestrator_harness.a2a_in_memory import (
    InMemoryAgentCallLedgerStore,
    InMemoryAgentToolBindingStore,
    InMemoryHITLApplicationPort,
    InMemoryObservationConflictStore,
    InMemoryObservationInboxStore,
    InMemoryRoomEpochStore,
)
from tests.test_orchestrator_a2a_hitl_recovery_auth import (
    Authorization,
    TrustedAuthReferences,
    _digest_json,
    expire_claim,
    make_due,
    questionnaire_answers,
    questionnaire_spec,
)
from tests.test_orchestrator_a2a_ingress import Artifacts, Checkpoints, Sink

from ._orchestrator_a2a_helpers import binding, ledger_record
from ._orchestrator_helpers import NOW


class ProcessDied(BaseException):
    """The process stops between two writes."""


class Dispatch:
    def __init__(self, error: Exception | None = None):
        self.error = error
        self.commands = []
        self.inspections = []

    async def continue_task(self, command):
        self.commands.append(command)
        if self.error is not None:
            raise self.error
        return A2ADispatchReceipt(outcome="accepted")

    async def inspect_continuation(self, command):
        self.inspections.append(command)
        return A2ADispatchReceipt(outcome="accepted")


class StopBeforeFailedCas(InMemoryAgentCallLedgerStore):
    """Dies once at the CAS that would end the call ``failed``."""

    def __init__(self):
        super().__init__()
        self.armed = False

    async def cas(self, record, *, expected_state_version):
        if self.armed and record.state == "failed":
            self.armed = False
            raise ProcessDied
        return await super().cas(record, expected_state_version=expected_state_version)


class StepOutcomes:
    """The Run's entry takes a result once the sink delivered it."""

    def __init__(self):
        self.delivered = False

    async def is_run_terminal(self, *args):
        return False

    async def is_run_running(self, *args):
        return False

    async def has_processed_observation(self, *args):
        return True

    async def is_outcome_checkpointed(self, *args):
        return self.delivered


class StepSink(Sink):
    def __init__(self, outcomes: StepOutcomes):
        super().__init__()
        self.outcomes = outcomes

    async def deliver(self, run_id, observation):
        await super().deliver(run_id, observation)
        self.outcomes.delivered = True


class StealClaimAfterFailureRow:
    """Records through the ingress, then lets another worker take the call."""

    def __init__(self, ingress, ledger):
        self.ingress = ingress
        self.ledger = ledger
        self.armed = False

    async def record(self, observation):
        result = await self.ingress.record(observation)
        if self.armed and observation.observation_id.startswith("continuation-failed-"):
            self.armed = False
            current = await self.ledger.load_by_record_id(observation.call_record_id)
            stolen = current.model_copy(
                update={
                    "claim_owner": "other-worker",
                    "claim_expires_at": datetime.now(UTC) + timedelta(minutes=1),
                    "state_version": current.state_version + 1,
                }
            )
            assert (
                await self.ledger.cas(
                    stolen, expected_state_version=current.state_version
                )
                == "accepted"
            )
        return result

    async def mark_executor_outcome(self, observation_id, *, outcome_digest):
        await self.ingress.mark_executor_outcome(
            observation_id, outcome_digest=outcome_digest
        )


class ProcessFirstInbox(InMemoryObservationInboxStore):
    """The observations phase processes the failure row before the outcome mark."""

    def __init__(self):
        super().__init__()
        self.processor = None
        self.armed = False

    async def cas(self, record, *, expected_state_version, **kwargs):
        if (
            self.armed
            and record.state == "outcome_pending"
            and kwargs.get("owner_id") is None
        ):
            self.armed = False
            await self.processor.process(record.observation_id)
        return await super().cas(
            record, expected_state_version=expected_state_version, **kwargs
        )


async def setup(
    *,
    dispatch=None,
    authorization=None,
    ledger=None,
    inbox=None,
    observations_wrapper=None,
):
    ledger = ledger or InMemoryAgentCallLedgerStore()
    hitl = InMemoryHITLApplicationPort()
    call = transition_call(
        ledger_record(), to_state="ready_to_dispatch", updated_at=NOW
    )
    call = transition_call(call, to_state="dispatching", updated_at=NOW)
    aliases = [A2AOwnershipAlias(kind="task", value="task-1", binding_scope="endpoint")]
    call = transition_call(
        call,
        to_state="working",
        updated_at=NOW,
        a2a_task_id="task-1",
        a2a_context_id="context-1",
        ownership_aliases=aliases,
        ownership_alias_keys=ownership_alias_keys(aliases),
    )
    call = transition_call(call, to_state="continuation_pending", updated_at=NOW)
    spec = questionnaire_spec()
    fingerprint = _digest_json(spec.model_dump(mode="json"))
    call = transition_call(
        call,
        to_state="input_required",
        updated_at=NOW,
        pending_interaction_id=spec.interaction_id,
        interaction_revision=1,
        interaction_fingerprint=fingerprint,
    )
    await ledger.insert(call)
    await hitl.create_or_replay(
        call=call, interaction=spec, interaction_fingerprint=fingerprint
    )
    _, route, _ = hitl.read_interaction_for_test(spec.interaction_id)
    bindings = InMemoryAgentToolBindingStore()
    await bindings.insert(binding())
    epochs = InMemoryRoomEpochStore()
    await epochs.activate("room-1", "create-1", activated_at=NOW)
    inbox = inbox or InMemoryObservationInboxStore()
    conflicts = InMemoryObservationConflictStore()
    ingress = A2AObservationIngress(
        inbox=inbox,
        conflicts=conflicts,
        ledger=ledger,
        authenticator=RejectExternalIngressAuthenticator(),
    )
    observations = (
        observations_wrapper(ingress, ledger) if observations_wrapper else ingress
    )
    outcomes = StepOutcomes()
    sink = StepSink(outcomes)
    processor = A2AObservationProcessor(
        inbox=inbox,
        conflicts=conflicts,
        ledger=ledger,
        room_epochs=epochs,
        artifacts=Artifacts(),
        hitl=hitl,
        sink=sink,
        checkpoint_reader=Checkpoints(),
        outcome_reader=outcomes,
        observations=ingress,
    )
    if isinstance(inbox, ProcessFirstInbox):
        inbox.processor = processor
    dispatch = dispatch or Dispatch()
    authorization = authorization or Authorization()
    coordinator = A2AContinuationCoordinator(
        ledger=ledger,
        bindings=bindings,
        hitl=hitl,
        room_epochs=epochs,
        authorization=authorization,
        auth_references=TrustedAuthReferences(),
        dispatch=dispatch,
        observations=observations,
        inbox=inbox,
    )
    return {
        "coordinator": coordinator,
        "ledger": ledger,
        "hitl": hitl,
        "inbox": inbox,
        "conflicts": conflicts,
        "ingress": ingress,
        "observations": observations,
        "processor": processor,
        "sink": sink,
        "epochs": epochs,
        "dispatch": dispatch,
        "authorization": authorization,
        "call": call,
        "route": route,
    }


async def answer(h):
    return await h["coordinator"].resume(
        call_record_id=h["call"].call_record_id,
        interaction_id="interaction-1",
        interaction_revision=1,
        route_fingerprint=h["route"].fingerprint,
        answers=questionnaire_answers(),
        authenticated_answerer_id="user-1",
    )


async def load_call(h):
    return await h["ledger"].load_by_record_id(h["call"].call_record_id)


def command_id_for(call) -> str:
    marker = call.answer_applied
    return "continuation-" + _digest_json(
        [
            call.call_record_id,
            marker.interaction_id,
            str(marker.interaction_revision),
            marker.answer_digest,
        ]
    )


async def failure_row(h, key):
    return await h["inbox"].load(f"continuation-failed-{key}")


async def deliver_rows(h):
    for record in await h["inbox"].list_due(due_at=datetime.now(UTC), limit=100):
        await h["processor"].process(record.observation_id)


def delivered_results(h) -> list[ToolResult]:
    return [
        value.outcome
        for _run_id, value in h["sink"].values
        if isinstance(value.outcome, ToolResult)
    ]


async def exhaust_transport(h):
    """Three retry-safe failures: the last one ends the call."""
    await answer(h)
    for _ in range(2):
        await make_due(h["ledger"], h["call"].call_record_id)
        state = await h["coordinator"].recover_call(
            call_record_id=h["call"].call_record_id
        )
    return state


async def refresh_exhausted(h):
    state = await answer(h)
    for _ in range(2):
        await make_due(h["ledger"], h["call"].call_record_id)
        state = await h["coordinator"].reconcile_answer(
            call_record_id=h["call"].call_record_id
        )
    return state


def assert_failed_once(h, error_code):
    [result] = delivered_results(h)
    assert result.status == "failed"
    assert result.error_code == error_code


# -- 4: every refusal fails the call through a terminal row ------------------


@pytest.mark.parametrize(
    ("path", "error_code"),
    [
        ("card_contract", "agent_card_contract_error"),
        ("transport_exhausted", "agent_card_transport_unavailable"),
        ("denied", "continuation_authorization_denied"),
        ("refresh_exhausted", "continuation_authorization_unavailable"),
    ],
)
async def test_a_refused_continuation_fails_its_call_through_a_terminal_row(
    path, error_code
):
    if path == "card_contract":
        h = await setup(dispatch=Dispatch(AgentCardContractError("card")))
        state = await answer(h)
    elif path == "transport_exhausted":
        h = await setup(dispatch=Dispatch(RecoverableTransportError("down")))
        state = await exhaust_transport(h)
    elif path == "denied":
        h = await setup(authorization=Authorization("denied"))
        state = await answer(h)
    else:
        h = await setup(authorization=Authorization("transient_failure"))
        state = await refresh_exhausted(h)

    call = await load_call(h)
    assert state == call.state == "failed"
    assert call.error_code == error_code
    assert call.terminal_result.error_code == error_code
    key = (
        call.continuation_command.command_id
        if call.continuation_command is not None
        else command_id_for(call)
    )
    row = await failure_row(h, key)
    assert row is not None
    assert row.observation.status == "failed"
    assert row.observation.error_code == error_code
    assert row.observation.source_identity == f"continuation-failed:{key}"
    assert row.observation.source_kind == "inspection"

    await deliver_rows(h)

    assert_failed_once(h, error_code)
    assert (await failure_row(h, key)).state == "completed"
    if path in {"denied", "refresh_exhausted"}:
        assert call.continuation_command is None
        assert call.continuation_state is None
        assert call.authorization_refresh_attempts == (1 if path == "denied" else 3)
    else:
        assert call.continuation_state == "accepted"


# -- 4f: the failure row's key -----------------------------------------------


async def test_the_failure_row_key_is_the_command_id_on_both_paths():
    transport = await setup(dispatch=Dispatch(AgentCardContractError("card")))
    await answer(transport)
    command = (await load_call(transport)).continuation_command
    assert await failure_row(transport, command.command_id) is not None

    denied = await setup(authorization=Authorization("denied"))
    await answer(denied)
    call = await load_call(denied)
    # The command id this answer would have had: same helper, same inputs.
    assert command_id_for(call) == command.command_id
    row = await failure_row(denied, command.command_id)
    assert row is not None

    # A retry that meets the other code writes the same id: the first row
    # wins and a conflict audit record is kept.
    other = row.observation.model_copy(
        update={
            "error_code": "continuation_authorization_unavailable",
            "error_message": "Continuation authorization could not be refreshed.",
        }
    )
    _, kept = await denied["ingress"].record(other)
    assert kept.observation.error_code == "continuation_authorization_denied"
    assert len(denied["conflicts"]._records) == 1


# -- 4a: a stop between the row and the call CAS ------------------------------


async def test_a_stop_after_the_authorization_failure_row_never_reauthorizes():
    ledger = StopBeforeFailedCas()
    h = await setup(ledger=ledger, authorization=Authorization("denied", "authorized"))
    ledger.armed = True
    with pytest.raises(ProcessDied):
        await answer(h)
    stopped = await load_call(h)
    assert stopped.state == "input_required"
    assert stopped.continuation_command is None

    await expire_claim(ledger, h["call"].call_record_id)
    recovery = A2AContinuationRecoveryService(h["coordinator"], ledger)
    await recovery.recover_due(due_at=datetime.now(UTC) + timedelta(days=1))
    await deliver_rows(h)

    call = await load_call(h)
    assert call.state == "failed"
    assert call.error_code == "continuation_authorization_denied"
    assert h["dispatch"].commands == []
    assert h["authorization"].calls == 1
    assert_failed_once(h, "continuation_authorization_denied")


@pytest.mark.parametrize("first", ["observations", "continuation"])
async def test_a_stop_after_the_transport_failure_row_ends_the_step_once(first):
    ledger = StopBeforeFailedCas()
    h = await setup(ledger=ledger, dispatch=Dispatch(RecoverableTransportError("x")))
    await answer(h)
    for index in range(2):
        await make_due(ledger, h["call"].call_record_id)
        ledger.armed = index == 1
        if index == 1:
            with pytest.raises(ProcessDied):
                await h["coordinator"].recover_call(
                    call_record_id=h["call"].call_record_id
                )
        else:
            await h["coordinator"].recover_call(call_record_id=h["call"].call_record_id)
    await expire_claim(ledger, h["call"].call_record_id)

    if first == "observations":
        await deliver_rows(h)
        await A2AContinuationRecoveryService(h["coordinator"], ledger).recover_due(
            due_at=datetime.now(UTC) + timedelta(days=1)
        )
        expected = "agent_card_transport_unavailable"
    else:
        await make_due(ledger, h["call"].call_record_id)
        await A2AContinuationRecoveryService(h["coordinator"], ledger).recover_due(
            due_at=datetime.now(UTC) + timedelta(days=1)
        )
        await deliver_rows(h)
        # The next owner finishes the call from the recorded row; it never
        # writes a competing expiry row.
        expected = "agent_card_transport_unavailable"

    call = await load_call(h)
    assert call.state == "failed"
    assert call.error_code == expected
    [result] = delivered_results(h)
    assert result.error_code == expected
    assert len(h["conflicts"]._records) == 0


# -- 4b: the claim renewal after the row is lost ------------------------------


@pytest.mark.parametrize("path", ["card_contract", "denied"])
async def test_a_lost_claim_after_the_row_leaves_the_call_to_the_ingress(path):
    if path == "card_contract":
        h = await setup(
            dispatch=Dispatch(AgentCardContractError("card")),
            observations_wrapper=StealClaimAfterFailureRow,
        )
    else:
        h = await setup(
            authorization=Authorization("denied"),
            observations_wrapper=StealClaimAfterFailureRow,
        )
    h["observations"].armed = True

    assert await answer(h) == "delivery_uncertain"
    unchanged = await load_call(h)
    assert unchanged.state not in {"failed"}

    await deliver_rows(h)

    call = await load_call(h)
    assert call.state == "failed"
    expected = (
        "agent_card_contract_error"
        if path == "card_contract"
        else "continuation_authorization_denied"
    )
    assert call.error_code == expected
    assert_failed_once(h, expected)


async def test_the_next_owner_finishes_a_recorded_authorization_failure():
    h = await setup(
        authorization=Authorization("denied", "authorized"),
        observations_wrapper=StealClaimAfterFailureRow,
    )
    h["observations"].armed = True
    assert await answer(h) == "delivery_uncertain"
    await expire_claim(h["ledger"], h["call"].call_record_id)

    state = await h["coordinator"].reconcile_answer(
        call_record_id=h["call"].call_record_id
    )

    assert state == "failed"
    assert h["dispatch"].commands == []
    assert h["authorization"].calls == 1
    await deliver_rows(h)
    assert_failed_once(h, "continuation_authorization_denied")


# -- 4e: the row is already claimed by the ingress ---------------------------


@pytest.mark.parametrize("path", ["card_contract", "denied"])
async def test_a_row_already_claimed_releases_the_call_without_uncertainty(path):
    h = await setup(
        dispatch=Dispatch(AgentCardContractError("card"))
        if path == "card_contract"
        else None,
        authorization=Authorization("denied") if path == "denied" else None,
    )
    # The failure row exists and the ingress holds it (an earlier attempt
    # recorded it; the observations phase claimed it).
    key = "continuation-" + _digest_json(
        [
            h["call"].call_record_id,
            "interaction-1",
            "1",
            _digest_json(
                [answer.model_dump(mode="json") for answer in questionnaire_answers()]
            ),
        ]
    )
    code = (
        "agent_card_contract_error"
        if path == "card_contract"
        else "continuation_authorization_denied"
    )
    message = (
        "Agent Card could not be resolved."
        if path == "card_contract"
        else "The continuation is no longer authorized."
    )
    observation = NormalizedA2AObservation(
        observation_id=f"continuation-failed-{key}",
        call_record_id=h["call"].call_record_id,
        source_kind="inspection",
        source_identity=f"continuation-failed:{key}",
        binding_scope=h["call"].endpoint_scope_digest,
        event_kind="terminal",
        observed_at=NOW,
        task_id="task-1",
        context_id="context-1",
        status="failed",
        error_code=code,
        error_message=message,
    )
    _, row = await h["ingress"].record(observation)
    claimed = await h["inbox"].claim(
        row.observation_id,
        expected_state_version=row.state_version,
        owner_id="a2a-observation",
        claim_token="token",
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=1),
        claimed_at=datetime.now(UTC),
    )
    assert claimed is not None

    state = await answer(h)

    call = await load_call(h)
    assert state == call.state
    assert call.state != "failed"
    assert call.claim_owner is None
    assert call.continuation_state != "delivery_uncertain"
    # A recorded failure row is final on either path: nothing is sent.
    assert h["dispatch"].commands == []

    # The ingress holding the row ends the call once.
    released = claimed.model_copy(
        update={
            "state": "pending",
            "claim_owner": None,
            "claim_token": None,
            "claim_expires_at": None,
            "next_attempt_at": datetime.now(UTC) - timedelta(seconds=1),
            "state_version": claimed.state_version + 1,
        }
    )
    assert (
        await h["inbox"].cas(
            released,
            expected_state_version=claimed.state_version,
            owner_id="a2a-observation",
            claim_token="token",
        )
        == "accepted"
    )
    await deliver_rows(h)
    assert (await load_call(h)).state == "failed"
    assert_failed_once(h, code)


# -- 4c: an inactive room ----------------------------------------------------


async def test_an_inactive_room_fails_the_call_with_no_row():
    h = await setup()
    await h["epochs"].deactivate(
        "room-1", 1, "delete-1", deactivated_at=datetime.now(UTC)
    )

    state = await answer(h)

    call = await load_call(h)
    assert state == call.state == "failed"
    assert call.error_code == "continuation_room_inactive"
    assert await h["inbox"].list_due(due_at=datetime.now(UTC), limit=10) == []


async def test_an_inactive_room_after_a_recorded_failure_takes_the_direct_cas():
    ledger = StopBeforeFailedCas()
    h = await setup(ledger=ledger, authorization=Authorization("denied"))
    ledger.armed = True
    with pytest.raises(ProcessDied):
        await answer(h)
    await expire_claim(ledger, h["call"].call_record_id)
    await h["epochs"].deactivate(
        "room-1", 1, "delete-1", deactivated_at=datetime.now(UTC)
    )

    state = await h["coordinator"].reconcile_answer(
        call_record_id=h["call"].call_record_id
    )

    call = await load_call(h)
    assert state == call.state == "failed"
    assert call.error_code == "continuation_room_inactive"
    assert call.claim_owner is None


# -- 4g: P1-7 through a retried answer ---------------------------------------


async def test_a_retried_answer_after_a_recorded_failure_sends_nothing():
    ledger = StopBeforeFailedCas()
    h = await setup(ledger=ledger, authorization=Authorization("denied", "authorized"))
    ledger.armed = True
    with pytest.raises(ProcessDied):
        await answer(h)
    await expire_claim(ledger, h["call"].call_record_id)

    state = await answer(h)

    assert state == "failed"
    assert h["dispatch"].commands == []
    assert h["authorization"].calls == 1
    await deliver_rows(h)
    assert_failed_once(h, "continuation_authorization_denied")


# -- 4h: the observations phase takes the row before the outcome mark --------


@pytest.mark.parametrize("path", ["card_contract", "denied"])
async def test_a_row_processed_before_the_outcome_mark_is_no_conflict(path):
    inbox = ProcessFirstInbox()
    h = await setup(
        inbox=inbox,
        dispatch=Dispatch(AgentCardContractError("card"))
        if path == "card_contract"
        else None,
        authorization=Authorization("denied") if path == "denied" else None,
    )
    inbox.armed = True

    state = await answer(h)

    assert state == "failed"
    await deliver_rows(h)
    assert len(delivered_results(h)) == 1


# -- 4i: a recorded transport failure row is final for the next owner --------


async def stopped_after_card_failure_row(*, uncertain_and_exhausted=False):
    """The card failure row is recorded and the process stops before the CAS.

    The call keeps its persisted command (``resuming``, ``dispatching``). With
    ``uncertain_and_exhausted`` it is instead ``delivery_uncertain`` with its
    inspection attempts used up, so the next owner would expire it.
    """
    ledger = StopBeforeFailedCas()
    h = await setup(ledger=ledger, dispatch=Dispatch(AgentCardContractError("card")))
    ledger.armed = True
    with pytest.raises(ProcessDied):
        await answer(h)
    call = await load_call(h)
    assert call.state == "resuming"
    assert call.continuation_state == "dispatching"
    command = call.continuation_command
    assert command is not None
    assert await failure_row(h, command.command_id) is not None
    if uncertain_and_exhausted:
        uncertain = transition_call(
            call,
            to_state="delivery_uncertain",
            updated_at=datetime.now(UTC),
            continuation_state="delivery_uncertain",
            continuation_attempts=(
                call.runtime_policy.max_uncertain_inspection_attempts
            ),
            claim_owner=None,
            claim_expires_at=None,
        )
        assert (
            await ledger.cas(uncertain, expected_state_version=call.state_version)
            == "accepted"
        )
    else:
        await expire_claim(ledger, h["call"].call_record_id)
    await make_due(ledger, h["call"].call_record_id)
    return h, command


async def next_owner(h, owner):
    if owner == "recovery":
        await A2AContinuationRecoveryService(h["coordinator"], h["ledger"]).recover_due(
            due_at=datetime.now(UTC) + timedelta(days=1)
        )
    else:
        await answer(h)


@pytest.mark.parametrize("owner", ["recovery", "retried_answer"])
@pytest.mark.parametrize("uncertain_and_exhausted", [False, True])
async def test_the_next_owner_finishes_a_recorded_transport_failure_row(
    owner, uncertain_and_exhausted
):
    h, command = await stopped_after_card_failure_row(
        uncertain_and_exhausted=uncertain_and_exhausted
    )

    await next_owner(h, owner)

    call = await load_call(h)
    assert call.state == "failed"
    assert call.error_code == "agent_card_contract_error"
    assert call.continuation_state == "accepted"
    assert h["dispatch"].inspections == []
    assert len(h["dispatch"].commands) == 1
    assert await h["inbox"].load(f"continuation-expired-{command.command_id}") is None
    await deliver_rows(h)
    assert_failed_once(h, "agent_card_contract_error")
    assert len(h["conflicts"]._records) == 0


@pytest.mark.parametrize("owner", ["recovery", "retried_answer"])
@pytest.mark.parametrize("uncertain_and_exhausted", [False, True])
async def test_a_recorded_transport_failure_row_held_by_the_ingress_is_left_to_it(
    owner, uncertain_and_exhausted
):
    h, command = await stopped_after_card_failure_row(
        uncertain_and_exhausted=uncertain_and_exhausted
    )
    row = await failure_row(h, command.command_id)
    claimed = await h["inbox"].claim(
        row.observation_id,
        expected_state_version=row.state_version,
        owner_id="a2a-observation",
        claim_token="token",
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=1),
        claimed_at=datetime.now(UTC),
    )
    assert claimed is not None

    if owner == "recovery":
        await next_owner(h, owner)
    else:
        assert await answer(h) in {"resuming", "delivery_uncertain"}

    call = await load_call(h)
    assert call.state != "failed"
    assert call.claim_owner is None
    assert call.continuation_state != "accepted"
    assert h["dispatch"].inspections == []
    assert len(h["dispatch"].commands) == 1
    assert await h["inbox"].load(f"continuation-expired-{command.command_id}") is None

    released = claimed.model_copy(
        update={
            "state": "pending",
            "claim_owner": None,
            "claim_token": None,
            "claim_expires_at": None,
            "next_attempt_at": datetime.now(UTC) - timedelta(seconds=1),
            "state_version": claimed.state_version + 1,
        }
    )
    assert (
        await h["inbox"].cas(
            released,
            expected_state_version=claimed.state_version,
            owner_id="a2a-observation",
            claim_token="token",
        )
        == "accepted"
    )
    await deliver_rows(h)
    call = await load_call(h)
    assert call.state == "failed"
    assert call.error_code == "agent_card_contract_error"
    assert_failed_once(h, "agent_card_contract_error")
    assert len(h["conflicts"]._records) == 0
