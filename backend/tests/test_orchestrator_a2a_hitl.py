from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock

import pytest
from pydantic import TypeAdapter, ValidationError

from approval.exceptions import HITLConflictError
from common.dto.delivery import DeliveryEmitStatus
from common.dto.hitl import A2AInteractionSpec, HITLQuestionAnswer, HITLRouteSnapshot
from execution.orchestrator.a2a_runtime.hitl import A2AContinuationCoordinator
from execution.orchestrator.a2a_runtime.interaction_outcome import (
    emit_hitl_request_events,
    emit_hitl_resolved_events,
)
from execution.orchestrator.a2a_runtime.models import (
    HITLRouteSnapshotUnion,
    HITLRouteSnapshotV2,
    NormalizedA2AObservation,
)
from execution.orchestrator_routing import DualRuntimeRouter, _map_interaction_answers
from tests.orchestrator_harness.a2a_in_memory import InMemoryHITLApplicationPort

from ._kernel_builder import build_kernel, stored
from ._orchestrator_a2a_helpers import ledger_record
from ._reply_harness import (
    Flow,
    accepted_receipt,
    interaction_observation,
    question_receipt,
    question_spec,
)


def interaction():
    return A2AInteractionSpec.model_validate(
        {
            "schema_version": 1,
            "interaction_id": "interaction-1",
            "questions": [
                {
                    "question_id": "q1",
                    "interaction_kind": "questionnaire",
                    "prompt": "Choose",
                    "answer_kind": "single_choice",
                    "choices": ["a", "b"],
                }
            ],
        }
    )


def test_legacy_batch_requires_every_typed_question_with_safe_conflict():
    spec = A2AInteractionSpec.model_validate(
        {
            "schema_version": 1,
            "interaction_id": "interaction-2",
            "questions": [
                {
                    "question_id": "security_training",
                    "interaction_kind": "questionnaire",
                    "prompt": "Is training in place?",
                    "answer_kind": "text",
                },
                {
                    "question_id": "cloud_providers",
                    "interaction_kind": "questionnaire",
                    "prompt": "Which cloud providers?",
                    "answer_kind": "text",
                },
            ],
        }
    )

    with pytest.raises(HITLConflictError, match="changed before submission"):
        _map_interaction_answers(
            spec,
            [{"request_id": "cloud_providers", "user_input": "AWS, Azure"}],
        )

    mapped = _map_interaction_answers(
        spec,
        [
            {"request_id": "security_training", "user_input": "Yes"},
            {"request_id": "cloud_providers", "user_input": "AWS, Azure"},
        ],
    )
    assert [answer.question_id for answer in mapped] == [
        "security_training",
        "cloud_providers",
    ]


async def test_terminal_continuation_proof_clears_initial_delivery_uncertainty():
    spec = A2AInteractionSpec.model_validate(
        {
            "schema_version": 1,
            "interaction_id": "interaction-1",
            "questions": [
                {
                    "question_id": "q1",
                    "interaction_kind": "questionnaire",
                    "prompt": "Answer",
                    "answer_kind": "text",
                }
            ],
        }
    )
    route = HITLRouteSnapshotV2(
        orchestration_run_id="run-1",
        call_record_id="record-1",
        invocation_id="call-1",
        conversation_id="room-1",
        room_epoch=1,
        binding_id="binding-1",
        agent_id="agent-1",
        task_id="task-1",
        context_id="context-1",
        interaction_revision=1,
        interaction_fingerprint="fingerprint",
    )
    waiting_call = SimpleNamespace(
        state="delivery_uncertain",
        recent_observation_ids=["old-input-required"],
        answer_applied=SimpleNamespace(
            interaction_id="interaction-1",
            interaction_revision=1,
        ),
    )
    completed_call = SimpleNamespace(
        state="completed",
        recent_observation_ids=["terminal-with-artifacts"],
        answer_applied=waiting_call.answer_applied,
    )
    terminal_inbox = SimpleNamespace(
        observation_id="terminal-with-artifacts",
        observation=SimpleNamespace(
            call_record_id="record-1",
            event_kind="terminal",
            observed_at="2026-08-27T00:00:00Z",
        ),
    )
    runtime = SimpleNamespace(
        run_store=SimpleNamespace(
            load=AsyncMock(return_value=SimpleNamespace(status="running"))
        ),
        hitl_port=SimpleNamespace(
            is_published=AsyncMock(return_value=True),
            read_interaction=AsyncMock(return_value=(spec, route, "fingerprint")),
        ),
        continuation=SimpleNamespace(
            resume=AsyncMock(return_value="delivery_uncertain")
        ),
        call_ledger=SimpleNamespace(
            load_by_record_id=AsyncMock(side_effect=[waiting_call, completed_call])
        ),
        observation_inbox=SimpleNamespace(
            list_due_for_call=AsyncMock(return_value=[terminal_inbox])
        ),
        observation_processor=SimpleNamespace(process=AsyncMock()),
    )
    router = DualRuntimeRouter(runtime=runtime)

    result = await router.route_hitl_answer(
        interaction_id="interaction-1",
        answers=[{"request_id": "q1", "user_input": "yes"}],
        responder_id="user-1",
        conversation_id="room-1",
    )

    assert result == "completed"
    assert runtime.call_ledger.load_by_record_id.await_count == 2
    runtime.observation_processor.process.assert_awaited_once_with(
        "terminal-with-artifacts"
    )


@pytest.mark.parametrize(
    ("pending_interaction_id", "interaction_revision"),
    [("interaction-2", 1), ("interaction-1", 2)],
)
async def test_follow_up_challenge_proves_continuation_delivery(
    pending_interaction_id, interaction_revision
):
    """A new parked round after the answer proves the answer reached the Agent."""
    spec = A2AInteractionSpec.model_validate(
        {
            "schema_version": 1,
            "interaction_id": "interaction-1",
            "questions": [
                {
                    "question_id": "q1",
                    "interaction_kind": "questionnaire",
                    "prompt": "Answer",
                    "answer_kind": "text",
                }
            ],
        }
    )
    route = HITLRouteSnapshotV2(
        orchestration_run_id="run-1",
        call_record_id="record-1",
        invocation_id="call-1",
        conversation_id="room-1",
        room_epoch=1,
        binding_id="binding-1",
        agent_id="agent-1",
        task_id="task-1",
        context_id="context-1",
        interaction_revision=1,
        interaction_fingerprint="fingerprint",
    )
    follow_up = SimpleNamespace(
        state="input_required",
        pending_interaction_id=pending_interaction_id,
        interaction_revision=interaction_revision,
        recent_observation_ids=[],
        answer_applied=None,
    )
    runtime = SimpleNamespace(
        run_store=SimpleNamespace(
            load=AsyncMock(return_value=SimpleNamespace(status="awaiting_user"))
        ),
        hitl_port=SimpleNamespace(
            is_published=AsyncMock(return_value=True),
            read_interaction=AsyncMock(return_value=(spec, route, "fingerprint")),
        ),
        continuation=SimpleNamespace(
            resume=AsyncMock(return_value="delivery_uncertain")
        ),
        call_ledger=SimpleNamespace(
            load_by_record_id=AsyncMock(return_value=follow_up)
        ),
        observation_inbox=SimpleNamespace(list_due_for_call=AsyncMock(return_value=[])),
        observation_processor=SimpleNamespace(process=AsyncMock()),
    )
    router = DualRuntimeRouter(runtime=runtime)

    result = await router.route_hitl_answer(
        interaction_id="interaction-1",
        answers=[{"request_id": "q1", "user_input": "yes"}],
        responder_id="user-1",
        conversation_id="room-1",
    )

    assert result == "input_required"


