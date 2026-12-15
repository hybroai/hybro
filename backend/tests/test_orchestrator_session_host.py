"""Focused tests for the process-local orchestrator session host."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from common.dto import CancellationAck
from delivery.snapshot import SnapshotService
from execution.adapters.session_host import RoomSessionHost
from execution.model_loop import model_loop_for
from execution.model_loop.context import ContextCompiler
from execution.orchestrator.a2a_runtime.errors import RecoverableCheckpointError
from execution.orchestrator.a2a_runtime.observations import (
    RunAddressedToolObservationSink,
)
from execution.orchestrator.budget import BudgetPolicy
from execution.orchestrator.kernel import OrchestratorKernel
from execution.orchestrator.models import (
    FrozenToolCatalogSnapshot,
    ModelStreamEvent,
    ToolObservation,
    ToolResult,
)
from execution.orchestrator.public_projection import PublicProjectionTranslator
from execution.orchestrator.session import (
    DefaultRunFactory,
    SessionConflict,
    SystemClock,
    UUIDFactory,
)
from execution.orchestrator_routing import DualRuntimeRouter, _PreparedRunFactory
from tests.fakes.room_events import InMemoryRoomEventStore
from tests.orchestrator_harness.a2a_in_memory import InMemoryRoomEpochStore
from tests.orchestrator_harness.fake_tools import (
    RecordingFakeToolRuntime,
    StaticFakeToolCatalog,
)
from tests.orchestrator_harness.in_memory import (
    InMemoryOrchestratorRunStore,
    InMemoryProjectionDriver,
)

from ._kernel_builder import build_kernel
from ._orchestrator_helpers import (
    NOW,
    ScriptedModelRuntime,
    final_events,
    make_run,
    profile,
    tool_events,
    user_message,
)
from ._rule_ask_helpers import RoomLog
from .test_orchestrator_passthrough import (
    AGENT,
    AgentRuntime,
    _agent_entry,
    _complete,
    _final_text,
    agent_tool,
    answer,
    make_passthrough_run,
    passthrough_profile,
    question,
    waiting,
)


@pytest.fixture
def catalog() -> FrozenToolCatalogSnapshot:
    return FrozenToolCatalogSnapshot(catalog_id="catalog-1", entries=[], created_at=NOW)


def _host(
    *,
    run_store,
    epoch_store,
    runtime=None,
    listener=None,
    run_factory=None,
):
    def kernel_for_catalog(_snapshot) -> OrchestratorKernel:
        return OrchestratorKernel(
            model_loop=model_loop_for,
            run_store=run_store,
            model_runtime=runtime,
            tool_runtime=RecordingFakeToolRuntime(),
            tool_catalog=StaticFakeToolCatalog(),
            context_compiler=ContextCompiler(),
            budget_policy=BudgetPolicy(),
            projection_driver=InMemoryProjectionDriver(run_store),
        )

    return RoomSessionHost(
        kernel_factory=kernel_for_catalog,
        run_store=run_store,
        epoch_store=epoch_store,
        listener=listener,
        run_factory=run_factory,
    )


async def test_session_requires_active_epoch_and_rejects_duplicate_rooms(catalog):
    run_store = InMemoryOrchestratorRunStore()
    epoch_store = InMemoryRoomEpochStore()
    host = _host(run_store=run_store, epoch_store=epoch_store)

    with pytest.raises(SessionConflict, match="epoch is not active"):
        await host.create_session(
            conversation_id="room-1",
            profile=profile(),
            candidate_scope=make_run().candidate_scope,
            requesting_subject_id="user-1",
            frozen_catalog=catalog,
        )

    await epoch_store.activate("room-1", "create-1", activated_at=NOW)
    first = await host.create_session(
        conversation_id="room-1",
        profile=profile(),
        candidate_scope=make_run().candidate_scope,
        requesting_subject_id="user-1",
        frozen_catalog=catalog,
    )
    assert host.get_session("room-1") is first
    with pytest.raises(SessionConflict, match="already active"):
        await host.create_session(
            conversation_id="room-1",
            profile=profile(),
            candidate_scope=make_run().candidate_scope,
            requesting_subject_id="user-1",
            frozen_catalog=catalog,
        )
    host.drop_session("room-1")
    assert host.get_session("room-1") is None
    with pytest.raises(SessionConflict, match="no active session"):
        await host.continue_run("room-1")


async def test_prompt_runs_the_kernel_and_forwards_lifecycle_events(catalog):
    run_store = InMemoryOrchestratorRunStore()
    epoch_store = InMemoryRoomEpochStore()
    await epoch_store.activate("room-1", "create-1", activated_at=NOW)
    events = []

    async def listener(event):
        events.append(event.event_type)

    host = _host(
        run_store=run_store,
        epoch_store=epoch_store,
        runtime=ScriptedModelRuntime([final_events("done")]),
        listener=listener,
    )
    await host.create_session(
        conversation_id="room-1",
        profile=profile(),
        candidate_scope=make_run().candidate_scope,
        requesting_subject_id="user-1",
        frozen_catalog=catalog,
    )

    result = await host.prompt("room-1", user_message(), client_request_id="req-1")

    assert result.outcome == "final_answer"
    assert {"session_started", "run_started", "run_final_answer_ready"} <= set(events)
    assert "session_idle" in events


@pytest.mark.parametrize("skill_id", ["hotels", None])
async def test_a_sessions_skill_reaches_its_runs_request(catalog, skill_id):
    run_store = InMemoryOrchestratorRunStore()
    epoch_store = InMemoryRoomEpochStore()
    await epoch_store.activate("room-1", "create-1", activated_at=NOW)
    host = _host(
        run_store=run_store,
        epoch_store=epoch_store,
        runtime=ScriptedModelRuntime([final_events("done")]),
        run_factory=DefaultRunFactory(),
    )
    await host.create_session(
        conversation_id="room-1",
        profile=profile(),
        candidate_scope=make_run().candidate_scope,
        requesting_subject_id="user-1",
        frozen_catalog=catalog,
        skill_id=skill_id,
    )

    result = await host.prompt("room-1", user_message(), client_request_id="req-1")

    assert result.run.request.skill_id == skill_id


async def test_a_sessions_profile_deadline_is_its_runs_deadline(catalog):
    # A step's time limit reaches its Run as its profile's deadline.
    run_store = InMemoryOrchestratorRunStore()
    epoch_store = InMemoryRoomEpochStore()
    await epoch_store.activate("room-1", "create-1", activated_at=NOW)
    host = _host(
        run_store=run_store,
        epoch_store=epoch_store,
        runtime=ScriptedModelRuntime([final_events("done")]),
        run_factory=DefaultRunFactory(),
    )
    await host.create_session(
        conversation_id="room-1",
        profile=profile().model_copy(update={"deadline_seconds": 45.0}),
        candidate_scope=make_run().candidate_scope,
        requesting_subject_id="user-1",
        frozen_catalog=catalog,
    )

    result = await host.prompt("room-1", user_message(), client_request_id="req-1")

    run = result.run
    assert run.profile.deadline_seconds == 45.0
    assert run.budget.deadline_at == run.created_at + timedelta(seconds=45)


async def test_observation_sink_reenters_without_a_session_object(catalog):
    run_store = InMemoryOrchestratorRunStore()
    epoch_store = InMemoryRoomEpochStore()
    await epoch_store.activate("room-1", "create-1", activated_at=NOW)
    observed = []

    async def listener(event):
        observed.append(event)

    host = _host(
        run_store=run_store,
        epoch_store=epoch_store,
        listener=listener,
    )

    sink = host.observation_sink()
    assert sink.lifecycle_factory is not None
    run = make_run()
    lifecycle = sink.lifecycle_factory(run)
    assert lifecycle is not None
    await lifecycle(
        "message_completed",
        run,
        {
            "call_id": "call-1",
            "message_kind": "tool_result",
            "result_status": "completed",
        },
    )
    assert len(observed) == 1
    assert observed[0].run_id == run.run_id
    assert observed[0].conversation_id == run.conversation_id
    assert observed[0].payload["result_status"] == "completed"
    assert observed[0].sequence == run.state_version

    await lifecycle("turn_started", run, {})
    await asyncio.sleep(0)
    assert len(observed) == 2
    assert observed[-1].event_type == "turn_started"

    # Re-entry requires an existing Run; a missing Run is a KeyError.
    with pytest.raises(KeyError):
        await host.observation_sink().deliver(
            "run-missing",
            ToolObservation(
                observation_id="obs-1",
                invocation_id="call-1",
                outcome=ToolResult(
                    call_id="call-1",
                    tool_name="agent",
                    status="completed",
                    content=[],
                    artifact_refs=[],
                ),
                observed_at=NOW,
            ),
        )


@pytest.mark.asyncio
async def test_run_addressed_observation_sink_attaches_lifecycle_listener():
    kernel = SimpleNamespace(observe_tool=AsyncMock())
    listener = AsyncMock()
    sink = RunAddressedToolObservationSink(
        run_store=SimpleNamespace(
            load=AsyncMock(
                return_value=SimpleNamespace(status="running", conversation_id="room-1")
            )
        ),
        kernel_factory=lambda _run: kernel,
        signal_factory=lambda: SimpleNamespace(),
        listener=listener,
    )

    observation = ToolObservation(
        observation_id="obs-1",
        invocation_id="call-1",
        outcome=ToolResult(
            call_id="call-1",
            tool_name="agent",
            status="completed",
            content=[],
            artifact_refs=[],
        ),
        observed_at=NOW,
    )

    await sink.deliver("run-1", observation)

    kwargs = kernel.observe_tool.await_args.kwargs
    assert callable(kwargs["lifecycle"])

    run = make_run()
    await kwargs["lifecycle"](
        "message_completed",
        run,
        {"call_id": "call-1", "message_kind": "tool_result"},
    )

    await asyncio.sleep(0)
    listener.assert_awaited_once()
    forwarded = listener.await_args.args[0]
    assert forwarded.event_type == "message_completed"
    assert forwarded.conversation_id == run.conversation_id
    assert forwarded.run_id == run.run_id


async def test_no_hosted_session_canonical_observation_converges_public_lifecycle(
    catalog,
):
    run_store = InMemoryOrchestratorRunStore()
    room_events = InMemoryRoomEventStore()
    epoch_store = InMemoryRoomEpochStore()
    await epoch_store.activate("room-1", "create-1", activated_at=NOW)
    translator = PublicProjectionTranslator()
    published_types: list[str] = []

    async def listener(event):
        public = translator.translate(event)
        if public is None:
            return
        await room_events.append(
            conversation_id=public.conversation_id,
            kind="run_event",
            payload_public={
                "event_id": public.event_id,
                "run_id": public.run_id,
                "seq": public.seq,
                "type": public.kind,
                "payload": public.payload,
                "correlation_id": public.client_request_id,
            },
            event_id=public.event_id,
            run_id=public.run_id,
            ts=NOW,
        )
        published_types.append(public.kind)

    host = _host(
        run_store=run_store,
        epoch_store=epoch_store,
        runtime=ScriptedModelRuntime(
            [
                tool_events(
                    ("wait", "fake_agent_pause", '{"status":"waiting_external"}')
                ),
                final_events("recovered final"),
            ]
        ),
        listener=listener,
        run_factory=DefaultRunFactory(),
    )
    await host.create_session(
        conversation_id="room-1",
        profile=profile(),
        candidate_scope=make_run().candidate_scope,
        requesting_subject_id="user-1",
        frozen_catalog=catalog,
    )
    waiting = await host.prompt("room-1", user_message(), client_request_id="request-1")
    assert waiting.outcome == "waiting_external"
    host.drop_session("room-1")

    await host.observation_sink().deliver(
        waiting.run.run_id,
        ToolObservation(
            observation_id="observation-after-session-loss",
            invocation_id="wait",
            outcome=ToolResult(
                call_id="wait",
                tool_name="fake_agent_pause",
                status="completed",
                content=[],
                artifact_refs=[],
            ),
            observed_at=NOW,
        ),
    )
    completed = await run_store.load(waiting.run.run_id)
    assert completed is not None and completed.status == "completed"
    tool_end = published_types.index("tool_execution_end")
    first_turn_end = published_types.index("turn_end", tool_end)
    final_turn_end = len(published_types) - 1 - published_types[::-1].index("turn_end")
    assert tool_end < first_turn_end < final_turn_end

    # The Kernel marks the public terminal only after the awaited listener has
    # durably appended it to room_events.
    saved = await run_store.load(waiting.run.run_id)
    assert saved is not None
    entry = saved.tool_batches[0].entries[0]
    assert entry.public_terminal_emitted is True
    records = await room_events.read_range("room-1", include_skipped=True)
    assert any(
        row["payload_public"].get("type") == "tool_execution_end" for row in records
    )

    final_message_id = saved.proposed_final_message_id
    assert final_message_id is not None
    await room_events.append(
        conversation_id="room-1",
        kind="agent_response",
        payload_public={
            "message_id": final_message_id,
            "agent_id": "system:hybro",
            "content": "recovered final",
            "client_request_id": "request-1",
            "related_message_id": "user-1",
        },
        event_id=f"agent-response:{final_message_id}",
        run_id=saved.run_id,
        ts=NOW,
    )
    await room_events.append(
        conversation_id="room-1",
        kind="run_event",
        payload_public={
            "event_id": f"public:{saved.run_id}:run_settled",
            "run_id": saved.run_id,
            "seq": saved.state_version,
            "type": "run_settled",
            "payload": {
                "status": "completed",
                "started_at": saved.created_at,
                "settled_at": saved.updated_at,
                "duration_ms": 0,
                "final_message_id": final_message_id,
            },
            "correlation_id": saved.client_request_id,
        },
        event_id=f"public:{saved.run_id}:run_settled",
        run_id=saved.run_id,
        ts=NOW,
    )
    snapshot = await SnapshotService(store=room_events).snapshot("room-1", force=True)
    turn = snapshot["turns"][0]
    assert turn["state"] == "completed"
    assert all(item["status"] != "active" for item in turn["internal_turns"])
    assert all(item.get("status") != "running" for item in turn["activity"])


async def test_no_hosted_session_does_not_checkpoint_public_terminal_before_ack(
    catalog,
):
    run_store = InMemoryOrchestratorRunStore()
    epoch_store = InMemoryRoomEpochStore()
    await epoch_store.activate("room-1", "create-1", activated_at=NOW)
    reject_tool_terminal = False

    async def listener(event):
        if reject_tool_terminal and event.event_type == "tool_execution_completed":
            raise RuntimeError("durable publish rejected")

    host = _host(
        run_store=run_store,
        epoch_store=epoch_store,
        runtime=ScriptedModelRuntime(
            [
                tool_events(
                    ("wait", "fake_agent_pause", '{"status":"waiting_external"}')
                ),
                final_events("must not run"),
            ]
        ),
        listener=listener,
        run_factory=DefaultRunFactory(),
    )
    await host.create_session(
        conversation_id="room-1",
        profile=profile(),
        candidate_scope=make_run().candidate_scope,
        requesting_subject_id="user-1",
        frozen_catalog=catalog,
    )
    waiting = await host.prompt("room-1", user_message(), client_request_id="request-1")
    host.drop_session("room-1")
    reject_tool_terminal = True

    with pytest.raises(RuntimeError, match="durable publish rejected"):
        await host.observation_sink().deliver(
            waiting.run.run_id,
            ToolObservation(
                observation_id="unacknowledged-observation",
                invocation_id="wait",
                outcome=ToolResult(
                    call_id="wait",
                    tool_name="fake_agent_pause",
                    status="completed",
                    content=[],
                    artifact_refs=[],
                ),
                observed_at=NOW,
            ),
        )

    saved = await run_store.load(waiting.run.run_id)
    assert saved is not None
    assert saved.tool_batches[0].entries[0].public_terminal_emitted is False
    assert saved.status == "running"


class CancellationAwareBlockingModelRuntime:
    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def stream_turn(self, request, *, signal):
        self.started.set()
        yield ModelStreamEvent(kind="attempt_started", attempt=1)
        await signal.wait()
        yield ModelStreamEvent(
            kind="attempt_failed",
            attempt=1,
            error_class="aborted",
            retryable=False,
        )
        yield ModelStreamEvent(
            kind="error",
            attempt=1,
            error_class="aborted",
            retryable=False,
            error_code="aborted",
        )


async def test_router_user_cancellation_terminalizes_live_canonical_run(catalog):
    run_store = InMemoryOrchestratorRunStore()
    epoch_store = InMemoryRoomEpochStore()
    await epoch_store.activate("room-1", "create-1", activated_at=NOW)
    blocking = CancellationAwareBlockingModelRuntime()
    events = []

    async def listener(event):
        events.append(event)

    host = _host(
        run_store=run_store,
        epoch_store=epoch_store,
        runtime=blocking,
        listener=listener,
        run_factory=DefaultRunFactory(),
    )
    await host.create_session(
        conversation_id="room-1",
        profile=profile(),
        candidate_scope=make_run().candidate_scope,
        requesting_subject_id="user-1",
        frozen_catalog=catalog,
    )

    class CancellationCoordinator:
        async def cancel_run(
            self, run_id, *, reason, deletion_id=None, notify_remote=False
        ):
            assert reason == "user:user-1"
            assert deletion_id is None
            assert notify_remote is True
            return {f"call:{run_id}": "canceled"}

    router = DualRuntimeRouter(
        runtime=type(
            "Runtime",
            (),
            {
                "run_store": run_store,
                "session_host": host,
                "cancellation_coordinator": CancellationCoordinator(),
            },
        )()
    )
    prompt_task = asyncio.create_task(
        host.prompt("room-1", user_message(), client_request_id="request-1")
    )
    await blocking.started.wait()

    results = await router.route_cancellation_by_user_message(
        "user-1", reason="user:user-1"
    )
    result = await prompt_task

    assert results == CancellationAck(
        status="canceled", cancellation_applied=True, reconciled=True
    )
    assert result.outcome == "cancellation_pending"
    run = next(iter(run_store.runs.values()))
    assert run.status == "canceled"
    assert run.active_internal_turn_id is None
    assert any(
        event.event_type == "message_completed"
        and event.payload.get("disposition") == "aborted"
        for event in events
    )
    assert any(
        event.event_type == "turn_completed"
        and event.payload.get("status") == "aborted"
        for event in events
    )


async def test_interrupt_requires_durable_cancellation_before_reconciliation(catalog):
    run_store = InMemoryOrchestratorRunStore()
    epoch_store = InMemoryRoomEpochStore()
    await epoch_store.activate("room-1", "create-1", activated_at=NOW)
    blocking = CancellationAwareBlockingModelRuntime()
    events = []

    async def listener(event):
        events.append(event)

    host = _host(
        run_store=run_store,
        epoch_store=epoch_store,
        runtime=blocking,
        listener=listener,
        run_factory=DefaultRunFactory(),
    )
    await host.create_session(
        conversation_id="room-1",
        profile=profile(),
        candidate_scope=make_run().candidate_scope,
        requesting_subject_id="user-1",
        frozen_catalog=catalog,
    )

    prompt_task = asyncio.create_task(
        host.prompt("room-1", user_message(), client_request_id="request-1")
    )
    await blocking.started.wait()
    run = next(iter(run_store.runs.values()))
    command_id = f"cancel:{run.run_id}:user_requested"
    requested = await run_store.request_cancellation(
        run.run_id,
        expected_state_version=run.state_version,
        command_id=command_id,
        cause="user_requested",
        requested_at=NOW,
    )
    assert requested.run is not None
    await host.interrupt_run(requested.run, command_id)
    result = await prompt_task
    assert result.outcome == "cancellation_pending"
    pending = await run_store.load(run.run_id)
    assert pending is not None and pending.status == "canceling"

    await host.reconcile_cancellation(pending)
    saved = await run_store.load(run.run_id)
    assert saved is not None and saved.status == "canceled"
    assert saved.active_internal_turn_id is None
    await asyncio.sleep(0)
    assert any(
        event.event_type == "message_completed"
        and event.payload.get("disposition") == "aborted"
        for event in events
    ), [(event.event_type, event.payload) for event in events]
    assert any(
        event.event_type == "turn_completed"
        and event.payload.get("status") == "aborted"
        for event in events
    )
    assert not any(event.event_type == "run_canceled" for event in events)


class BlockingModelRuntime:
    """Streams an attempt start and then blocks until the task is cancelled."""

    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def stream_turn(self, request, *, signal):
        self.started.set()
        yield ModelStreamEvent(kind="attempt_started", attempt=1)
        await asyncio.Event().wait()


async def test_shutdown_cancels_tasks_without_persisting_terminal_state(catalog):
    run_store = InMemoryOrchestratorRunStore()
    epoch_store = InMemoryRoomEpochStore()
    await epoch_store.activate("room-1", "create-1", activated_at=NOW)
    blocking = BlockingModelRuntime()
    host = _host(
        run_store=run_store,
        epoch_store=epoch_store,
        runtime=blocking,
    )
    await host.create_session(
        conversation_id="room-1",
        profile=profile(),
        candidate_scope=make_run().candidate_scope,
        requesting_subject_id="user-1",
        frozen_catalog=catalog,
    )

    prompt_task = asyncio.create_task(
        host.prompt("room-1", user_message(), client_request_id="request-1")
    )
    await blocking.started.wait()

    await host.shutdown()
    with pytest.raises(asyncio.CancelledError):
        await prompt_task

    # An interrupted execution is failed, not handed back to recovery.
    run_id = run_store.runs
    assert run_id
    run = next(iter(run_id.values()))
    assert run.status == "failed"
    assert run.terminal_reason == "interrupted"
    assert run.recovery_claim.owner_id is None
    assert run.recovery_claim.lease_expires_at is None


@pytest.mark.parametrize("failure", ["recoverable", "bug", "cancellation"])
async def test_host_only_schedules_typed_recoverable_failures(catalog, failure):
    error = {
        "recoverable": RecoverableCheckpointError("publication uncertain"),
        "bug": RuntimeError("programming defect"),
        "cancellation": asyncio.CancelledError(),
    }[failure]

    class FailingModel:
        async def stream_turn(self, request, *, signal):
            raise error
            yield  # pragma: no cover - iterator contract

    store = InMemoryOrchestratorRunStore()
    epochs = InMemoryRoomEpochStore()
    await epochs.activate("room-1", "create-1", activated_at=NOW)
    host = _host(run_store=store, epoch_store=epochs, runtime=FailingModel())
    await host.create_session(
        conversation_id="room-1",
        profile=profile(),
        candidate_scope=make_run().candidate_scope,
        requesting_subject_id="user-1",
        frozen_catalog=catalog,
    )
    with pytest.raises(type(error)):
        await host.prompt("room-1", user_message(), client_request_id="request-1")
    current = next(iter(store.runs.values()))
    assert current.status == "running"
    if failure == "recoverable":
        assert (
            current.created_at
            < current.recovery_claim.next_attempt_at
            < current.budget.deadline_at
        )
    else:
        assert current.recovery_claim.next_attempt_at == current.budget.deadline_at


async def test_failed_recovery_scheduling_is_logged_with_run_ids(catalog, caplog):
    class FailingModel:
        async def stream_turn(self, request, *, signal):
            raise RecoverableCheckpointError("publication uncertain")
            yield  # pragma: no cover - iterator contract

    store = InMemoryOrchestratorRunStore()
    epochs = InMemoryRoomEpochStore()
    await epochs.activate("room-1", "create-1", activated_at=NOW)
    host = _host(run_store=store, epoch_store=epochs, runtime=FailingModel())
    await host.create_session(
        conversation_id="room-1",
        profile=profile(),
        candidate_scope=make_run().candidate_scope,
        requesting_subject_id="user-1",
        frozen_catalog=catalog,
    )
    session = host._require_session("room-1")
    session.schedule_recovery = AsyncMock(side_effect=RuntimeError("secret-detail"))

    with caplog.at_level(
        logging.ERROR, logger="execution.orchestrator.a2a_runtime.observations"
    ):
        with pytest.raises(RecoverableCheckpointError):
            await host.prompt("room-1", user_message(), client_request_id="request-1")

    run = next(iter(store.runs.values()))
    [record] = [
        r for r in caplog.records if r.getMessage() == "run_recovery_schedule_failed"
    ]
    assert record.run_id == run.run_id
    assert record.conversation_id == "room-1"
    assert record.error_type == "RuntimeError"
    assert "secret-detail" not in caplog.text


# -- A Step's session -----------------------------------------------------------


def _step_host(
    *,
    run_store,
    epoch_store,
    runtime=None,
    listener=None,
    run_factory=None,
):
    """A host whose kernels run ``passthrough`` Runs against one fake Agent."""

    def kernel_for_catalog(_snapshot) -> OrchestratorKernel:
        return build_kernel(
            run_store,
            tool_runtime=runtime or AgentRuntime(),
            tool_catalog=StaticFakeToolCatalog([agent_tool(AGENT, "Travel")]),
            clock=SystemClock(),
            id_factory=UUIDFactory(),
        )

    return RoomSessionHost(
        kernel_factory=kernel_for_catalog,
        run_store=run_store,
        epoch_store=epoch_store,
        listener=listener,
        run_factory=run_factory,
    )


class BlockingAgent(AgentRuntime):
    """An Agent whose call answers only to the cancellation signal."""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()

    async def execute(self, invocation, acceptance, *, signal):
        self.started.set()
        await signal.wait()
        raise asyncio.CancelledError


async def _hosted_step(catalog, *, runtime, listener=None, **session_args):
    """A host with the session of Run ``run-1``, keyed by that Run."""
    run_store = InMemoryOrchestratorRunStore()
    epoch_store = InMemoryRoomEpochStore()
    await epoch_store.activate("room-1", "create-1", activated_at=NOW)
    host = _step_host(
        run_store=run_store,
        epoch_store=epoch_store,
        runtime=runtime,
        listener=listener,
        run_factory=_PreparedRunFactory("run-1", DefaultRunFactory()),
    )
    await host.create_session(
        **{
            "conversation_id": "room-1",
            "profile": passthrough_profile(),
            "candidate_scope": make_passthrough_run().candidate_scope,
            "requesting_subject_id": "user-1",
            "frozen_catalog": catalog,
            "session_key": "run-1",
            **session_args,
        }
    )
    return host, run_store


def _prompt_step(host):
    return host.prompt("run-1", user_message(), client_request_id="request-1")


async def test_a_steps_prompt_runs_the_kernel_and_forwards_lifecycle_events(catalog):
    events = []

    async def listener(event):
        events.append(event.event_type)

    runtime = AgentRuntime()
    runtime.answers[AGENT] = [answer("done")]
    host, _store = await _hosted_step(catalog, runtime=runtime, listener=listener)

    result = await _prompt_step(host)

    assert result.outcome == "final_answer"
    assert runtime.tasks == ["hello"]
    assert {"session_started", "run_started", "run_final_answer_ready"} <= set(events)
    assert "session_idle" in events


@pytest.mark.parametrize("skill_id", ["hotels", None])
async def test_a_step_sessions_skill_reaches_its_runs_request(catalog, skill_id):
    runtime = AgentRuntime()
    runtime.answers[AGENT] = [answer("done")]
    host, _store = await _hosted_step(catalog, runtime=runtime, skill_id=skill_id)

    result = await _prompt_step(host)

    assert result.run.request.skill_id == skill_id


async def test_a_step_sessions_time_limit_is_its_runs_deadline(catalog):
    # A step's time limit reaches its Run as its profile's deadline.
    runtime = AgentRuntime()
    runtime.answers[AGENT] = [answer("done")]
    host, _store = await _hosted_step(
        catalog,
        runtime=runtime,
        profile=passthrough_profile().model_copy(update={"deadline_seconds": 45.0}),
    )

    run = (await _prompt_step(host)).run

    assert run.profile.deadline_seconds == 45.0
    assert run.budget.deadline_at == run.created_at + timedelta(seconds=45)


async def test_a_late_result_after_a_step_lost_its_session_converges_its_room(catalog):
    """The sink completes the Step, and every public row closes in order."""
    room = RoomLog()
    store = None

    async def listener(event):
        await room.lifecycle(
            event.event_type, await store.load(event.run_id), event.payload
        )

    runtime = AgentRuntime()
    runtime.answers[AGENT] = [waiting()]
    host, store = await _hosted_step(catalog, runtime=runtime, listener=listener)
    parked = await _prompt_step(host)
    assert parked.outcome == "waiting_external"
    assert host.get_session("run-1") is None

    await host.observation_sink().deliver(
        "run-1",
        _complete(
            _agent_entry(parked.run),
            "recovered final",
            observation_id="observation-after-session-loss",
        ),
    )

    completed = await store.load("run-1")
    assert completed.status == "completed"
    assert _final_text(completed) == "recovered final"
    types = await room.public_types()
    tool_end = types.index("tool_execution_end")
    first_turn_end = types.index("turn_end", tool_end)
    final_turn_end = len(types) - 1 - types[::-1].index("turn_end")
    assert tool_end < first_turn_end < final_turn_end
    # The kernel marks the public terminal only after the awaited listener
    # has appended it to the room.
    assert _agent_entry(completed).public_terminal_emitted is True

    await room.settle(completed)
    turn = await room.snapshot_turn(completed)
    assert turn["state"] == "completed"
    assert all(item["status"] != "active" for item in turn["internal_turns"])
    assert all(item.get("status") != "running" for item in turn["activity"])


async def test_a_steps_public_terminal_is_not_checkpointed_before_its_ack(catalog):
    reject_tool_terminal = False

    async def listener(event):
        if reject_tool_terminal and event.event_type == "tool_execution_completed":
            raise RuntimeError("durable publish rejected")

    runtime = AgentRuntime()
    runtime.answers[AGENT] = [waiting()]
    host, store = await _hosted_step(catalog, runtime=runtime, listener=listener)
    parked = await _prompt_step(host)
    reject_tool_terminal = True

    with pytest.raises(RuntimeError, match="durable publish rejected"):
        await host.observation_sink().deliver(
            "run-1",
            _complete(_agent_entry(parked.run), "late", observation_id="unacked"),
        )

    saved = await store.load("run-1")
    assert _agent_entry(saved).state == "terminal"
    assert _agent_entry(saved).public_terminal_emitted is False
    assert saved.status == "running"


def _closed_the_call(events) -> bool:
    """The canceled call's row ended, then its turn ended as aborted."""
    ends = [
        (event.event_type, event.payload.get("status"))
        for event in events
        if event.event_type in {"tool_execution_completed", "turn_completed"}
    ]
    return ends == [
        ("tool_execution_completed", "canceled"),
        ("turn_completed", "aborted"),
    ]


