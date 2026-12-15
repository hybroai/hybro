"""Execution's client answer: typed items, pass-then-answer and outcomes."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from approval.exceptions import HITLDeliveryUncertainError
from common.dto.hitl import (
    A2AInteractionSpec,
    ClientAnswerItem,
    HITLAnswerKind,
    HITLInteractionKind,
    HITLQuestionAnswer,
    HITLQuestionSpec,
    HITLTextAnswer,
)
from execution.model_loop import model_loop_for
from execution.orchestrator.a2a_runtime.errors import (
    RecoverableAdapterError,
    RecoverableCheckpointError,
)
from execution.orchestrator.a2a_runtime.observations import (
    RunAddressedToolObservationSink,
)
from execution.orchestrator.kernel import OrchestratorKernel
from execution.orchestrator.run_state import KernelCancellationPending
from execution.orchestrator_routing import DualRuntimeRouter
from tests._orchestrator_helpers import FixedClock, FixedIDs, NeverCancelled
from tests._parked_claim import ParkedClaim
from tests.orchestrator_harness.a2a_in_memory import InMemoryHITLApplicationPort
from tests.orchestrator_harness.fake_tools import RecordingFakeToolRuntime
from tests.orchestrator_harness.in_memory import (
    InMemoryOrchestratorRunStore,
    InMemoryProjectionDriver,
)
from tests.test_execution_client_action_flow import (
    CALL_RECORD_ID,
    INTERACTION_ID,
    Sink,
    _make_facade,
    _run,
)
from tests.test_orchestrator_a2a_hitl_recovery_auth import (
    questionnaire_answers,
    setup_waiting,
)

NOW = datetime.now(UTC)


def _spec(*questions: HITLQuestionSpec) -> A2AInteractionSpec:
    return A2AInteractionSpec(
        schema_version=1,
        interaction_id=INTERACTION_ID,
        questions=list(questions),
    )


def _text_spec() -> A2AInteractionSpec:
    return _spec(
        HITLQuestionSpec(
            question_id="q-1",
            interaction_kind=HITLInteractionKind.QUESTIONNAIRE,
            prompt="Which date?",
            answer_kind=HITLAnswerKind.TEXT,
        )
    )


def _choice_spec(*, choices: list[str] | None = None) -> A2AInteractionSpec:
    return _spec(
        HITLQuestionSpec(
            question_id="q-1",
            interaction_kind=HITLInteractionKind.QUESTIONNAIRE,
            prompt="Which date?",
            answer_kind=HITLAnswerKind.SINGLE_CHOICE,
            choices=choices or ["2026-12-07", "2026-12-08"],
        )
    )


def _policy_spec() -> A2AInteractionSpec:
    return _spec(
        HITLQuestionSpec(
            question_id="q-1",
            interaction_kind=HITLInteractionKind.POLICY_DECISION,
            prompt="May I pay?",
            answer_kind=HITLAnswerKind.POLICY_DECISION,
        )
    )


def _sign_in_spec() -> A2AInteractionSpec:
    return _spec(
        HITLQuestionSpec(
            question_id="q-1",
            interaction_kind=HITLInteractionKind.AUTH_CHALLENGE,
            prompt="Sign in",
            answer_kind=HITLAnswerKind.AUTHORIZATION_RESULT,
        )
    )


def _call(run, spec: A2AInteractionSpec):
    return SimpleNamespace(
        run_id=run.run_id,
        call_record_id=CALL_RECORD_ID,
        invocation_id="call-1",
        conversation_id="room-1",
        room_epoch=1,
        binding_id="binding-1",
        agent_id="agent-1",
        a2a_task_id=None,
        a2a_context_id=None,
        state="input_required",
        pending_interaction_id=INTERACTION_ID,
        interaction_fingerprint="fp:inter",
        tool_name="agent_travel",
    )


async def _hitl(run, spec: A2AInteractionSpec, *, publish: bool = False):
    hitl = InMemoryHITLApplicationPort()
    await hitl.create_or_replay(
        call=_call(run, spec),
        interaction=spec,
        interaction_fingerprint="fp:inter",
    )
    if publish:
        await hitl.publish(INTERACTION_ID, call_record_id=CALL_RECORD_ID)
    return hitl


def _apply(store) -> None:
    def deliver(run_id, observation):
        run = store.runs[run_id]
        entry = (
            run.tool_batches[0]
            .entries[0]
            .model_copy(
                update={
                    "processed_observation_ids": [
                        *run.tool_batches[0].entries[0].processed_observation_ids,
                        observation.observation_id,
                    ]
                }
            )
        )
        batch = run.tool_batches[0].model_copy(update={"entries": [entry]})
        batches = list(run.tool_batches)
        batches[0] = batch
        store.runs[run_id] = run.model_copy(update={"tool_batches": batches})

    return deliver


class Continuation(ParkedClaim):
    def __init__(self, *, order=None, result="working", error=None) -> None:
        super().__init__()
        self.order = order
        self.result = result
        self.error = error
        self.calls: list[dict] = []

    async def resume(self, **kwargs):
        self.calls.append(kwargs)
        if self.order is not None:
            self.order.append("answer")
        if self.error is not None:
            raise self.error
        return self.result


class RecordingContinuation(Continuation):
    """Write the answer through the HITL port, as the real resume does."""

    def __init__(self, hitl):
        super().__init__()
        self.hitl = hitl

    async def resume(self, **kwargs):
        self.calls.append(kwargs)
        stored = await self.hitl.read_stored_interaction(INTERACTION_ID)
        assert stored is not None
        _spec, route, _fingerprint = stored
        await self.hitl.answer(
            interaction_id=INTERACTION_ID,
            interaction_revision=kwargs["interaction_revision"],
            route_fingerprint=kwargs["route_fingerprint"],
            answers=kwargs["answers"],
            authenticated_answerer_id=kwargs["authenticated_answerer_id"],
            answered_by_client_id=kwargs["answered_by_client_id"],
            answered_by_person=kwargs["answered_by_person"],
            verified_auth_reference_digests=[],
            verified_auth_references=[],
        )
        return "working"


class FailingRecordingContinuation(RecordingContinuation):
    """Record the answer, then fail its first delivery attempt."""

    def __init__(self, hitl):
        super().__init__(hitl)
        self.writes = 0

    async def resume(self, **kwargs):
        if not self.calls:
            await super().resume(**kwargs)
            self.writes += 1
            raise HITLDeliveryUncertainError("uncertain")
        self.calls.append(kwargs)
        return "working"


async def _router(
    run,
    spec: A2AInteractionSpec,
    *,
    publish: bool = False,
    sink: Sink | None = None,
    continuation: Continuation | None = None,
    order=None,
):
    store = InMemoryOrchestratorRunStore()
    store.runs[run.run_id] = run
    hitl = await _hitl(run, spec, publish=publish)
    sink = sink or Sink(
        on_deliver=_publish_and_record(store, hitl, order if order is not None else [])
    )
    continuation = continuation or Continuation(order=order)
    continuation.run_store = store
    runtime = SimpleNamespace(
        run_store=store,
        hitl_port=hitl,
        observation_sink=sink,
        public_secret_values=(),
        continuation=continuation,
        call_ledger=SimpleNamespace(
            load_by_record_id=AsyncMock(side_effect=lambda _id: _call(run, spec))
        ),
    )
    return DualRuntimeRouter(runtime=runtime), store, hitl, sink, continuation


def _publish_and_record(store, hitl, order):
    apply = _apply(store)

    async def deliver(run_id, observation):
        await hitl.publish(INTERACTION_ID, call_record_id=CALL_RECORD_ID)
        apply(run_id, observation)
        order.append("pass")

    return deliver


def _held(kinds=("questionnaire",), *, status="waiting_external"):
    return _run(status=status, kinds=kinds)


def _applied_ledger():
    return SimpleNamespace(
        load_by_record_id=AsyncMock(
            return_value=SimpleNamespace(
                state="input_required",
                pending_interaction_id="inter-2",
                interaction_revision=2,
            )
        )
    )


async def _answer(router, *, items=None, answer=None, mark=True, granted=True):
    if items is not None:
        items = [
            ClientAnswerItem(**item) if isinstance(item, dict) else item
            for item in items
        ]
    return await router.answer_client_question(
        "room-1",
        INTERACTION_ID,
        items=items,
        answer=answer,
        responder_id="user-1",
        answered_by_client_id="client_ci",
        answered_by_person=mark,
        granted=granted,
    )


# -- Pass on then answer ------------------------------------------------------


@pytest.mark.asyncio
async def test_a_held_question_is_passed_on_then_answered_in_one_call():
    order: list[str] = []
    run = _held()
    router, store, hitl, sink, continuation = await _router(
        run, _text_spec(), order=order
    )

    outcome = await _answer(router, items=[{"item_id": "q-1", "value": "2026-12-07"}])

    assert outcome == "answered"
    assert order == ["pass", "answer"]
    assert sink.calls == 1
    assert await hitl.is_published(INTERACTION_ID)
    assert f"pass_on:{INTERACTION_ID}:1" in (
        store.runs[run.run_id].tool_batches[0].entries[0].processed_observation_ids
    )
    [resume] = continuation.calls
    assert resume["answers"][0].answer.text == "2026-12-07"
    assert resume["answered_by_client_id"] == "client_ci"
    assert resume["answered_by_person"] is True


@pytest.mark.asyncio
async def test_a_published_question_is_answered_without_another_pass():
    run = _held()
    router, _store, _hitl, sink, continuation = await _router(
        run, _text_spec(), publish=True
    )

    outcome = await _answer(router, items=[{"item_id": "q-1", "value": "2026-12-07"}])

    assert outcome == "answered"
    assert sink.calls == 0
    assert len(continuation.calls) == 1


@pytest.mark.asyncio
async def test_a_held_permission_question_is_passed_on_then_approved():
    order: list[str] = []
    run = _held(kinds=("policy_decision",))
    router, _store, _hitl, _sink, continuation = await _router(
        run, _policy_spec(), order=order
    )

    outcome = await _answer(router, answer="approve", items=None)

    assert outcome == "answered"
    assert order == ["pass", "answer"]
    [resume] = continuation.calls
    assert resume["answers"][0].answer.decision.value == "approve"


# -- Validation against the stored spec ---------------------------------------


@pytest.mark.asyncio
async def test_a_choice_beyond_the_owner_cut_is_accepted():
    choices = [f"choice-{index}" for index in range(25)]
    run = _held()
    router, _store, _hitl, sink, continuation = await _router(
        run, _choice_spec(choices=choices)
    )

    outcome = await _answer(
        router, items=[{"item_id": "q-1", "value": {"choice": "choice-24"}}]
    )

    assert outcome == "answered"
    assert sink.calls == 1
    assert continuation.calls[0]["answers"][0].answer.choice == "choice-24"


async def _invalid_before_pass(*, spec, items=None, answer=None):
    run = _held()
    router, _store, _hitl, sink, continuation = await _router(run, spec)

    outcome = await _answer(router, items=items, answer=answer)

    assert outcome == ("invalid_items" if items is not None else "invalid_answer")
    assert sink.calls == 0
    assert continuation.calls == []


@pytest.mark.asyncio
async def test_an_unknown_choice_is_invalid_before_the_pass_on():
    await _invalid_before_pass(
        spec=_choice_spec(),
        items=[{"item_id": "q-1", "value": {"choice": "nope"}}],
    )


@pytest.mark.asyncio
async def test_a_missing_required_item_is_invalid_before_the_pass_on():
    spec = _spec(
        HITLQuestionSpec(
            question_id="q-1",
            interaction_kind=HITLInteractionKind.QUESTIONNAIRE,
            prompt="Which date?",
            answer_kind=HITLAnswerKind.TEXT,
        ),
        HITLQuestionSpec(
            question_id="q-2",
            interaction_kind=HITLInteractionKind.QUESTIONNAIRE,
            prompt="Which hotel?",
            answer_kind=HITLAnswerKind.TEXT,
        ),
    )
    await _invalid_before_pass(spec=spec, items=[{"item_id": "q-1", "value": "Lyon"}])


@pytest.mark.asyncio
async def test_an_other_over_its_length_is_invalid_before_the_pass_on():
    spec = _spec(
        HITLQuestionSpec(
            question_id="q-1",
            interaction_kind=HITLInteractionKind.QUESTIONNAIRE,
            prompt="Which dates?",
            answer_kind=HITLAnswerKind.MULTI_CHOICE,
            choices=["a", "b"],
            allow_other=True,
        )
    )
    await _invalid_before_pass(
        spec=spec,
        items=[{"item_id": "q-1", "value": {"other": "x" * 1001}}],
    )


@pytest.mark.asyncio
async def test_a_confirmation_item_is_typed_and_a_string_is_invalid():
    spec = _spec(
        HITLQuestionSpec(
            question_id="q-1",
            interaction_kind=HITLInteractionKind.QUESTIONNAIRE,
            prompt="Book it?",
            answer_kind=HITLAnswerKind.CONFIRMATION,
        )
    )
    run = _held()
    router, _store, _hitl, _sink, continuation = await _router(run, spec)

    outcome = await _answer(router, items=[{"item_id": "q-1", "value": True}])

    assert outcome == "answered"
    assert continuation.calls[0]["answers"][0].answer.confirmed is True

    await _invalid_before_pass(spec=spec, items=[{"item_id": "q-1", "value": "true"}])


@pytest.mark.asyncio
async def test_a_multi_choice_item_is_typed_with_other():
    spec = _spec(
        HITLQuestionSpec(
            question_id="q-1",
            interaction_kind=HITLInteractionKind.QUESTIONNAIRE,
            prompt="Which dates?",
            answer_kind=HITLAnswerKind.MULTI_CHOICE,
            choices=["a", "b"],
            allow_other=True,
        )
    )
    run = _held()
    router, _store, _hitl, _sink, continuation = await _router(run, spec)

    outcome = await _answer(
        router,
        items=[{"item_id": "q-1", "value": {"choices": ["a"], "other": "c"}}],
    )

    assert outcome == "answered"
    answer = continuation.calls[0]["answers"][0].answer
    assert answer.choices == ["a"]
    assert answer.other == "c"


@pytest.mark.asyncio
async def test_an_items_body_on_a_permission_question_is_invalid():
    await _invalid_before_pass(
        spec=_policy_spec(),
        items=[{"item_id": "q-1", "value": {"choice": "approve"}}],
    )


@pytest.mark.asyncio
async def test_an_answer_body_on_a_questionnaire_is_invalid():
    await _invalid_before_pass(spec=_text_spec(), answer="approve")


# -- The sign-in refusal ------------------------------------------------------


@pytest.mark.asyncio
async def test_a_sign_in_answer_is_owner_only_with_nothing_sent():
    run = _held(kinds=("auth_challenge",))
    router, _store, _hitl, sink, continuation = await _router(run, _sign_in_spec())

    outcome = await _answer(router, items=[{"item_id": "q-1", "value": "x"}])

    assert outcome == "owner_only"
    assert sink.calls == 0
    assert continuation.calls == []


# -- Failures -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_passed_on_sign_in_answer_is_owner_only_with_nothing_sent():
    run = _held(kinds=("auth_challenge",))
    router, _store, _hitl, sink, continuation = await _router(
        run, _sign_in_spec(), publish=True
    )

    outcome = await _answer(router, items=[{"item_id": "q-1", "value": "x"}])

    assert outcome == "owner_only"
    assert sink.calls == 0
    assert continuation.calls == []


@pytest.mark.asyncio
async def test_an_ended_run_is_not_pending():
    run = _held(status="canceled")
    router, _store, _hitl, sink, continuation = await _router(run, _text_spec())

    outcome = await _answer(router, items=[{"item_id": "q-1", "value": "x"}])

    assert outcome == "not_pending"
    assert sink.calls == 0
    assert continuation.calls == []


@pytest.mark.asyncio
async def test_a_recoverable_pass_on_failure_is_pending_and_records_no_answer():
    run = _held().model_copy(update={"updated_at": datetime.now(UTC)})

    async def record_first(run_id, observation):
        store.runs[run_id] = _recorded(store.runs[run_id], observation.observation_id)

    sink = Sink(error=RecoverableCheckpointError("checkpoint pending"))
    sink.on_deliver = record_first
    router, store, _hitl, _sink, continuation = await _router(
        run, _text_spec(), sink=sink
    )

    outcome = await _answer(router, items=[{"item_id": "q-1", "value": "x"}])

    assert outcome == "pass_on_pending"
    assert continuation.calls == []


def _recorded(run, observation_id):
    entry = (
        run.tool_batches[0]
        .entries[0]
        .model_copy(
            update={
                "processed_observation_ids": [
                    *run.tool_batches[0].entries[0].processed_observation_ids,
                    observation_id,
                ]
            }
        )
    )
    batch = run.tool_batches[0].model_copy(update={"entries": [entry]})
    batches = list(run.tool_batches)
    batches[0] = batch
    return run.model_copy(update={"tool_batches": batches})


@pytest.mark.asyncio
async def test_an_uncertain_delivery_is_unconfirmed():
    run = _held()
    router, _store, hitl, _sink, _continuation = await _router(
        run,
        _text_spec(),
        publish=True,
        continuation=Continuation(error=HITLDeliveryUncertainError("uncertain")),
    )

    outcome = await _answer(router, items=[{"item_id": "q-1", "value": "x"}])

    assert outcome == "unconfirmed"


@pytest.mark.asyncio
async def test_an_unproven_uncertain_receipt_is_unconfirmed():
    run = _held()
    router, _store, _hitl, _sink, _continuation = await _router(
        run,
        _text_spec(),
        publish=True,
        continuation=Continuation(result="delivery_uncertain"),
    )

    async def load_call(_id):
        return SimpleNamespace(
            state="input_required",
            pending_interaction_id=INTERACTION_ID,
            interaction_revision=1,
            answer_applied=None,
        )

    router._runtime.call_ledger = SimpleNamespace(load_by_record_id=load_call)

    outcome = await _answer(router, items=[{"item_id": "q-1", "value": "x"}])

    assert outcome == "unconfirmed"


@pytest.mark.asyncio
async def test_another_failure_is_failed():
    run = _held()
    router, _store, hitl, _sink, _continuation = await _router(
        run,
        _text_spec(),
        publish=True,
        continuation=Continuation(error=RuntimeError("bug")),
    )

    outcome = await _answer(router, items=[{"item_id": "q-1", "value": "x"}])

    assert outcome == "failed"


@pytest.mark.asyncio
async def test_an_owner_answer_racing_the_client_is_not_pending():
    run = _held()
    router, _store, hitl, _sink, _continuation = await _router(
        run,
        _text_spec(),
        publish=True,
        continuation=Continuation(error=PermissionError("changed answer identity")),
    )

    outcome = await _answer(router, items=[{"item_id": "q-1", "value": "x"}])

    assert outcome == "not_pending"


def _router_failing_read(read: str, error: Exception):
    spec = _text_spec()
    route = SimpleNamespace(
        conversation_id="room-1",
        orchestration_run_id="run-1",
        call_record_id=CALL_RECORD_ID,
        interaction_revision=1,
        fingerprint="route-fingerprint",
    )
    run = _held()
    hitl = SimpleNamespace(
        read_stored_interaction=AsyncMock(return_value=(spec, route, "fp")),
        read_answer_record=AsyncMock(return_value=None),
        is_published=AsyncMock(return_value=True),
        read_interaction=AsyncMock(return_value=(spec, route, "fp")),
    )
    run_store = SimpleNamespace(load=AsyncMock(return_value=run))
    if read == "read_stored_interaction":
        hitl.read_stored_interaction = AsyncMock(side_effect=error)
    elif read == "read_answer_record":
        hitl.read_answer_record = AsyncMock(side_effect=error)
    elif read == "run_store.load":
        run_store.load = AsyncMock(side_effect=error)
    elif read == "is_published":
        hitl.is_published = AsyncMock(side_effect=error)
    elif read == "read_interaction":
        hitl.read_interaction = AsyncMock(side_effect=error)
    else:
        raise AssertionError(read)
    return DualRuntimeRouter(
        runtime=SimpleNamespace(
            hitl_port=hitl,
            run_store=run_store,
            public_secret_values=(),
        )
    )


@pytest.mark.parametrize(
    "read",
    [
        "read_stored_interaction",
        "read_answer_record",
        "run_store.load",
        "is_published",
        "read_interaction",
    ],
)
@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (RecoverableAdapterError("store down"), "store_unavailable"),
        (RuntimeError("bug"), "failed"),
    ],
)
@pytest.mark.asyncio
async def test_a_pre_delivery_read_failure_is_not_unconfirmed(read, error, expected):
    router = _router_failing_read(read, error)
    facade = _make_facade(router)

    outcome = await facade.answer_client_question(
        "room-1",
        INTERACTION_ID,
        items=[ClientAnswerItem(item_id="q-1", value="x")],
        answer=None,
        responder_id="user-1",
        answered_by_client_id="client_ci",
        granted=True,
    )

    assert outcome == expected


@pytest.mark.asyncio
async def test_a_pre_delivery_failure_logs_once_with_ids_only(caplog):
    router = _router_failing_read(
        "read_stored_interaction", RecoverableAdapterError("store down")
    )
    facade = _make_facade(router)

    with caplog.at_level("WARNING"):
        outcome = await facade.answer_client_question(
            "room-1",
            INTERACTION_ID,
            items=[ClientAnswerItem(item_id="q-1", value="secret-answer")],
            answer=None,
            responder_id="user-1",
            answered_by_client_id="client_ci",
        )

    assert outcome == "store_unavailable"
    events = [
        record for record in caplog.records if getattr(record, "_hybro_event", False)
    ]
    assert [record.msg for record in events] == ["session_client_answer_failed"]
    assert events[0].conversation_id == "room-1"
    assert events[0].interaction_id == INTERACTION_ID
    assert "secret-answer" not in caplog.text


@pytest.mark.asyncio
async def test_a_canceled_request_does_not_cancel_the_shielded_answer():
    import asyncio

    started = asyncio.Event()
    release = asyncio.Event()

    class SlowRouter:
        async def answer_client_question(self, *args, **kwargs):
            started.set()
            await release.wait()
            return "answered"

    facade = _make_facade(SlowRouter())
    request = asyncio.create_task(
        facade.answer_client_question(
            "room-1",
            INTERACTION_ID,
            items=[],
            answer=None,
            responder_id="user-1",
            answered_by_client_id="client_ci",
        )
    )
    await started.wait()
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    release.set()
    await asyncio.sleep(0.05)
    assert not facade._inflight


@pytest.mark.asyncio
async def test_cancel_inflight_tasks_cancels_the_shielded_answer():
    import asyncio

    started = asyncio.Event()

    class StuckRouter:
        async def answer_client_question(self, *args, **kwargs):
            started.set()
            await asyncio.Event().wait()
            return "answered"

    facade = _make_facade(StuckRouter())
    task = asyncio.create_task(
        facade.answer_client_question(
            "room-1",
            INTERACTION_ID,
            items=[],
            answer=None,
            responder_id="user-1",
            answered_by_client_id="client_ci",
        )
    )
    await started.wait()

    assert await facade.cancel_inflight_tasks() == 1
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_a_cancel_during_the_pass_on_records_no_answer():
    run = _held()

    class CancelingSink(Sink):
        async def deliver(self, run_id, observation):
            raise KernelCancellationPending("canceling")

    sink = CancelingSink()
    router, _store, _hitl, _sink, continuation = await _router(
        run, _text_spec(), sink=sink
    )

    outcome = await _answer(router, items=[{"item_id": "q-1", "value": "x"}])

    assert outcome == "not_pending"
    assert continuation.calls == []


@pytest.mark.asyncio
async def test_the_same_answer_with_the_same_mark_replays_and_another_mark_is_refused():
    run = _held()
    router, store, hitl, sink, continuation = await _router(run, _text_spec())

    router._runtime.continuation = RecordingContinuation(hitl)
    continuation = router._runtime.continuation
    continuation.run_store = store

    first = await _answer(router, items=[{"item_id": "q-1", "value": "x"}])
    router._runtime.call_ledger = _applied_ledger()
    second = await _answer(router, items=[{"item_id": "q-1", "value": "x"}])
    third = await _answer(router, items=[{"item_id": "q-1", "value": "x"}], mark=False)

    assert (first, second, third) == ("answered", "answered", "not_pending")
    assert len(continuation.calls) == 1
    assert sink.calls == 1


@pytest.mark.asyncio
async def test_a_reordered_item_retry_replays_the_same_answer():
    run = _held()
    spec = _spec(
        HITLQuestionSpec(
            question_id="q-1",
            interaction_kind=HITLInteractionKind.QUESTIONNAIRE,
            prompt="Which date?",
            answer_kind=HITLAnswerKind.TEXT,
        ),
        HITLQuestionSpec(
            question_id="q-2",
            interaction_kind=HITLInteractionKind.QUESTIONNAIRE,
            prompt="Which hotel?",
            answer_kind=HITLAnswerKind.TEXT,
        ),
    )
    router, store, hitl, sink, _continuation = await _router(run, spec)
    continuation = RecordingContinuation(hitl)
    continuation.run_store = store
    router._runtime.continuation = continuation
    items = [
        {"item_id": "q-2", "value": "B"},
        {"item_id": "q-1", "value": "A"},
    ]

    first = await _answer(router, items=items)
    router._runtime.call_ledger = _applied_ledger()
    second = await _answer(router, items=list(reversed(items)))

    assert (first, second) == ("answered", "answered")
    assert len(continuation.calls) == 1
    assert sink.calls == 1


async def _record_answer(hitl):
    stored = await hitl.read_stored_interaction(INTERACTION_ID)
    assert stored is not None
    _spec, route, _fingerprint = stored
    await hitl.answer(
        interaction_id=INTERACTION_ID,
        interaction_revision=route.interaction_revision,
        route_fingerprint=route.fingerprint,
        answers=[
            HITLQuestionAnswer(
                question_id="q-1",
                answer=HITLTextAnswer(text="x"),
            )
        ],
        authenticated_answerer_id="user-1",
        answered_by_client_id="client_ci",
        answered_by_person=True,
        verified_auth_reference_digests=[],
        verified_auth_references=[],
    )


@pytest.mark.asyncio
async def test_a_retry_after_a_recorded_answer_resumes_the_run(monkeypatch):
    run = _held()
    router, _store, hitl, _sink, _continuation = await _router(
        run, _text_spec(), publish=True
    )
    continuation = FailingRecordingContinuation(hitl)
    router._runtime.continuation = continuation
    wakes: list[str] = []

    async def counted(call_record_id, *, answered_interaction_id=None):
        wakes.append(call_record_id)

    monkeypatch.setattr(router, "_wake_after_hitl_resume", counted)

    first = await _answer(router, items=[{"item_id": "q-1", "value": "x"}])
    second = await _answer(router, items=[{"item_id": "q-1", "value": "x"}])

    assert (first, second) == ("unconfirmed", "answered")
    assert len(continuation.calls) == 2
    assert continuation.writes == 1
    assert wakes == [CALL_RECORD_ID]


@pytest.mark.asyncio
async def test_a_retry_after_an_applied_answer_does_not_deliver_again():
    run = _held()
    router, _store, hitl, _sink, continuation = await _router(
        run, _text_spec(), publish=True
    )
    await _record_answer(hitl)
    router._runtime.call_ledger = SimpleNamespace(
        load_by_record_id=AsyncMock(
            return_value=SimpleNamespace(
                state="input_required",
                pending_interaction_id="inter-2",
                interaction_revision=2,
            )
        )
    )

    outcome = await _answer(router, items=[{"item_id": "q-1", "value": "x"}])

    assert outcome == "answered"
    assert continuation.calls == []


@pytest.mark.asyncio
async def test_a_retry_after_the_run_was_canceled_is_not_pending():
    run = _held(status="canceling")
    router, _store, hitl, _sink, continuation = await _router(
        run, _text_spec(), publish=True
    )
    await _record_answer(hitl)

    outcome = await _answer(router, items=[{"item_id": "q-1", "value": "x"}])

    assert outcome == "not_pending"
    assert continuation.calls == []


@pytest.mark.parametrize(
    ("granted", "expected"),
    [(False, "not_granted"), (None, "grant_unavailable")],
)
@pytest.mark.asyncio
async def test_a_policy_decision_requires_the_grant_before_writing(granted, expected):
    run = _held(kinds=("policy_decision",))
    router, _store, hitl, _sink, continuation = await _router(
        run, _policy_spec(), publish=True
    )

    outcome = await _answer(router, answer="approve", granted=granted)

    assert outcome == expected
    assert (await hitl.read_answer_record(INTERACTION_ID, 1)) is None
    assert continuation.calls == []


@pytest.mark.parametrize("granted", [False, None])
@pytest.mark.asyncio
async def test_a_questionnaire_needs_no_grant(granted):
    run = _held()
    router, _store, _hitl, _sink, continuation = await _router(
        run, _text_spec(), publish=True
    )

    outcome = await _answer(
        router, items=[{"item_id": "q-1", "value": "x"}], granted=granted
    )

    assert outcome == "answered"
    assert len(continuation.calls) == 1


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (RecoverableAdapterError("store down"), "unconfirmed"),
        (RuntimeError("bug"), "failed"),
    ],
)
@pytest.mark.asyncio
async def test_a_post_dispatch_failure_is_unconfirmed_or_failed(
    monkeypatch, error, expected
):
    run = _held()
    router, _store, _hitl, _sink, _continuation = await _router(
        run, _text_spec(), publish=True
    )

    async def fail(call_record_id, *, answered_interaction_id=None):
        raise error

    monkeypatch.setattr(router, "_wake_after_hitl_resume", fail)

    outcome = await _answer(router, items=[{"item_id": "q-1", "value": "x"}])

    assert outcome == expected


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (RecoverableAdapterError("store down"), "store_unavailable"),
        (RuntimeError("bug"), "failed"),
    ],
)
@pytest.mark.asyncio
async def test_a_published_question_refusal_read_failure_is_classified(error, expected):
    run = _held()
    router, _store, hitl, _sink, continuation = await _router(
        run, _policy_spec(), publish=True
    )
    hitl.is_published = AsyncMock(side_effect=error)
    facade = _make_facade(router)

    outcome = await facade.answer_client_question(
        "room-1",
        INTERACTION_ID,
        items=None,
        answer="approve",
        responder_id="user-1",
        answered_by_client_id="client_ci",
        granted=True,
    )

    assert outcome == expected
    assert continuation.calls == []


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (RecoverableAdapterError("store down"), "store_unavailable"),
        (RuntimeError("bug"), "failed"),
    ],
)
@pytest.mark.asyncio
async def test_a_held_question_refusal_read_failure_is_classified(error, expected):
    run = _held()
    router, _store, hitl, _sink, continuation = await _router(run, _text_spec())
    hitl.is_published = AsyncMock(side_effect=[False, True, error])
    facade = _make_facade(router)

    outcome = await facade.answer_client_question(
        "room-1",
        INTERACTION_ID,
        items=[ClientAnswerItem(item_id="q-1", value="x")],
        answer=None,
        responder_id="user-1",
        answered_by_client_id="client_ci",
    )

    assert outcome == expected
    assert continuation.calls == []


@pytest.mark.asyncio
async def test_an_owner_answer_first_is_not_pending_through_the_real_resume():
    coordinator, _ledger, hitl, _refs, dispatch, call, route = await setup_waiting()
    await hitl.publish(call.pending_interaction_id, call_record_id=call.call_record_id)
    run = _run(kinds=("questionnaire",)).model_copy(
        update={"run_id": route.orchestration_run_id}
    )
    store = InMemoryOrchestratorRunStore()
    store.runs[run.run_id] = run
    original = hitl.read_answer_record
    calls = 0

    async def racing_read(interaction_id, revision):
        nonlocal calls
        calls += 1
        if calls == 1:
            # The client's pre-check misses the owner's answer.
            return None
        if calls == 2:
            await hitl.answer(
                interaction_id=call.pending_interaction_id,
                interaction_revision=call.interaction_revision,
                route_fingerprint=route.fingerprint,
                answers=questionnaire_answers(),
                authenticated_answerer_id="user-1",
                verified_auth_reference_digests=[],
                verified_auth_references=[],
            )
        return await original(interaction_id, revision)

    hitl.read_answer_record = racing_read
    router = DualRuntimeRouter(
        runtime=SimpleNamespace(
            run_store=store,
            hitl_port=hitl,
            public_secret_values=(),
            continuation=coordinator,
        )
    )

    outcome = await router.answer_client_question(
        call.conversation_id,
        call.pending_interaction_id,
        items=[ClientAnswerItem(item_id="q1", value={"choice": "a"})],
        answer=None,
        responder_id="user-1",
        answered_by_client_id="client_ci",
        answered_by_person=False,
    )

    assert outcome == "not_pending"
    record = await original(call.pending_interaction_id, call.interaction_revision)
    assert record is not None
    assert record.answered_by_client_id is None
    assert dispatch.commands == []


@pytest.mark.asyncio
async def test_an_existing_owner_answer_is_not_pending_for_the_client():
    coordinator, _ledger, hitl, _refs, dispatch, call, route = await setup_waiting()
    run = _run(kinds=("questionnaire",)).model_copy(
        update={"run_id": route.orchestration_run_id}
    )
    store = InMemoryOrchestratorRunStore()
    store.runs[run.run_id] = run

    assert (
        await coordinator.resume(
            call_record_id=call.call_record_id,
            interaction_id=call.pending_interaction_id,
            interaction_revision=call.interaction_revision,
            route_fingerprint=route.fingerprint,
            answers=questionnaire_answers(),
            authenticated_answerer_id="user-1",
        )
        == "working"
    )
    commands = len(dispatch.commands)
    router = DualRuntimeRouter(
        runtime=SimpleNamespace(
            run_store=store,
            hitl_port=hitl,
            public_secret_values=(),
            continuation=coordinator,
        )
    )

    outcome = await router.answer_client_question(
        call.conversation_id,
        call.pending_interaction_id,
        items=[ClientAnswerItem(item_id="q1", value={"choice": "a"})],
        answer=None,
        responder_id="user-1",
        answered_by_client_id="client_ci",
        answered_by_person=False,
    )

    assert outcome == "not_pending"
    record = await hitl.read_answer_record(
        call.pending_interaction_id, call.interaction_revision
    )
    assert record is not None
    assert record.answered_by_client_id is None
    assert len(dispatch.commands) == commands


@pytest.mark.asyncio
async def test_a_cancel_during_the_pass_on_uses_the_real_kernel():
    run = _held()
    base = InMemoryOrchestratorRunStore()
    base.runs[run.run_id] = run
    spec = _text_spec()
    hitl = await _hitl(run, spec)
    loads = 0

    class FlippingStore:
        def __getattr__(self, name):
            return getattr(base, name)

        async def load(self, run_id):
            nonlocal loads
            loads += 1
            current = base.runs[run_id]
            if loads >= 3:
                # The cancel lands after the router's pre-checks.
                return current.model_copy(
                    update={
                        "status": "canceling",
                        "cancellation_command_id": "cancel-1",
                        "cancellation_requested_at": NOW,
                        "cancellation_cause": "user_requested",
                    }
                )
            return current

    store = FlippingStore()

    def kernel_factory(current):
        return OrchestratorKernel(
            model_loop=model_loop_for,
            run_store=store,
            model_runtime=object(),
            tool_runtime=RecordingFakeToolRuntime(),
            tool_catalog=None,
            context_compiler=object(),
            budget_policy=object(),
            projection_driver=InMemoryProjectionDriver(base),
            clock=FixedClock(),
            id_factory=FixedIDs(),
        )

    sink = RunAddressedToolObservationSink(
        run_store=store,
        kernel_factory=kernel_factory,
        signal_factory=NeverCancelled,
        closed=lambda: False,
    )
    continuation = Continuation()
    router = DualRuntimeRouter(
        runtime=SimpleNamespace(
            run_store=store,
            hitl_port=hitl,
            observation_sink=sink,
            public_secret_values=(),
            continuation=continuation,
        )
    )

    outcome = await _answer(router, items=[{"item_id": "q-1", "value": "x"}])

    assert outcome == "not_pending"
    assert continuation.calls == []


@pytest.mark.asyncio
async def test_the_answer_reaches_the_step_in_the_same_request(monkeypatch):
    run = _held()
    router, _store, _hitl, _sink, _continuation = await _router(
        run, _text_spec(), publish=True
    )
    wakes: list[str] = []
    real = router._wake_after_hitl_resume

    async def counted(call_record_id, *, answered_interaction_id=None):
        wakes.append(call_record_id)
        await real(call_record_id, answered_interaction_id=answered_interaction_id)

    monkeypatch.setattr(router, "_wake_after_hitl_resume", counted)

    await _answer(router, items=[{"item_id": "q-1", "value": "x"}])

    assert wakes == [CALL_RECORD_ID]