async def test_unproven_continuation_still_reports_delivery_uncertain():
    from approval.exceptions import HITLDeliveryUncertainError

    spec = interaction()
    route = HITLRouteSnapshotV2(
        orchestration_run_id="run-1",
        call_record_id="record-1",
        invocation_id="call-1",
        conversation_id="room-1",
        room_epoch=1,
        binding_id="binding-1",
        agent_id="agent-1",
        task_id="task-1",
        context_id="context-1",
        interaction_revision=1,
        interaction_fingerprint="fingerprint",
    )
    unproven = SimpleNamespace(
        state="delivery_uncertain",
        pending_interaction_id="interaction-1",
        interaction_revision=1,
        recent_observation_ids=[],
        answer_applied=SimpleNamespace(
            interaction_id="interaction-1", interaction_revision=1
        ),
    )
    runtime = SimpleNamespace(
        run_store=SimpleNamespace(
            load=AsyncMock(return_value=SimpleNamespace(status="awaiting_user"))
        ),
        hitl_port=SimpleNamespace(
            is_published=AsyncMock(return_value=True),
            read_interaction=AsyncMock(return_value=(spec, route, "fingerprint")),
        ),
        continuation=SimpleNamespace(
            resume=AsyncMock(return_value="delivery_uncertain")
        ),
        call_ledger=SimpleNamespace(load_by_record_id=AsyncMock(return_value=unproven)),
        observation_inbox=SimpleNamespace(list_due_for_call=AsyncMock(return_value=[])),
        observation_processor=SimpleNamespace(process=AsyncMock()),
    )
    router = DualRuntimeRouter(runtime=runtime)

    with pytest.raises(HITLDeliveryUncertainError):
        await router.route_hitl_answer(
            interaction_id="interaction-1",
            answers=[{"request_id": "q1", "user_input": "a"}],
            responder_id="user-1",
            conversation_id="room-1",
        )


async def test_hitl_wake_delivers_distinct_follow_up_interaction_to_kernel():
    runtime = SimpleNamespace(
        call_ledger=SimpleNamespace(
            load_by_record_id=AsyncMock(
                return_value=SimpleNamespace(
                    state="input_required",
                    pending_interaction_id="interaction-2",
                    recent_observation_ids=["observation-2"],
                )
            )
        ),
        observation_inbox=SimpleNamespace(list_due_for_call=AsyncMock(return_value=[])),
        observation_processor=SimpleNamespace(process=AsyncMock()),
    )

    await DualRuntimeRouter(runtime=runtime)._wake_after_hitl_resume(
        "record-1", answered_interaction_id="interaction-1"
    )

    runtime.observation_processor.process.assert_awaited_once_with("observation-2")


async def test_hitl_wake_inbox_read_failure_is_best_effort():
    runtime = SimpleNamespace(
        call_ledger=SimpleNamespace(
            load_by_record_id=AsyncMock(
                return_value=SimpleNamespace(
                    state="delivery_uncertain",
                    recent_observation_ids=[],
                )
            )
        ),
        observation_inbox=SimpleNamespace(
            list_due_for_call=AsyncMock(side_effect=RuntimeError("inbox unavailable"))
        ),
        observation_processor=SimpleNamespace(process=AsyncMock()),
    )

    await DualRuntimeRouter(runtime=runtime)._wake_after_hitl_resume("record-1")

    runtime.observation_processor.process.assert_not_awaited()


# -- A second question, and another pass inside its park (#350) --------------------

FIRST = "interaction-1"
SECOND = "interaction-2"


async def _asks_twice(
    *, kind: str = "questionnaire", observed_at: datetime | None = None
) -> Flow:
    """The first question is on the owner's card; its answer gets a second."""
    flow = await Flow.start(kinds=("policy_decision",))
    second = question_receipt(question_spec(SECOND), observation_id="ask-2")
    observation = interaction_observation(
        question_spec(SECOND, prompt="Which date?", kind=kind),
        observation_id="ask-2",
        observed_at=observed_at,
    )
    flow.agent.continuations.append(
        second.model_copy(update={"interaction_observation": observation})
    )
    return flow


async def _owner_answers_first(flow: Flow) -> None:
    await flow.router.route_hitl_answer(
        interaction_id=FIRST,
        answers=[{"request_id": "q1", "user_input": "Rome"}],
        responder_id="user-1",
        conversation_id="room-1",
    )


async def _assert_second_question_shown(
    flow: Flow, *, state: str = "input_required"
) -> None:
    """The Run took the second question, once, and its card is on the room."""
    for _ in range(3):
        await flow.cycle()
        await flow.drive()
    call = await flow.call()
    row = await flow.ingress.inbox.load("ask-2")
    seen = (call.state, call.pending_interaction_id, row.state, row.delivery_route)
    assert (await flow.entry()).processed_observation_ids.count("ask-2") == 1, seen
    assert seen == (state, SECOND, "completed", "observation_sink")
    assert (await flow.run()).status == "awaiting_user"
    cards = [
        record["payload_public"]["interaction_id"]
        for record in flow.of_kind("hitl_request")
    ]
    assert cards == [FIRST, SECOND]
    # The answer was sent once.
    assert [message.interaction_id for message in flow.agent.messages] == [FIRST]


@pytest.mark.parametrize("phase", [None, "calls", "observations"])
@pytest.mark.parametrize(
    ("kind", "state"),
    [("questionnaire", "input_required"), ("auth_challenge", "auth_required")],
)
async def test_a_second_question_reaches_the_run_with_a_recovery_pass_in_its_park(
    phase, kind, state
):
    flow = await _asks_twice(kind=kind)
    ran = []

    async def recovery_pass():
        await flow.recovery_pass_now(phase)
        ran.append(phase)

    if phase is not None:
        flow.during_park(SECOND, recovery_pass)

    await _owner_answers_first(flow)

    assert ran == ([phase] if phase else [])
    await _assert_second_question_shown(flow, state=state)


@pytest.mark.parametrize("phase", ["calls", "observations"])
async def test_a_second_question_observed_before_the_first_s_park_reaches_the_run(
    phase,
):
    """The clock stepped back between the two questions."""
    flow = await _asks_twice(observed_at=datetime.now(UTC) - timedelta(seconds=5))
    flow.during_park(SECOND, lambda: flow.recovery_pass_now(phase))

    await _owner_answers_first(flow)

    await _assert_second_question_shown(flow)


async def test_a_second_question_survives_a_crash_in_its_park():
    class Killed(BaseException):
        pass

    async def killed():
        raise Killed

    flow = await _asks_twice()
    flow.during_park(SECOND, killed)

    with pytest.raises(Killed):
        await _owner_answers_first(flow)

    await _assert_second_question_shown(flow)


async def test_a_second_question_is_not_held_by_a_lease_taken_in_its_park():
    """Another pass has the question's row when the park ends. The park marks
    the row over that claim, and the claim's 30-s lease must not stay on it."""
    flow = await _asks_twice()
    inbox = flow.ingress.inbox

    async def claim_the_row():
        row = await inbox.load("ask-2")
        now = datetime.now(UTC)
        assert await inbox.claim(
            "ask-2",
            expected_state_version=row.state_version,
            owner_id="a2a-observation",
            claim_token="another-pass",
            lease_expires_at=now + timedelta(seconds=30),
            claimed_at=now,
        )

    flow.during_park(SECOND, claim_the_row)

    await _owner_answers_first(flow)

    # The answer's own wake delivers it, with no recovery cycle.
    assert "ask-2" in (await flow.entry()).processed_observation_ids
    await flow.drive()
    await _assert_second_question_shown(flow)


async def test_the_first_question_s_row_is_dropped_inside_the_second_s_park():
    flow = await _asks_twice()
    inbox = flow.ingress.inbox
    row = await inbox.load("first-ask")
    reopened = row.model_copy(
        update={
            "state": "pending",
            "next_attempt_at": None,
            "state_version": row.state_version + 1,
        }
    )
    assert (
        await inbox.cas(reopened, expected_state_version=row.state_version)
        == "accepted"
    )
    outcomes = []

    async def process_the_first_row():
        outcomes.append(await flow.processor.process("first-ask"))

    flow.during_park(SECOND, process_the_first_row)

    await _owner_answers_first(flow)

    assert outcomes == ["accepted"]
    assert (await inbox.load("first-ask")).state == "completed"
    await _assert_second_question_shown(flow)