async def test_a_user_cancellation_terminalizes_a_live_step(catalog):
    events = []

    async def listener(event):
        events.append(event)

    blocking = BlockingAgent()
    host, store = await _hosted_step(catalog, runtime=blocking, listener=listener)

    class CancellationCoordinator:
        async def cancel_run(
            self, run_id, *, reason, deletion_id=None, notify_remote=False
        ):
            assert reason == "user:user-1"
            assert deletion_id is None
            assert notify_remote is True
            return {f"call:{run_id}": "canceled"}

    router = DualRuntimeRouter(
        runtime=SimpleNamespace(
            run_store=store,
            session_host=host,
            cancellation_coordinator=CancellationCoordinator(),
        )
    )
    prompt_task = asyncio.create_task(_prompt_step(host))
    await blocking.started.wait()

    ack = await router.route_cancellation_by_user_message(
        "user-1", reason="user:user-1"
    )
    result = await asyncio.wait_for(prompt_task, 5)

    assert ack == CancellationAck(
        status="canceled", cancellation_applied=True, reconciled=True
    )
    # The cancel settled the Run before its pass read it again.
    assert result.outcome == "aborted"
    run = store.runs["run-1"]
    assert run.status == "canceled"
    assert run.active_internal_turn_id is None
    assert _closed_the_call(events)


