"""Execution's pass-on entry: pre-check, wake, shielding and outcomes."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

import execution.orchestrator_routing as routing
from common.dto.hitl import (
    A2AInteractionSpec,
    HITLAnswerKind,
    HITLInteractionKind,
    HITLQuestionSpec,
)
from execution.facade import ExecutionFacade
from execution.orchestrator.a2a_runtime.observations import SessionShuttingDown
from execution.orchestrator.kernel import KernelConflict
from execution.orchestrator.run_state import KernelCancellationPending
from execution.orchestrator_routing import DualRuntimeRouter
from tests._parked_claim import ParkedClaim
from tests.orchestrator_harness.a2a_in_memory import InMemoryHITLApplicationPort
from tests.orchestrator_harness.in_memory import InMemoryOrchestratorRunStore
from tests.test_orchestrator_client_question_action import (
    CALL_RECORD_ID,
    INTERACTION_ID,
    REVISION,
    held_run,
)

NOW = datetime.now(UTC)


class Sink:
    def __init__(self, error: Exception | None = None, on_deliver=None) -> None:
        self.error = error
        self.on_deliver = on_deliver
        self.calls = 0

    async def deliver(self, run_id, observation) -> None:
        self.calls += 1
        if self.on_deliver is not None:
            await self.on_deliver(run_id, observation)
        if self.error is not None:
            raise self.error


def _run(*, status="waiting_external", kinds=("questionnaire",)):
    run = held_run(status=status)
    return run.model_copy(
        update={
            "request": run.request.model_copy(
                update={"client_question_kinds": list(kinds)}
            )
        }
    )


def _with_recorded(run, *, recorded_id: str | None = None):
    held = run.tool_batches[0].entries[0]
    # The in-memory HITL port stores every question at revision 1, and a
    # pass-on id matches only its own revision.
    observation_id = recorded_id or f"pass_on:{INTERACTION_ID}:1"
    entry = held.model_copy(
        update={
            "processed_observation_ids": [
                *held.processed_observation_ids,
                observation_id,
            ]
        }
    )
    batches = list(run.tool_batches)
    batches[0] = batches[0].model_copy(update={"entries": [entry]})
    return run.model_copy(update={"tool_batches": batches})


def _with_lease(run, owner: str = "session:room-1"):
    return run.model_copy(
        update={
            "recovery_claim": run.recovery_claim.model_copy(
                update={
                    "owner_id": owner,
                    "lease_expires_at": NOW + timedelta(minutes=1),
                }
            )
        }
    )


def _stale(run):
    return run.model_copy(update={"updated_at": NOW - timedelta(hours=1)})


async def _hitl(run):
    hitl = InMemoryHITLApplicationPort()
    spec = A2AInteractionSpec(
        schema_version=1,
        interaction_id=INTERACTION_ID,
        questions=[
            HITLQuestionSpec(
                question_id="q-1",
                interaction_kind=HITLInteractionKind.QUESTIONNAIRE,
                prompt="Which date?",
                answer_kind=HITLAnswerKind.TEXT,
            )
        ],
    )
    call = SimpleNamespace(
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
    )
    await hitl.create_or_replay(
        call=call, interaction=spec, interaction_fingerprint="fp:inter"
    )
    return hitl


async def _router(run, sink: Sink, *, publish: bool = False):
    store = InMemoryOrchestratorRunStore()
    store.runs[run.run_id] = run
    hitl = await _hitl(run)
    if publish:
        await hitl.publish(INTERACTION_ID, call_record_id=CALL_RECORD_ID)
    runtime = SimpleNamespace(
        run_store=store,
        hitl_port=hitl,
        observation_sink=sink,
        public_secret_values=(),
        call_ledger=SimpleNamespace(load_by_record_id=lambda _id: _call(run)),
        continuation=ParkedClaim(store),
    )
    return DualRuntimeRouter(runtime=runtime), store, hitl


def _call(run):
    return SimpleNamespace(
        run_id=run.run_id,
        call_record_id=CALL_RECORD_ID,
        invocation_id="call-1",
        tool_name="agent_travel",
        conversation_id="room-1",
        state="input_required",
        pending_interaction_id=INTERACTION_ID,
        interaction_revision=REVISION,
    )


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


@pytest.mark.asyncio
async def test_a_pass_on_that_publishes_returns_the_receipt():
    run = _run()
    sink = Sink()
    router, store, hitl = await _router(run, sink)

    async def publish(run_id, _observation):
        await hitl.publish(INTERACTION_ID, call_record_id=CALL_RECORD_ID)
        _apply(store)(run_id, _observation)

    sink.on_deliver = publish

    assert await router.forward_agent_question("room-1", INTERACTION_ID) == "passed_on"
    assert sink.calls == 1


@pytest.mark.asyncio
async def test_a_recorded_unpublished_pass_on_is_pending_without_a_wake_inside_the_grace():
    run = _stale(_with_recorded(_run()))
    run = run.model_copy(update={"updated_at": datetime.now(UTC)})
    sink = Sink()
    router, store, _hitl = await _router(run, sink)
    before = store.runs[run.run_id].state_version

    outcome = await router.forward_agent_question("room-1", INTERACTION_ID)

    assert outcome == "pending"
    assert sink.calls == 0
    assert store.runs[run.run_id].state_version == before


@pytest.mark.asyncio
async def test_a_recorded_unpublished_pass_on_after_the_grace_writes_a_wake():
    run = _stale(_with_recorded(_run()))
    sink = Sink()
    router, store, _hitl = await _router(run, sink)

    outcome = await router.forward_agent_question("room-1", INTERACTION_ID)

    assert outcome == "pending"
    latest = store.runs[run.run_id]
    assert latest.recovery_claim.next_attempt_at is not None
    assert latest.recovery_claim.next_attempt_at <= datetime.now(UTC)


@pytest.mark.asyncio
async def test_a_completed_pass_on_with_a_running_run_gets_a_graced_wake():
    run = _stale(_with_recorded(_run(status="running")))
    sink = Sink()
    router, store, hitl = await _router(run, sink, publish=True)

    outcome = await router.forward_agent_question("room-1", INTERACTION_ID)

    assert outcome == "passed_on"
    latest = store.runs[run.run_id]
    assert latest.recovery_claim.next_attempt_at is not None
    assert latest.recovery_claim.next_attempt_at <= datetime.now(UTC)


@pytest.mark.asyncio
async def test_a_lease_less_stopped_pass_on_wakes_and_is_busy():
    run = _stale(_run(status="running"))
    run = run.model_copy(
        update={
            "recovery_claim": run.recovery_claim.model_copy(
                update={"next_attempt_at": datetime(2030, 1, 1, tzinfo=UTC)}
            )
        }
    )
    sink = Sink()
    router, store, _hitl = await _router(run, sink)

    outcome = await router.forward_agent_question("room-1", INTERACTION_ID)

    assert outcome == "busy"
    assert sink.calls == 0
    latest = store.runs[run.run_id]
    assert latest.recovery_claim.next_attempt_at is not None
    assert latest.recovery_claim.next_attempt_at <= datetime.now(UTC)


@pytest.mark.asyncio
async def test_a_lease_owner_makes_the_pass_on_busy():
    run = _with_lease(_run())
    sink = Sink()
    router, _store, _hitl = await _router(run, sink)

    assert await router.forward_agent_question("room-1", INTERACTION_ID) == "busy"
    assert sink.calls == 0


@pytest.mark.asyncio
async def test_shutdown_is_unavailable():
    run = _run()
    sink = Sink(error=SessionShuttingDown("stopping"))
    router, _store, _hitl = await _router(run, sink)

    assert (
        await router.forward_agent_question("room-1", INTERACTION_ID) == "unavailable"
    )


@pytest.mark.asyncio
async def test_cancellation_pending_is_not_pending():
    run = _run()
    sink = Sink(error=KernelCancellationPending())
    router, _store, _hitl = await _router(run, sink)

    assert (
        await router.forward_agent_question("room-1", INTERACTION_ID) == "not_pending"
    )


@pytest.mark.asyncio
async def test_a_conflict_without_a_recorded_pass_on_is_busy():
    run = _run()
    sink = Sink(error=KernelConflict("conflict"))
    router, _store, _hitl = await _router(run, sink)

    assert await router.forward_agent_question("room-1", INTERACTION_ID) == "busy"


@pytest.mark.asyncio
async def test_a_delivery_conflict_inside_the_grace_writes_no_wake():
    run = _run().model_copy(update={"updated_at": datetime.now(UTC)})
    sink = Sink(error=KernelConflict("conflict"))
    router, store, _hitl = await _router(run, sink)
    before = store.runs[run.run_id].recovery_claim.next_attempt_at

    async def record_first(_run_id, _observation):
        store.runs[run.run_id] = _with_recorded(store.runs[run.run_id])

    sink.on_deliver = record_first

    outcome = await router.forward_agent_question("room-1", INTERACTION_ID)

    assert outcome == "pending"
    assert sink.calls == 1
    assert store.runs[run.run_id].recovery_claim.next_attempt_at == before

    # Recovery publishes it; the client's retry then reads the receipt.
    await _hitl_publish(router, store, run.run_id)
    assert await router.forward_agent_question("room-1", INTERACTION_ID) == "passed_on"


async def _hitl_publish(router, store, run_id):
    runtime = router._runtime
    await runtime.hitl_port.publish(INTERACTION_ID, call_record_id=CALL_RECORD_ID)
    run = store.runs[run_id]
    entry = run.tool_batches[0].entries[0]
    batch = run.tool_batches[0].model_copy(update={"entries": [entry]})
    store.runs[run_id] = run.model_copy(
        update={
            "tool_batches": [batch, run.tool_batches[1]],
            "updated_at": datetime.now(UTC),
        }
    )


@pytest.mark.asyncio
async def test_any_other_failure_is_failed():
    run = _run()
    sink = Sink(error=RuntimeError("boom"))
    router, _store, _hitl = await _router(run, sink)

    assert await router.forward_agent_question("room-1", INTERACTION_ID) == "failed"


@pytest.mark.asyncio
async def test_an_answered_question_replays_the_receipt_at_execution_level():
    run = _with_recorded(_run(status="running"))
    sink = Sink()
    router, _store, _hitl = await _router(run, sink, publish=True)

    assert await router.forward_agent_question("room-1", INTERACTION_ID) == "passed_on"
    assert sink.calls == 0


def _make_facade(router) -> ExecutionFacade:
    return ExecutionFacade(
        room_center=SimpleNamespace(),
        hitl_manager=SimpleNamespace(),
        hitl_message_cancellation=SimpleNamespace(),
        event_publisher=SimpleNamespace(),
        client_request_id_resolver=SimpleNamespace(),
        orchestrator_router=router,
    )


@pytest.mark.asyncio
async def test_a_canceled_request_does_not_cancel_the_shielded_pass_on():
    started = asyncio.Event()
    release = asyncio.Event()

    class SlowRouter:
        async def forward_agent_question(self, conversation_id, interaction_id):
            started.set()
            await release.wait()
            return "passed_on"

    facade = _make_facade(SlowRouter())
    request = asyncio.create_task(
        facade.forward_agent_question("room-1", INTERACTION_ID)
    )
    await started.wait()
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    release.set()
    await asyncio.sleep(0.05)
    assert not facade._inflight


@pytest.mark.asyncio
async def test_cancel_inflight_tasks_cancels_the_shielded_pass_on():
    started = asyncio.Event()

    class StuckRouter:
        async def forward_agent_question(self, conversation_id, interaction_id):
            started.set()
            await asyncio.Event().wait()
            return "passed_on"

    facade = _make_facade(StuckRouter())
    task = asyncio.create_task(facade.forward_agent_question("room-1", INTERACTION_ID))
    await started.wait()

    assert await facade.cancel_inflight_tasks() == 1
    with pytest.raises(asyncio.CancelledError):
        await task


def test_the_wake_grace_is_two_settlement_timeouts_per_surface_emit():
    from execution.adapters.session_host import LIFECYCLE_SETTLEMENT_TIMEOUT_SECONDS

    assert routing.CLIENT_QUESTION_WAKE_GRACE_SECONDS == (
        2 * LIFECYCLE_SETTLEMENT_TIMEOUT_SECONDS * 2
    )


@pytest.mark.asyncio
async def test_a_published_pass_on_replays_its_receipt_after_the_run_ends():
    run = _with_recorded(_run(status="completed"))
    sink = Sink()
    router, store, hitl = await _router(run, sink, publish=True)
    await hitl.abandon(INTERACTION_ID, call_record_id=CALL_RECORD_ID, reason="ended")

    assert await router.forward_agent_question("room-1", INTERACTION_ID) == "passed_on"
    assert sink.calls == 0


@pytest.mark.asyncio
async def test_owner_visibility_is_skipped_when_no_kind_is_held():
    run = _run(kinds=())
    sink = Sink()
    router, _store, hitl = await _router(run, sink)
    reads = 0
    real = hitl.is_published

    async def counted(interaction_id):
        nonlocal reads
        reads += 1
        return await real(interaction_id)

    hitl.is_published = counted

    await router._refuse_unpublished(run, INTERACTION_ID)

    assert reads == 0


@pytest.mark.asyncio
async def test_a_recoverable_checkpoint_failure_after_recording_is_pending():
    from execution.orchestrator.a2a_runtime.errors import RecoverableCheckpointError

    run = _run().model_copy(update={"updated_at": datetime.now(UTC)})
    sink = Sink(error=RecoverableCheckpointError("checkpoint pending"))
    router, store, _hitl = await _router(run, sink)
    before = store.runs[run.run_id].recovery_claim.next_attempt_at

    async def record_first(_run_id, _observation):
        store.runs[run.run_id] = _with_recorded(store.runs[run.run_id])

    sink.on_deliver = record_first

    outcome = await router.forward_agent_question("room-1", INTERACTION_ID)

    assert outcome == "pending"
    assert sink.calls == 1
    assert store.runs[run.run_id].recovery_claim.next_attempt_at is not None
    assert store.runs[run.run_id].recovery_claim.next_attempt_at != before

    await _hitl_publish(router, store, run.run_id)
    assert await router.forward_agent_question("room-1", INTERACTION_ID) == "passed_on"


@pytest.mark.asyncio
async def test_inbox_visibility_skips_published_read_without_held_kinds(monkeypatch):
    monkeypatch.setattr(routing, "public_agent_label", lambda *a, **k: "Travel")
    monkeypatch.setattr(
        routing, "public_activity_message_id", lambda *a, **k: "message-1"
    )
    run = _run(kinds=())
    sink = Sink()
    router, _store, hitl = await _router(run, sink, publish=True)
    reads = 0
    real = hitl.is_published

    async def counted(interaction_id):
        nonlocal reads
        reads += 1
        return await real(interaction_id)

    hitl.is_published = counted
    call = _call(run)

    async def load_call(_id):
        return call

    router._runtime.call_ledger = SimpleNamespace(load_by_record_id=load_call)

    requests = await router.get_pending_hitl("room-1")

    assert requests
    assert reads == 0


@pytest.mark.asyncio
async def test_a_failed_wake_logs_an_event_that_validates(monkeypatch, caplog):
    from common.observability import events
    from common.observability.catalog import CatalogViolation

    run = _stale(_with_recorded(_run()))
    sink = Sink()
    router, _store, _hitl = await _router(run, sink)

    async def fail(*_args, **_kwargs):
        raise RuntimeError("wake failed")

    monkeypatch.setattr(routing, "schedule_run_recovery", fail)
    events.CATALOG.strict = True
    try:
        with caplog.at_level("WARNING"):
            await router._wake_recorded(
                run.run_id,
                INTERACTION_ID,
                1,
                due_now=True,
            )
    finally:
        events.CATALOG.strict = False

    assert "session_question_pass_on_failed" in caplog.text
    assert not any(isinstance(r.msg, CatalogViolation) for r in caplog.records)


@pytest.mark.asyncio
async def test_a_recorded_pass_on_failure_is_logged(caplog):
    from common.observability import events
    from execution.orchestrator.a2a_runtime.errors import RecoverableCheckpointError

    run = _run().model_copy(update={"updated_at": datetime.now(UTC)})
    sink = Sink(error=RecoverableCheckpointError("checkpoint pending"))
    router, store, _hitl = await _router(run, sink)

    async def record_first(_run_id, _observation):
        store.runs[run.run_id] = _with_recorded(store.runs[run.run_id])

    sink.on_deliver = record_first
    events.CATALOG.strict = True
    try:
        with caplog.at_level("WARNING"):
            assert (
                await router.forward_agent_question("room-1", INTERACTION_ID)
                == "pending"
            )
    finally:
        events.CATALOG.strict = False

    assert "session_question_pass_on_failed" in caplog.text


@pytest.mark.asyncio
async def test_a_router_store_failure_is_unavailable_and_logged(caplog):
    from common.observability import events

    class BrokenRouter:
        async def forward_agent_question(self, conversation_id, interaction_id):
            raise RuntimeError("store down")

    facade = _make_facade(BrokenRouter())
    events.CATALOG.strict = True
    try:
        with caplog.at_level("WARNING"):
            outcome = await facade.forward_agent_question("room-1", INTERACTION_ID)
    finally:
        events.CATALOG.strict = False

    assert outcome == "failed"
    assert "session_question_pass_on_failed" in caplog.text


@pytest.mark.asyncio
async def test_a_shielded_failure_logs_its_cause(caplog):
    from common.observability import events

    started = asyncio.Event()
    release = asyncio.Event()

    class FailingRouter:
        async def forward_agent_question(self, conversation_id, interaction_id):
            started.set()
            await release.wait()
            raise RuntimeError("store down")

    facade = _make_facade(FailingRouter())
    request = asyncio.create_task(
        facade.forward_agent_question("room-1", INTERACTION_ID)
    )
    await started.wait()
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    events.CATALOG.strict = True
    try:
        with caplog.at_level("WARNING"):
            release.set()
            await asyncio.sleep(0.05)
    finally:
        events.CATALOG.strict = False

    assert "session_question_pass_on_failed" in caplog.text
    assert any(
        getattr(record, "error_type", None) == "RuntimeError"
        for record in caplog.records
    )


@pytest.mark.asyncio
async def test_a_programming_error_is_failed():
    class BrokenRouter:
        async def forward_agent_question(self, conversation_id, interaction_id):
            raise TypeError("bug")

    facade = _make_facade(BrokenRouter())

    assert await facade.forward_agent_question("room-1", INTERACTION_ID) == "failed"


@pytest.mark.asyncio
async def test_a_store_outage_is_retriable():
    from execution.orchestrator.a2a_runtime.errors import RecoverableAdapterError

    class BrokenRouter:
        async def forward_agent_question(self, conversation_id, interaction_id):
            raise RecoverableAdapterError("store down")

    facade = _make_facade(BrokenRouter())

    assert (
        await facade.forward_agent_question("room-1", INTERACTION_ID)
        == "store_unavailable"
    )


@pytest.mark.asyncio
async def test_a_failure_is_logged_once(caplog):
    class BrokenRouter:
        async def forward_agent_question(self, conversation_id, interaction_id):
            raise TypeError("bug")

    facade = _make_facade(BrokenRouter())
    with caplog.at_level("WARNING"):
        await facade.forward_agent_question("room-1", INTERACTION_ID)

    assert (
        sum(
            "session_question_pass_on_failed" in record.getMessage()
            for record in caplog.records
        )
        == 1
    )


@pytest.mark.asyncio
async def test_a_lease_less_pass_on_inside_the_grace_writes_no_wake_after_delivery():
    run = _run(status="running").model_copy(
        update={
            "updated_at": datetime.now(UTC),
            "recovery_claim": _run().recovery_claim.model_copy(
                update={"next_attempt_at": datetime(2030, 1, 1, tzinfo=UTC)}
            ),
        }
    )
    sink = Sink()
    router, store, _hitl = await _router(run, sink)
    before = store.runs[run.run_id].recovery_claim.next_attempt_at

    outcome = await router._client_action_outcome(run, INTERACTION_ID, 1)

    assert outcome == "busy"
    assert store.runs[run.run_id].recovery_claim.next_attempt_at == before


@pytest.mark.asyncio
async def test_a_lease_less_pass_on_inside_the_grace_writes_no_wake_from_precheck():
    from container import ClientQuestionActionBusy

    run = _run(status="running").model_copy(
        update={
            "updated_at": datetime.now(UTC),
            "recovery_claim": _run().recovery_claim.model_copy(
                update={"next_attempt_at": datetime(2030, 1, 1, tzinfo=UTC)}
            ),
        }
    )
    sink = Sink(error=ClientQuestionActionBusy("busy"))
    router, store, _hitl = await _router(run, sink)
    before = store.runs[run.run_id].recovery_claim.next_attempt_at

    outcome = await router.forward_agent_question("room-1", INTERACTION_ID)

    assert outcome == "busy"
    assert store.runs[run.run_id].recovery_claim.next_attempt_at == before


@pytest.mark.asyncio
async def test_a_crashed_publication_closed_out_is_not_a_receipt():
    from execution.orchestrator.models import ToolResult

    run = _with_recorded(_run(status="completed"))
    surface = (
        run.tool_batches[1]
        .entries[0]
        .model_copy(
            update={
                "state": "terminal",
                "interaction_id": INTERACTION_ID,
                "opaque_public_call_id": None,
                "buffered_terminal_result": ToolResult(
                    call_id="call-surface",
                    tool_name="surface_agent_questions",
                    status="canceled",
                    content=[],
                    artifact_refs=[],
                    error_code="run_canceled",
                ),
            }
        )
    )
    run = run.model_copy(
        update={
            "tool_batches": [
                run.tool_batches[0],
                run.tool_batches[1].model_copy(update={"entries": [surface]}),
            ]
        }
    )
    sink = Sink()
    router, _store, _hitl = await _router(run, sink, publish=True)

    assert (
        await router.forward_agent_question("room-1", INTERACTION_ID) == "not_pending"
    )