async def test_an_answered_question_read_again_after_working_changes_nothing():
    """The Agent acknowledges the answer, and a later poll still reads the
    answered question: its observation is applied already."""
    flow = await Flow.start(kinds=("policy_decision",))
    flow.agent.continuations.append(accepted_receipt())
    await _owner_answers_first(flow)
    before = await flow.call()
    assert before.state == "working"
    flow.agent.inspections.append(question_receipt(question_spec()))

    await flow.recover_one_call()

    after = await flow.call()
    assert after.state == "working"
    assert after.recent_observation_ids == before.recent_observation_ids
    assert after.parked_at == before.parked_at
    assert len(flow.of_kind("hitl_request")) == 1
    assert len(flow.agent.messages) == 1


async def test_a_reused_question_id_leaves_the_call_to_its_time_limit():
    """The Agent's second question has the first one's id and another text. It
    can never be stored, so the call waits for its limit, and no recovery
    cycle tries again."""
    flow = await Flow.start(kinds=("policy_decision",))
    reused = question_receipt(
        question_spec(FIRST, prompt="Other text"), observation_id="ask-2"
    )
    flow.agent.continuations.append(reused)
    create = AsyncMock(side_effect=flow.hitl.create_or_replay)
    flow.hitl.create_or_replay = create

    with pytest.raises(HITLConflictError):
        await _owner_answers_first(flow)

    call = await flow.call()
    assert (call.state, call.claim_owner) == ("continuation_pending", None)
    assert call.pending_interaction_id is None
    assert call.continuation_command is None
    for _ in range(4):
        await flow.continuation_phase()
        await flow.observations_phase()
        await flow.calls_phase()
    assert (await flow.call()).state == "continuation_pending"
    assert create.await_count == 1
    assert flow.agent.inspected == []

    started = (
        datetime.now(UTC) - flow.call_recovery.call_wait_ceiling - timedelta(hours=1)
    )
    snapshot = call.dispatch_snapshot.model_copy(update={"deadline_at": started})
    await flow.set_call(
        accepted_at=started, dispatch_snapshot=snapshot, next_attempt_at=None
    )
    await flow.recovery_pass_now("calls")
    assert (await flow.call()).state == "expired"


def test_v1_hitl_route_round_trips_unchanged():
    route = HITLRouteSnapshot(route="supervisor_run", orchestration_run_id="legacy-run")
    restored = TypeAdapter(HITLRouteSnapshotUnion).validate_json(
        route.model_dump_json()
    )
    assert restored == route
    assert restored.schema_version == 1


def test_v2_route_is_invocation_owned_and_rejects_provisional_aliases():
    route = HITLRouteSnapshotV2(
        orchestration_run_id="run-1",
        call_record_id="record-1",
        invocation_id="call-1",
        conversation_id="room-1",
        room_epoch=1,
        binding_id="binding-1",
        agent_id="agent-1",
        task_id="task-1",
        context_id="context-1",
        interaction_revision=1,
        interaction_fingerprint="fingerprint",
    )
    restored = TypeAdapter(HITLRouteSnapshotUnion).validate_json(
        route.model_dump_json()
    )
    assert restored == route
    assert route.fingerprint == restored.fingerprint
    with pytest.raises(ValidationError, match="authoritative"):
        route.model_copy(update={"task_id": "relay-pending-1"}).model_dump()
        HITLRouteSnapshotV2.model_validate(
            {**route.model_dump(), "task_id": "relay-pending-1"}
        )


async def test_typed_answers_validate_exact_question_inventory_and_replay():
    owner = InMemoryHITLApplicationPort()
    call = ledger_record().model_copy(
        update={"a2a_task_id": "task-1", "a2a_context_id": "context-1"}
    )
    spec = interaction()
    interaction_id = await owner.create_or_replay(
        call=call,
        interaction=spec,
        interaction_fingerprint="fingerprint",
    )
    assert owner.read_interaction_for_test(interaction_id) is None
    assert (
        await owner.activate(
            interaction_id,
            call_record_id=call.call_record_id,
            interaction_fingerprint="fingerprint",
        )
        == "accepted"
    )
    _, route, _ = owner.read_interaction_for_test(interaction_id)
    assert (
        await owner.publish(interaction_id, call_record_id=call.call_record_id)
        == "accepted"
    )
    assert len(await owner.get_published_interactions(call.conversation_id)) == 1
    answers = [
        HITLQuestionAnswer.model_validate(
            {
                "question_id": "q1",
                "answer": {"kind": "single_choice", "choice": "a"},
            }
        )
    ]
    first = await owner.answer(
        interaction_id=interaction_id,
        interaction_revision=1,
        route_fingerprint=route.fingerprint,
        answers=answers,
        authenticated_answerer_id="user-1",
        verified_auth_reference_digests=[],
        verified_auth_references=[],
    )
    replay = await owner.answer(
        interaction_id=interaction_id,
        interaction_revision=1,
        route_fingerprint=route.fingerprint,
        answers=answers,
        authenticated_answerer_id="user-1",
        verified_auth_reference_digests=[],
        verified_auth_references=[],
    )
    assert first == replay
    assert await owner.get_published_interactions(call.conversation_id) == []
    with pytest.raises(ValueError, match="inventory"):
        await owner.answer(
            interaction_id=interaction_id,
            interaction_revision=1,
            route_fingerprint=route.fingerprint,
            answers=[],
            authenticated_answerer_id="user-1",
            verified_auth_reference_digests=[],
            verified_auth_references=[],
        )


async def test_cas_losing_interaction_observation_is_not_published_under_winner_id():
    delivery = SimpleNamespace(emit_checked=AsyncMock())
    control = AsyncMock()
    coordinator = A2AContinuationCoordinator(
        ledger=SimpleNamespace(),
        bindings=SimpleNamespace(),
        hitl=SimpleNamespace(),
        room_epochs=SimpleNamespace(),
        authorization=SimpleNamespace(),
        auth_references=SimpleNamespace(),
        dispatch=SimpleNamespace(),
        observations=SimpleNamespace(mark_ledger_applied=AsyncMock()),
        inbox=SimpleNamespace(),
        hitl_delivery=delivery,
        run_store=SimpleNamespace(load=AsyncMock()),
        canonical_hitl_control=control,
    )
    persisted = ledger_record(run_id="run-1", call_id="call-1").model_copy(
        update={
            "state": "input_required",
            "pending_interaction_id": "interaction-winner",
            "interaction_fingerprint": "winner-fingerprint",
        }
    )
    observation = NormalizedA2AObservation(
        observation_id="observation-loser",
        call_record_id=persisted.call_record_id,
        source_kind="inspection",
        source_identity="inspection:loser",
        binding_scope=persisted.endpoint_scope_digest,
        event_kind="input_required",
        observed_at=datetime.now(UTC),
        interaction_spec=interaction().model_dump(mode="json"),
    )

    await coordinator._after_typed_park(
        persisted,
        observation,
        prior_interaction_id="interaction-winner",
    )

    coordinator.observations.mark_ledger_applied.assert_not_awaited()
    delivery.emit_checked.assert_not_awaited()
    control.assert_not_awaited()
    coordinator.run_store.load.assert_not_awaited()


@pytest.mark.asyncio
async def test_emit_hitl_request_events_close_the_canonical_turn_contract():
    emitted: list[object] = []
    delivery = SimpleNamespace(
        emit=AsyncMock(side_effect=lambda event: emitted.append(event) or True)
    )
    run = SimpleNamespace(
        request=SimpleNamespace(user_message_id="user-1"),
        client_request_id="cr-1",
        tool_batches=[
            SimpleNamespace(
                entries=[
                    SimpleNamespace(
                        call_id="call-1",
                        opaque_public_call_id="inv_travel_0001",
                    )
                ]
            )
        ],
        tool_catalog=SimpleNamespace(
            entries=[
                SimpleNamespace(
                    definition=SimpleNamespace(
                        name="agent_abc",
                        label="Travel Planner Agent - itinerary",
                    ),
                    agent_display_name="Travel Planner Agent",
                )
            ]
        ),
    )
    run_store = SimpleNamespace(load=AsyncMock(return_value=run))
    control = AsyncMock()
    record = ledger_record(run_id="run-1", call_id="call-1")

    await emit_hitl_request_events(
        record=record,
        interaction=interaction(),
        interaction_id="interaction-1",
        hitl_delivery=delivery,
        run_store=run_store,
        canonical_control=control,
    )

    assert len(emitted) == 1
    event = emitted[0]
    assert event.run_id == "run-1"
    assert event.message_id == "orchestrator:run-1:inv_travel_0001"
    assert event.related_user_message_id == "user-1"
    assert event.related_message_id is None
    assert event.agent_label == "Travel Planner Agent"
    assert event.agent_id is None
    assert event.source_step_id is None
    assert event.client_request_id == "cr-1"
    control.assert_awaited_once_with(
        "run_waiting_input",
        "run-1",
        "interaction-1",
        ["q1"],
    )