async def test_an_interrupt_leaves_a_step_canceling_until_it_is_reconciled(catalog):
    events = []

    async def listener(event):
        events.append(event)

    blocking = BlockingAgent()
    host, store = await _hosted_step(catalog, runtime=blocking, listener=listener)
    prompt_task = asyncio.create_task(_prompt_step(host))
    await blocking.started.wait()
    run = store.runs["run-1"]
    command_id = "cancel:run-1:user_requested"
    requested = await store.request_cancellation(
        "run-1",
        expected_state_version=run.state_version,
        command_id=command_id,
        cause="user_requested",
        requested_at=NOW,
    )

    assert await host.interrupt_run(requested.run, command_id) is True

    result = await asyncio.wait_for(prompt_task, 5)
    assert result.outcome == "cancellation_pending"
    pending = await store.load("run-1")
    assert pending.status == "canceling"
    assert not _closed_the_call(events)

    await host.reconcile_cancellation(pending)

    saved = await store.load("run-1")
    assert saved.status == "canceled"
    assert saved.active_internal_turn_id is None
    assert _closed_the_call(events)
    assert not any(event.event_type == "run_canceled" for event in events)


async def test_shutdown_ends_a_live_step_as_interrupted(catalog):
    blocking = BlockingAgent()
    host, store = await _hosted_step(catalog, runtime=blocking)
    prompt_task = asyncio.create_task(_prompt_step(host))
    await blocking.started.wait()

    await host.shutdown()
    with pytest.raises(asyncio.CancelledError):
        await prompt_task

    # An interrupted execution is failed, not handed back to recovery.
    run = store.runs["run-1"]
    assert run.status == "failed"
    assert run.terminal_reason == "interrupted"
    assert run.recovery_claim.owner_id is None
    assert run.recovery_claim.lease_expires_at is None