@pytest.mark.asyncio
async def test_canonical_hitl_request_stops_before_control_when_delivery_fails():
    delivery = SimpleNamespace(
        emit_checked=AsyncMock(return_value=DeliveryEmitStatus.FAILED)
    )
    run = SimpleNamespace(
        request=SimpleNamespace(user_message_id="user-1"),
        client_request_id="cr-1",
        tool_batches=[
            SimpleNamespace(
                entries=[
                    SimpleNamespace(
                        call_id="call-1",
                        opaque_public_call_id="inv_travel_0001",
                    )
                ]
            )
        ],
        tool_catalog=SimpleNamespace(
            entries=[
                SimpleNamespace(
                    definition=SimpleNamespace(
                        name="agent_abc", label="Travel Planner Agent"
                    ),
                    agent_display_name="Travel Planner Agent",
                )
            ]
        ),
    )
    control = AsyncMock()

    with pytest.raises(RuntimeError, match="not durably delivered"):
        await emit_hitl_request_events(
            record=ledger_record(run_id="run-1", call_id="call-1"),
            interaction=interaction(),
            interaction_id="interaction-1",
            hitl_delivery=delivery,
            run_store=SimpleNamespace(load=AsyncMock(return_value=run)),
            canonical_control=control,
        )

    control.assert_not_awaited()


@pytest.mark.asyncio
async def test_emit_hitl_resolved_events_precede_canonical_run_resume():
    emitted: list[object] = []
    delivery = SimpleNamespace(
        emit=AsyncMock(side_effect=lambda event: emitted.append(event) or True)
    )
    run = SimpleNamespace(
        status="running",
        request=SimpleNamespace(user_message_id="user-1"),
        client_request_id="cr-1",
        tool_batches=[
            SimpleNamespace(
                entries=[
                    SimpleNamespace(
                        call_id="call-1",
                        opaque_public_call_id="inv_travel_0001",
                    )
                ]
            )
        ],
    )
    run_store = SimpleNamespace(load=AsyncMock(return_value=run))
    order: list[str] = []

    async def control(*args):
        order.append("control")
        assert args == ("run_resumed", "run-1", "interaction-1", ["q1"])

    async def emit(event):
        emitted.append(event)
        order.append("response")
        return True

    delivery.emit.side_effect = emit
    await emit_hitl_resolved_events(
        record=ledger_record(run_id="run-1", call_id="call-1"),
        interaction=interaction(),
        interaction_id="interaction-1",
        status="responded",
        hitl_delivery=delivery,
        run_store=run_store,
        canonical_control=control,
        answer_ref="answer-digest",
    )

    assert order == ["response", "control"]
    assert emitted[0].run_id == "run-1"
    assert emitted[0].message_id == "orchestrator:run-1:inv_travel_0001"
    assert emitted[0].related_user_message_id == "user-1"
    assert emitted[0].answer_ref == "answer-digest"


@pytest.mark.asyncio
# The owner's cancel by default, or the session close's own cause.
@pytest.mark.parametrize("cause", [None, "room_closed"])
async def test_router_full_cancellation_claims_run_before_descendant_cleanup(cause):
    record = ledger_record(run_id="run-1", call_id="call-1").model_copy(
        update={"state": "input_required", "pending_interaction_id": "interaction-1"}
    )
    route = SimpleNamespace(
        orchestration_run_id="run-1",
        call_record_id=record.call_record_id,
        interaction_revision=1,
    )
    run = SimpleNamespace(
        run_id="run-1",
        conversation_id="room-1",
        status="running",
        state_version=1,
        cancellation_command_id=None,
        request=SimpleNamespace(user_message_id="user-1"),
        client_request_id="cr-1",
        tool_batches=[
            SimpleNamespace(
                entries=[
                    SimpleNamespace(
                        call_id="call-1", opaque_public_call_id="inv_travel_0001"
                    )
                ]
            )
        ],
    )
    canceling_run = SimpleNamespace(
        **{
            **run.__dict__,
            "status": "canceling",
            "state_version": 2,
            "cancellation_command_id": f"cancel:run-1:{cause or 'user_requested'}",
        }
    )
    order: list[str] = []

    claimed: list[tuple[str, str]] = []

    async def request_cancellation(*_args, **kwargs):
        claimed.append((kwargs["cause"], kwargs["command_id"]))
        order.append("cas")
        return SimpleNamespace(outcome="accepted", run=canceling_run)

    async def emit_checked(_event):
        order.append("hitl_response")
        return DeliveryEmitStatus.DELIVERED

    async def cancel_run(*_args, **_kwargs):
        order.append("cancel_calls")
        return {"call-1": "canceled"}

    async def signal_run_cancellation(*_args):
        order.append("signal")

    async def reconcile_cancellation(_run):
        order.append("reconcile")
        return SimpleNamespace(run=SimpleNamespace(status="canceled"))

    router = DualRuntimeRouter.__new__(DualRuntimeRouter)
    router._runtime = SimpleNamespace(
        hitl_port=SimpleNamespace(
            is_published=AsyncMock(return_value=True),
            get_eligible_interactions=AsyncMock(
                return_value=[(interaction(), route, "fingerprint")]
            ),
            abandon=AsyncMock(return_value="accepted"),
        ),
        hitl_delivery=SimpleNamespace(emit_checked=emit_checked),
        run_store=SimpleNamespace(
            load_by_user_message_id=AsyncMock(return_value=run),
            load=AsyncMock(return_value=canceling_run),
            request_cancellation=request_cancellation,
        ),
        call_ledger=SimpleNamespace(load_by_record_id=AsyncMock(return_value=record)),
        continuation=SimpleNamespace(canonical_hitl_control=AsyncMock()),
        cancellation_coordinator=SimpleNamespace(cancel_run=cancel_run),
        session_host=SimpleNamespace(
            signal_run_cancellation=signal_run_cancellation,
            reconcile_cancellation=reconcile_cancellation,
        ),
    )

    await router.route_cancellation_by_user_message(
        "user-1", reason="user:user-1", **({"cause": cause} if cause else {})
    )

    assert order == [
        "cas",
        "cancel_calls",
        "hitl_response",
        "reconcile",
        "signal",
    ]
    expected = cause or "user_requested"
    assert claimed == [(expected, f"cancel:run-1:{expected}")]


@pytest.mark.asyncio
# The owner's cancel by default, or the session close's own cause.
@pytest.mark.parametrize("cause", [None, "room_closed"])
async def test_router_direct_hitl_cancellation_aborts_the_owning_run(cause):
    record = ledger_record(run_id="run-1", call_id="call-1").model_copy(
        update={"state": "input_required", "pending_interaction_id": "interaction-1"}
    )
    route = SimpleNamespace(
        conversation_id="room-1",
        orchestration_run_id="run-1",
        call_record_id=record.call_record_id,
        interaction_revision=1,
    )
    run = SimpleNamespace(
        run_id="run-1",
        conversation_id="room-1",
        status="running",
        state_version=1,
        cancellation_command_id=None,
        request=SimpleNamespace(user_message_id="user-1"),
        client_request_id="cr-1",
        tool_batches=[
            SimpleNamespace(
                entries=[
                    SimpleNamespace(
                        call_id="call-1", opaque_public_call_id="inv_travel_0001"
                    )
                ]
            )
        ],
    )
    canceling_run = SimpleNamespace(
        **{
            **run.__dict__,
            "status": "canceling",
            "state_version": 2,
            "cancellation_command_id": f"cancel:run-1:{cause or 'user_requested'}",
        }
    )
    order: list[str] = []

    claimed: list[tuple[str, str]] = []

    async def request_cancellation(*_args, **kwargs):
        claimed.append((kwargs["cause"], kwargs["command_id"]))
        order.append("cas")
        return SimpleNamespace(outcome="accepted", run=canceling_run)

    async def emit_checked(_event):
        order.append("hitl_response")
        return DeliveryEmitStatus.DELIVERED

    async def cancel_run(*_args, **_kwargs):
        order.append("cancel_calls")
        return {"call-1": "canceled"}

    async def signal_run_cancellation(*_args):
        order.append("signal")

    async def reconcile_cancellation(_run):
        order.append("reconcile")
        return SimpleNamespace(run=SimpleNamespace(status="canceled"))

    router = DualRuntimeRouter.__new__(DualRuntimeRouter)
    router._runtime = SimpleNamespace(
        hitl_port=SimpleNamespace(
            is_published=AsyncMock(return_value=True),
            read_interaction=AsyncMock(
                return_value=(interaction(), route, "fingerprint")
            ),
            abandon=AsyncMock(return_value="accepted"),
        ),
        hitl_delivery=SimpleNamespace(emit_checked=emit_checked),
        run_store=SimpleNamespace(
            load=AsyncMock(return_value=run),
            request_cancellation=request_cancellation,
        ),
        call_ledger=SimpleNamespace(load_by_record_id=AsyncMock(return_value=record)),
        continuation=SimpleNamespace(canonical_hitl_control=AsyncMock()),
        cancellation_coordinator=SimpleNamespace(cancel_run=cancel_run),
        session_host=SimpleNamespace(
            signal_run_cancellation=signal_run_cancellation,
            reconcile_cancellation=reconcile_cancellation,
        ),
    )

    version = await router.cancel_hitl_interaction(
        conversation_id="room-1",
        interaction_id="interaction-1",
        expected_version=1,
        **({"cause": cause} if cause else {}),
    )

    assert version == 1
    assert order == [
        "cas",
        "cancel_calls",
        "hitl_response",
        "reconcile",
        "signal",
    ]
    expected = cause or "user_requested"
    assert claimed == [(expected, f"cancel:run-1:{expected}")]


@pytest.mark.asyncio
async def test_router_pending_hitl_uses_public_activity_message_id():
    record = ledger_record(run_id="run-1", call_id="call-1").model_copy(
        update={
            "state": "input_required",
            "pending_interaction_id": "interaction-1",
        }
    )
    router = DualRuntimeRouter.__new__(DualRuntimeRouter)
    router._runtime = SimpleNamespace(
        hitl_port=SimpleNamespace(
            is_published=AsyncMock(return_value=True),
            get_published_interactions=AsyncMock(
                return_value=[
                    (
                        interaction(),
                        SimpleNamespace(
                            orchestration_run_id="run-1",
                            call_record_id=record.call_record_id,
                            invocation_id="call-1",
                            agent_id="agent-1",
                            task_id="task-1",
                            context_id="context-1",
                            interaction_revision=1,
                        ),
                        "fingerprint",
                    )
                ]
            ),
        ),
        run_store=SimpleNamespace(
            load=AsyncMock(
                return_value=SimpleNamespace(
                    request=SimpleNamespace(user_message_id="user-1"),
                    client_request_id="cr-1",
                    tool_batches=[
                        SimpleNamespace(
                            entries=[
                                SimpleNamespace(
                                    call_id="call-1",
                                    opaque_public_call_id="inv_travel_0001",
                                )
                            ]
                        )
                    ],
                    tool_catalog=SimpleNamespace(
                        entries=[
                            SimpleNamespace(
                                definition=SimpleNamespace(
                                    name="agent_abc", label="Travel Planner Agent"
                                ),
                                agent_display_name="Travel Planner Agent",
                            )
                        ]
                    ),
                )
            )
        ),
        call_ledger=SimpleNamespace(load_by_record_id=AsyncMock(return_value=record)),
        public_secret_values=(),
    )

    pending = await router.get_pending_hitl("room-1")

    assert len(pending) == 1
    assert pending[0].message_id == "orchestrator:run-1:inv_travel_0001"
    assert pending[0].display_message_id == "orchestrator:run-1:inv_travel_0001"
    assert pending[0].agent_name == "Travel Planner Agent"
    # The stored kind travels, so a session decides from it and not from text.
    assert pending[0].interaction_kind == "questionnaire"
    assert pending[0].agent_id is None
    assert pending[0].source_step_id is None
    assert pending[0].a2a_task_id is None
    assert pending[0].a2a_context_id is None