def _unpublishable_question(error: BaseException) -> AgentRuntime:
    """The Agent asks, and publishing its question raises ``error``."""
    runtime = AgentRuntime()
    runtime.answers[AGENT] = [question()]
    runtime.publish_error = error
    return runtime


@pytest.mark.parametrize("failure", ["recoverable", "bug", "cancellation"])
async def test_only_a_typed_failure_schedules_a_steps_recovery_early(catalog, failure):
    error = {
        "recoverable": RecoverableCheckpointError("publication uncertain"),
        "bug": RuntimeError("programming defect"),
        "cancellation": asyncio.CancelledError(),
    }[failure]
    host, store = await _hosted_step(catalog, runtime=_unpublishable_question(error))

    with pytest.raises(type(error)):
        await _prompt_step(host)

    current = store.runs["run-1"]
    assert current.status == "running"
    if failure == "recoverable":
        assert (
            current.created_at
            < current.recovery_claim.next_attempt_at
            < current.budget.deadline_at
        )
    else:
        assert current.recovery_claim.next_attempt_at == current.budget.deadline_at


async def test_a_steps_failed_recovery_scheduling_is_logged_with_run_ids(
    catalog, caplog
):
    host, _store = await _hosted_step(
        catalog,
        runtime=_unpublishable_question(
            RecoverableCheckpointError("publication uncertain")
        ),
    )
    session = host.get_session("run-1")
    session.schedule_recovery = AsyncMock(side_effect=RuntimeError("secret-detail"))

    with caplog.at_level(
        logging.ERROR, logger="execution.orchestrator.a2a_runtime.observations"
    ):
        with pytest.raises(RecoverableCheckpointError):
            await _prompt_step(host)

    [record] = [
        r for r in caplog.records if r.getMessage() == "run_recovery_schedule_failed"
    ]
    assert record.run_id == "run-1"
    assert record.conversation_id == "room-1"
    assert record.error_type == "RuntimeError"
    assert "secret-detail" not in caplog.text