async def _canonical_hitl_world():
    """A Run parked on a published Agent question, with every room row kept.

    Real acceptance, parking, publication and cancellation; only transport,
    provider and persistence are in-memory substitutes.
    """

    from common.dto.delivery import RunEventNotification
    from delivery.snapshot import RoomEventFold
    from delivery.translator import to_sse_frame
    from execution.adapters.session_host import RoomSessionHost
    from execution.orchestrator.a2a_runtime.cancellation import (
        A2ACancellationCoordinator,
    )
    from execution.orchestrator.a2a_runtime.catalog import FrozenToolCatalog
    from execution.orchestrator.a2a_runtime.models import A2ADispatchReceipt
    from execution.orchestrator.lifecycle import SessionEvent
    from execution.orchestrator.models import (
        FrozenToolCatalogEntry,
        FrozenToolCatalogSnapshot,
    )
    from execution.orchestrator.projection import (
        ProjectionOutboxWorker,
        SettlingProjectionDriver,
    )
    from execution.orchestrator.public_projection import (
        PublicProjectionTranslator,
        canonical_settlement_payload,
    )
    from tests._orchestrator_a2a_helpers import invocation
    from tests._orchestrator_helpers import NOW, FixedClock, NeverCancelled
    from tests._reply_harness import AnyPrepared
    from tests.test_orchestrator_a2a_runtime import setup
    from tests.test_orchestrator_passthrough import make_passthrough_run

    a2a, ledger, _, dispatch, _ = await setup()
    resolved = invocation().tool
    catalog = FrozenToolCatalogSnapshot(
        catalog_id="catalog-1",
        entries=[
            FrozenToolCatalogEntry(
                definition=resolved.definition,
                binding=resolved.binding,
                agent_display_name="Agent",
            )
        ],
        created_at=NOW,
    )
    run = make_passthrough_run()
    run = run.model_copy(update={"tool_catalog": catalog})
    dispatch.receipt = A2ADispatchReceipt(
        outcome="interaction",
        task_id="task-1",
        context_id="context-1",
        interaction_observation=NormalizedA2AObservation(
            observation_id="typed-input",
            source_kind="direct",
            source_identity="direct:typed-input",
            binding_scope="endpoint",
            event_kind="input_required",
            observed_at=NOW,
            task_id="task-1",
            context_id="context-1",
            interaction_spec=interaction().model_dump(mode="json"),
        ),
    )
    a2a.prepared_reader = AnyPrepared()
    store = await stored(run)
    kernel = build_kernel(
        store,
        tool_runtime=a2a,
        tool_catalog=FrozenToolCatalog(catalog),
        projection_driver=SettlingProjectionDriver(store),
    )
    a2a.run_store = store
    records = []
    translator = PublicProjectionTranslator()

    async def emit_checked(event):
        frame = to_sse_frame(event, timestamp=NOW, room_seq=len(records) + 1)
        records.append(
            {
                "room_id": frame["conversation_id"],
                "room_seq": len(records) + 1,
                "kind": frame["type"],
                "ts": frame["timestamp"],
                "payload_public": frame["data"],
            }
        )
        return DeliveryEmitStatus.DELIVERED

    async def listener(event):
        projected = translator.translate(event, catalog=catalog)
        if projected is not None:
            await emit_checked(
                RunEventNotification(
                    conversation_id=run.conversation_id,
                    event_id=projected.event_id,
                    run_id=run.run_id,
                    seq=projected.seq,
                    run_event_type=projected.kind,
                    payload=projected.payload,
                    correlation_id=run.client_request_id,
                )
            )

    async def lifecycle(event_type, current, payload):
        await listener(
            SessionEvent(
                event_type=event_type,
                session_id=current.session_id,
                run_id=current.run_id,
                causation_id=current.request.user_message_id,
                sequence=current.state_version,
                timestamp=NOW,
                payload=payload,
                conversation_id=current.conversation_id,
                user_message_id=current.request.user_message_id,
                client_request_id=current.client_request_id,
            )
        )

    async def control(kind, run_id, interaction_id, request_ids):
        await emit_checked(
            RunEventNotification(
                conversation_id=run.conversation_id,
                event_id=f"public:{run_id}:{kind}:{interaction_id}",
                run_id=run_id,
                seq=len(records) + 1,
                run_event_type=kind,
                payload={
                    "interaction_id": interaction_id,
                    "request_ids": request_ids,
                    "requested_at": NOW,
                },
                correlation_id=run.client_request_id,
            )
        )

    a2a.hitl_delivery = SimpleNamespace(emit_checked=emit_checked)
    a2a.canonical_hitl_control = control
    kernel.canonical_event_reader = AsyncMock(side_effect=lambda *_: list(records))
    await lifecycle("run_started", run, {"mode": "passthrough"})
    waiting = await kernel.run(run.run_id, signal=NeverCancelled(), lifecycle=lifecycle)
    assert waiting.outcome == "awaiting_user"
    call_id = waiting.run.tool_batches[0].entries[0].call_id
    child = await ledger.load(run.run_id, call_id)
    assert child.state == "input_required"
    assert len(await a2a.hitl.get_published_interactions(run.conversation_id)) == 1
    waiting_fold = RoomEventFold()
    for record in records:
        assert waiting_fold.apply(record), record
    assert waiting_fold.state(room_seq=len(records))["turns"][0]["state"] == (
        "awaiting_input"
    )

    host = RoomSessionHost(
        kernel_factory=lambda _: kernel,
        run_store=store,
        epoch_store=a2a.room_epochs,
        listener=listener,
        clock=FixedClock(),
    )
    coordinator = A2ACancellationCoordinator(
        ledger=ledger,
        room_epochs=a2a.room_epochs,
        dispatch=dispatch,
        observations=a2a.observations,
        hitl=a2a.hitl,
    )
    router = DualRuntimeRouter(
        runtime=SimpleNamespace(
            hitl_port=a2a.hitl,
            hitl_delivery=a2a.hitl_delivery,
            run_store=store,
            call_ledger=ledger,
            continuation=SimpleNamespace(canonical_hitl_control=control),
            cancellation_coordinator=coordinator,
            session_host=host,
        )
    )

    async def project_terminal_status(_intent, current):
        await emit_checked(
            RunEventNotification(
                conversation_id=current.conversation_id,
                event_id=f"public:{current.run_id}:run_settled",
                run_id=current.run_id,
                seq=current.state_version,
                run_event_type="run_settled",
                payload=canonical_settlement_payload(current),
                correlation_id=current.client_request_id,
            )
        )
        return "accepted"

    worker = ProjectionOutboxWorker(
        run_store=store,
        projectors={
            "append_orchestrator_event": AsyncMock(return_value="accepted"),
            "project_terminal_run_status": project_terminal_status,
        },
    )
    return SimpleNamespace(
        run=run,
        call_id=call_id,
        a2a=a2a,
        ledger=ledger,
        dispatch=dispatch,
        store=store,
        records=records,
        host=host,
        coordinator=coordinator,
        router=router,
        worker=worker,
        now=NOW,
    )


def _record_kinds(records: list[dict]) -> list[str]:
    return [
        record["payload_public"].get("type", record["kind"])
        if record["kind"] == "run_event"
        else record["kind"]
        for record in records
    ]


def _fold_from_scratch(records: list[dict]) -> dict:
    from delivery.snapshot import RoomEventFold

    fold = RoomEventFold()
    for record in records:
        assert fold.apply(record), record
    return fold.state(room_seq=len(records))


@pytest.mark.asyncio
async def test_hitl_cancel_produces_complete_foldable_canonical_snapshot():
    world = await _canonical_hitl_world()
    run, a2a, ledger, store = world.run, world.a2a, world.ledger, world.store
    records = world.records
    assert (
        await world.router.cancel_hitl_interaction(
            conversation_id=run.conversation_id,
            interaction_id="interaction-1",
            expected_version=1,
        )
        == 1
    )
    terminal = await store.load(run.run_id)
    assert terminal.status == "canceled"
    assert (await ledger.load(run.run_id, world.call_id)).state == "canceled"
    assert a2a.hitl.is_abandoned_for_test("interaction-1")
    assert await a2a.hitl.get_eligible_interactions(run.conversation_id) == []
    assert all(
        entry.state == "terminal" and entry.public_terminal_emitted
        for batch in terminal.tool_batches
        for entry in batch.entries
    )

    worker = world.worker
    assert await worker.run_once(due_at=world.now) == 2
    assert (await store.load(run.run_id)).projection_state == "settled"
    assert await worker.run_once(due_at=world.now) == 0

    # Fold the actual newly emitted history from scratch, as refresh does.
    snapshot = _fold_from_scratch(records)
    turn = snapshot["turns"][0]
    assert turn["state"] == "canceled"
    assert turn["active_interaction_id"] is None
    assert turn["hitl_interactions"][0]["state"] == "canceled"
    assert turn["hitl_interactions"][0]["requests"][0]["status"] == "canceled"
    assert turn["internal_turns"][0]["status"] == "aborted"
    assert [item["status"] for item in turn["activity"] if item["kind"] == "tool"] == [
        "canceled",
        "canceled",
    ]
    assert turn["terminal_code"] == "user_requested"
    closure = [
        record["payload_public"].get("type", record["kind"])
        for record in records
        if record["kind"] == "hitl_response"
        or record["payload_public"].get("type")
        in {"tool_execution_end", "turn_end", "run_settled"}
    ]
    assert closure == [
        "hitl_response",
        "tool_execution_end",
        "tool_execution_end",
        "turn_end",
        "run_settled",
    ]
    assert len(world.dispatch.commands) == 1


# The rows a Stop of a Run parked on a shown Agent question writes today. No
# hitl_response closes the question: the finalizer abandons it and publishes
# nothing, and Stop's own HITL cleanup finds no eligible interaction left.
STOP_WITH_SHOWN_QUESTION_KINDS = [
    "run_started",
    "turn_start",
    "message_start",
    "message_end",
    "tool_execution_start",
    "tool_execution_update",
    "model_decision",
    "message_start",
    "message_end",
    "hitl_request",
    "run_waiting_input",
    "tool_execution_start",
    "model_decision",
    "tool_execution_update",
    "tool_execution_end",
    "tool_execution_end",
    "turn_end",
    "run_settled",
]


async def _assert_settled_with_shown_question(world, *, cancellation_code: str):
    run, records = world.run, world.records
    assert (await world.store.load(run.run_id)).status == "canceled"
    assert await world.worker.run_once(due_at=world.now) == 2
    assert await world.worker.run_once(due_at=world.now) == 0
    kinds = _record_kinds(records)
    assert kinds.count("run_settled") == 1
    assert "hitl_response" not in kinds
    snapshot = _fold_from_scratch(records)
    (turn,) = snapshot["turns"]
    assert turn["state"] == "canceled"
    assert turn["terminal_code"] == cancellation_code
    assert turn["active_interaction_id"] is None
    # The question stays as it was shown; nothing answered or closed it.
    assert turn["hitl_interactions"][0]["state"] == "awaiting_input"
    return kinds


@pytest.mark.asyncio
async def test_stop_with_a_shown_agent_question_settles():
    world = await _canonical_hitl_world()

    ack = await world.router.route_cancellation_by_user_message(
        world.run.request.user_message_id, reason="user_requested"
    )

    assert ack.status == "canceled"
    await _assert_settled_with_shown_question(world, cancellation_code="user_requested")


@pytest.mark.asyncio
async def test_stop_with_a_shown_agent_question_writes_todays_rows():
    world = await _canonical_hitl_world()
    await world.router.route_cancellation_by_user_message(
        world.run.request.user_message_id, reason="user_requested"
    )
    assert await world.worker.run_once(due_at=world.now) == 2

    assert _record_kinds(world.records) == STOP_WITH_SHOWN_QUESTION_KINDS


@pytest.mark.asyncio
async def test_recovery_cancel_steps_with_a_shown_agent_question_settle():
    # This runs the steps of recovery's canceling branch directly, in its
    # order. The real recovery_cycle is not covered here: not its claim, its
    # lease wrapper, its supervisor cleanup (this world holds no approval
    # rows) or its signal to the hosted Run.
    from execution.orchestrator_routing import request_run_cancellation

    world = await _canonical_hitl_world()
    run = await world.store.load(world.run.run_id)
    run = await request_run_cancellation(world.store, run, cause="shutdown")
    assert run.status == "canceling"

    await world.coordinator.cancel_run(
        run.run_id, reason="cancellation_recovery", notify_remote=True
    )
    await world.host.reconcile_cancellation(run)

    kinds = await _assert_settled_with_shown_question(
        world, cancellation_code="shutdown"
    )
    assert kinds == STOP_WITH_SHOWN_QUESTION_KINDS


# -- An inbox cancel that races the recovery claim ---------------------------


def _race_a_recovery_claim(world, *, claim_before: str | None) -> None:
    """Let a recovery pass claim the Run right before one kernel write.

    With ``claim_before`` the claim lands right before the kernel's first write
    whose command starts with it (its first checkpoint, ``terminate-intent``,
    or its terminal write, ``terminate:canceled``), as the recovery tick can
    once a cancel made the Run's cancellation claim due. The claimed Run is
    kept in ``world.claims``; ``world.signal`` records the session signals.
    """
    store = world.store
    world.claims = []
    original = store.cas_mutate

    async def cas_mutate(candidate, *, expected_state_version, command_id):
        if (
            claim_before is not None
            and not world.claims
            and command_id.startswith(claim_before)
        ):
            current = await store.load(candidate.run_id)
            claimed = await store.claim_recovery(
                candidate.run_id,
                expected_state_version=current.state_version,
                owner_id="recovery-pass",
                lease_expires_at=world.now + timedelta(seconds=60),
                claimed_at=world.now,
            )
            assert claimed.outcome == "accepted"
            world.claims.append(claimed.run)
        return await original(
            candidate,
            expected_state_version=expected_state_version,
            command_id=command_id,
        )

    store.cas_mutate = cas_mutate
    world.signal = AsyncMock(wraps=world.host.signal_run_cancellation)
    world.host.signal_run_cancellation = world.signal


async def _finish_as_the_recovery_pass(world) -> None:
    """Run the canceling steps of the recovery pass that claimed the Run.

    In recovery's order, under its lease. The real recovery_cycle is not
    covered: not its due query, its supervisor cleanup or its release.
    """
    from orchestrator_composition import _run_with_recovery_lease

    (claimed,) = world.claims
    await world.coordinator.cancel_run(
        claimed.run_id, reason="cancellation_recovery", notify_remote=True
    )
    await _run_with_recovery_lease(
        run_store=world.store,
        run_id=claimed.run_id,
        owner_id="recovery-pass",
        work=world.host.reconcile_cancellation(claimed),
        lease_duration=timedelta(seconds=60),
        renew_interval_seconds=20,
    )
    await world.host.signal_run_cancellation(claimed, claimed.cancellation_command_id)


async def _inbox_cancel_world(*, claim_before: str | None):
    """A canceling Run whose inbox cancel reaches the container terminalizer.

    The inbox cancel of an approval-owned question (a supervisor or check-rule
    question) settles its Run through ``terminalize_canonical_hitl_run``; this
    world's parked Agent question stands in for that question's Run.
    """
    from execution.orchestrator_routing import request_run_cancellation

    world = await _canonical_hitl_world()
    run = await request_run_cancellation(
        world.store, await world.store.load(world.run.run_id), cause="user_requested"
    )
    assert run.status == "canceling"
    _race_a_recovery_claim(world, claim_before=claim_before)
    world.runtime = SimpleNamespace(
        run_store=world.store,
        cancellation_coordinator=world.coordinator,
        session_host=world.host,
    )
    return world


async def _inbox_cancel(world) -> bool:
    from container import terminalize_canonical_hitl_run

    return await terminalize_canonical_hitl_run(
        world.runtime,
        SimpleNamespace(orchestration_run_id=world.run.run_id, request_id="hitl-1"),
        terminal_status="canceled",
        reason="The owner canceled the question",
        session_listener=AsyncMock(),
    )


@pytest.mark.asyncio
async def test_inbox_cancel_without_a_racing_claim_settles_the_run():
    world = await _inbox_cancel_world(claim_before=None)

    assert await _inbox_cancel(world) is True

    assert world.claims == []
    run = await world.store.load(world.run.run_id)
    world.signal.assert_awaited_once_with(ANY, run.cancellation_command_id)
    await _assert_settled_with_shown_question(world, cancellation_code="user_requested")


@pytest.mark.asyncio
@pytest.mark.parametrize("claim_before", ["terminate-intent", "terminate:canceled"])
async def test_inbox_cancel_leaves_a_racing_cancel_to_recovery(claim_before):
    world = await _inbox_cancel_world(claim_before=claim_before)

    assert await _inbox_cancel(world) is True

    (claimed,) = world.claims
    current = await world.store.load(world.run.run_id)
    assert current.status == "canceling"
    assert current.recovery_claim.owner_id == "recovery-pass"
    world.signal.assert_not_awaited()

    await _finish_as_the_recovery_pass(world)

    world.signal.assert_awaited_once_with(claimed, claimed.cancellation_command_id)
    await _assert_settled_with_shown_question(world, cancellation_code="user_requested")


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery_finishes", [False, True])
async def test_inbox_cancel_replays_a_checkpoint_after_recovery_advanced(
    recovery_finishes,
):
    """Mongo replays the latest Run, not the snapshot at the requested write."""
    from dataclasses import replace

    from tests._rule_ask_helpers import ProcessDied

    world = await _canonical_hitl_world()
    store = world.store
    original = store.cas_mutate
    raced = False

    async def race(candidate, *, expected_state_version, command_id):
        nonlocal raced
        closing = command_id.startswith("public-close-tool:")
        if closing and not raced:
            raced = True
            current = await store.load(candidate.run_id)
            if recovery_finishes:
                await world.host.reconcile_cancellation(current)
            else:
                with pytest.raises(ProcessDied):
                    await world.host.reconcile_cancellation(current)
        result = await original(
            candidate,
            expected_state_version=expected_state_version,
            command_id=command_id,
        )
        if result.outcome == "replayed":
            return replace(result, run=await store.load(candidate.run_id))
        if closing and not recovery_finishes and world.call_id not in command_id:
            # The surface result is durable, but its public end is not.
            raise ProcessDied
        return result

    store.cas_mutate = race
    assert (
        await world.router.cancel_hitl_interaction(
            conversation_id=world.run.conversation_id,
            interaction_id="interaction-1",
            expected_version=1,
        )
        == 1
    )
    assert raced
    current = await store.load(world.run.run_id)
    if not recovery_finishes:
        assert current.status == "canceling"
        await world.host.reconcile_cancellation(current)

    assert (await store.load(world.run.run_id)).status == "canceled"
    assert await world.worker.run_once(due_at=world.now) == 2
    (turn,) = _fold_from_scratch(world.records)["turns"]
    assert turn["state"] == "canceled"
    assert turn["active_interaction_id"] is None
    kinds = _record_kinds(world.records)
    assert kinds.count("tool_execution_end") == 2
    assert kinds.count("run_settled") == 1
    assert kinds.index("hitl_response") < kinds.index("run_settled")


@pytest.mark.asyncio
async def test_stop_racing_a_recovery_claim_at_the_terminal_write_is_pending():
    # Stop treats any failure to settle as pending and leaves the Run to
    # recovery; a race at the terminal write is one of them.
    world = await _canonical_hitl_world()
    _race_a_recovery_claim(world, claim_before="terminate:canceled")

    ack = await world.router.route_cancellation_by_user_message(
        world.run.request.user_message_id, reason="user_requested"
    )

    assert ack.status == "cancellation_pending"
    assert len(world.claims) == 1
    assert (await world.store.load(world.run.run_id)).status == "canceling"
    world.signal.assert_not_awaited()

    await _finish_as_the_recovery_pass(world)

    await _assert_settled_with_shown_question(world, cancellation_code="user_requested")


@pytest.mark.asyncio
@pytest.mark.parametrize("claim_before", ["terminate-intent", "terminate:canceled"])
async def test_agent_question_cancel_leaves_a_racing_cancel_to_recovery(
    claim_before, caplog
):
    world = await _canonical_hitl_world()
    run = world.run
    _race_a_recovery_claim(world, claim_before=claim_before)

    # The answer is today's success: the interaction is canceled.
    assert (
        await world.router.cancel_hitl_interaction(
            conversation_id=run.conversation_id,
            interaction_id="interaction-1",
            expected_version=1,
        )
        == 1
    )

    assert len(world.claims) == 1
    assert world.a2a.hitl.is_abandoned_for_test("interaction-1")
    current = await world.store.load(run.run_id)
    assert current.status == "canceling"
    assert current.recovery_claim.owner_id == "recovery-pass"
    world.signal.assert_not_awaited()
    assert [
        record.getMessage()
        for record in caplog.records
        if record.getMessage() == "run_cancellation_reconciliation_deferred"
    ] == ["run_cancellation_reconciliation_deferred"]

    await _finish_as_the_recovery_pass(world)

    (claimed,) = world.claims
    world.signal.assert_awaited_once_with(claimed, claimed.cancellation_command_id)
    assert (await world.store.load(run.run_id)).status == "canceled"
    assert await world.worker.run_once(due_at=world.now) == 2
    assert await world.worker.run_once(due_at=world.now) == 0
    (turn,) = _fold_from_scratch(world.records)["turns"]
    assert turn["state"] == "canceled"
    assert turn["terminal_code"] == "user_requested"
    assert turn["active_interaction_id"] is None


# -- The owner fence on a Run with held kinds --------------------------------


def _held_run(*, surface_state: str = "pending", status: str = "running"):
    return SimpleNamespace(
        run_id="run-1",
        conversation_id="room-1",
        status=status,
        state_version=1,
        cancellation_command_id=None,
        request=SimpleNamespace(
            user_message_id="user-1",
            client_question_kinds=["questionnaire", "policy_decision"],
        ),
        client_request_id="cr-1",
        recovery_claim=SimpleNamespace(owner_id=None),
        tool_batches=[
            SimpleNamespace(
                entries=[
                    SimpleNamespace(
                        call_id="call-surface",
                        tool_name="surface_agent_questions",
                        state=surface_state,
                        interaction_id="interaction-1",
                        opaque_public_call_id=(
                            "public-surface" if surface_state == "terminal" else None
                        ),
                        buffered_terminal_result=None,
                    )
                ]
            )
        ],
    )


def _owner_fence_router(run, *, published: bool, resume=None):
    route = HITLRouteSnapshotV2(
        orchestration_run_id="run-1",
        call_record_id="record-1",
        invocation_id="call-1",
        conversation_id="room-1",
        room_epoch=1,
        binding_id="binding-1",
        agent_id="agent-1",
        task_id="task-1",
        context_id="context-1",
        interaction_revision=1,
        interaction_fingerprint="fingerprint",
    )
    runtime = SimpleNamespace(
        hitl_port=SimpleNamespace(
            is_published=AsyncMock(return_value=published),
            read_interaction=AsyncMock(
                return_value=(interaction(), route, "fingerprint")
            ),
            abandon=AsyncMock(return_value="accepted"),
            get_published_interactions=AsyncMock(return_value=[]),
        ),
        run_store=SimpleNamespace(
            load=AsyncMock(return_value=run),
            request_cancellation=AsyncMock(
                return_value=SimpleNamespace(outcome="accepted", run=run)
            ),
        ),
        continuation=SimpleNamespace(
            resume=resume or AsyncMock(return_value="input_required"),
            canonical_hitl_control=AsyncMock(),
        ),
        call_ledger=SimpleNamespace(
            load_by_record_id=AsyncMock(
                return_value=SimpleNamespace(
                    state="input_required",
                    pending_interaction_id="interaction-1",
                    interaction_revision=1,
                    recent_observation_ids=[],
                )
            )
        ),
        observation_processor=SimpleNamespace(process=AsyncMock()),
        cancellation_coordinator=SimpleNamespace(cancel_run=AsyncMock(return_value={})),
        session_host=SimpleNamespace(
            reconcile_cancellation=AsyncMock(),
            signal_run_cancellation=AsyncMock(),
        ),
    )
    return DualRuntimeRouter(runtime=runtime), runtime


@pytest.mark.asyncio
async def test_the_owner_cannot_answer_a_pending_unpublished_held_question():
    run = _held_run(surface_state="pending")
    router, runtime = _owner_fence_router(run, published=True)

    with pytest.raises(HITLConflictError):
        await router.route_hitl_answer(
            interaction_id="interaction-1",
            answers=[{"request_id": "q1", "user_input": "a"}],
            responder_id="owner-1",
            conversation_id="room-1",
        )

    runtime.continuation.resume.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_owner_cannot_answer_an_unpublished_held_question():
    run = _held_run(surface_state="input_required")
    router, runtime = _owner_fence_router(run, published=False)

    with pytest.raises(HITLConflictError):
        await router.route_hitl_answer(
            interaction_id="interaction-1",
            answers=[{"request_id": "q1", "user_input": "a"}],
            responder_id="owner-1",
            conversation_id="room-1",
        )

    runtime.continuation.resume.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_owner_cannot_cancel_an_unpublished_held_question():
    run = _held_run(surface_state="input_required")
    router, runtime = _owner_fence_router(run, published=False)

    with pytest.raises(HITLConflictError):
        await router.cancel_hitl_interaction(
            conversation_id="room-1",
            interaction_id="interaction-1",
            expected_version=1,
        )

    runtime.run_store.request_cancellation.assert_not_awaited()
    runtime.cancellation_coordinator.cancel_run.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_published_answered_question_replays_without_get_published_interactions():
    run = _held_run(surface_state="terminal")
    router, runtime = _owner_fence_router(run, published=True)

    state = await router.route_hitl_answer(
        interaction_id="interaction-1",
        answers=[{"request_id": "q1", "user_input": "a"}],
        responder_id="owner-1",
        conversation_id="room-1",
    )

    assert state == "input_required"
    runtime.continuation.resume.assert_awaited_once()
    runtime.hitl_port.get_published_interactions.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_first_answer_wins_between_a_client_and_the_owner():
    run = _held_run(surface_state="terminal")
    calls = 0

    async def resume(**_kwargs):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise HITLConflictError("first answer won")
        return "input_required"

    router, _runtime = _owner_fence_router(run, published=True, resume=resume)

    first = await router.route_hitl_answer(
        interaction_id="interaction-1",
        answers=[{"request_id": "q1", "user_input": "a"}],
        responder_id="client-1",
        conversation_id="room-1",
        answered_by_client_id="client-1",
    )
    with pytest.raises(HITLConflictError):
        await router.route_hitl_answer(
            interaction_id="interaction-1",
            answers=[{"request_id": "q1", "user_input": "a"}],
            responder_id="owner-1",
            conversation_id="room-1",
        )

    assert first == "input_required"
