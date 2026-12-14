"""Delivering a client's pass on to the held question's Run."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import container
from execution.model_loop import model_loop_for
from execution.orchestrator.a2a_runtime.observations import (
    RunAddressedToolObservationSink,
)
from execution.orchestrator.kernel import KernelConflict, OrchestratorKernel
from execution.orchestrator.models import (
    AssistantMessage,
    OrchestratorRunState,
    ResolvedTool,
    ToolBatchEntry,
    ToolBindingRef,
    ToolCall,
    ToolCallBatch,
    ToolDefinition,
    ToolInteractionQuestion,
    ToolInvocation,
    ToolObservation,
    ToolResult,
)
from execution.orchestrator.run_state import (
    SURFACE_AGENT_QUESTIONS_TOOL_NAME,
    client_question_action_observation,
)
from execution.orchestrator.session import interrupted_run_needs_settlement
from execution.repository.orchestrator.run_store import MongoOrchestratorRunStore
from tests.orchestrator_harness.fake_tools import RecordingFakeToolRuntime
from tests.orchestrator_harness.in_memory import (
    InMemoryOrchestratorRunStore,
    InMemoryProjectionDriver,
)
from tests.test_orchestrator_a2a_mongo_parity import FakeCollection
from tests.test_orchestrator_passthrough import make_passthrough_run

from ._orchestrator_helpers import NOW, FixedClock, FixedIDs, NeverCancelled

CALL_ID = "call-1"
CALL_RECORD_ID = "call-rec-1"
INTERACTION_ID = "inter-1"
REVISION = 3


def _question() -> ToolInteractionQuestion:
    return ToolInteractionQuestion(
        question_id="q-1",
        prompt="Which date?",
        answer_kind="text",
    )


def held_run(
    *,
    status: str = "waiting_external",
    interaction_id: str = INTERACTION_ID,
    revision: int | None = REVISION,
    processed: list[str] | None = None,
) -> OrchestratorRunState:
    run = make_passthrough_run()
    call = ToolCall(
        call_id=CALL_ID, tool_name="agent_travel", arguments={"task": "hello"}
    )
    assistant = AssistantMessage(
        message_id="assistant-1",
        content=[],
        tool_calls=[call],
        finish_reason="tool_calls",
        usage=None,
        created_at=NOW,
    )
    surface = AssistantMessage(
        message_id="assistant-surface",
        content=[],
        tool_calls=[
            ToolCall(
                call_id="call-surface",
                tool_name=SURFACE_AGENT_QUESTIONS_TOOL_NAME,
                arguments={},
            )
        ],
        finish_reason="tool_calls",
        usage=None,
        created_at=NOW,
    )
    invocation = ToolInvocation(
        invocation_id=CALL_ID,
        run_id=run.run_id,
        expected_run_version=run.state_version,
        assistant_message_id="assistant-1",
        source_index=0,
        causation_id="cause-1",
        idempotency_key="idem-1",
        tool=ResolvedTool(
            definition=ToolDefinition(
                name="agent_travel",
                label="Travel",
                description="Travel Agent",
                input_schema={"type": "object"},
                execution_mode="parallel",
                side_effect_level="external",
            ),
            binding=ToolBindingRef(
                binding_id="fake:agent_travel", binding_digest="digest"
            ),
        ),
        arguments={"task": "hello"},
        deadline_at=NOW,
    )
    held = ToolBatchEntry(
        call_id=CALL_ID,
        invocation=invocation,
        assistant_message_id="assistant-1",
        source_index=0,
        tool_name="agent_travel",
        state="input_required",
        presented=True,
        presentation_id="prs_held",
        interaction_id=interaction_id,
        interaction_fingerprint=f"fp:{interaction_id}",
        interaction_questions=[_question()],
        suspended_call_record_id=CALL_RECORD_ID,
        held_interaction_id=interaction_id,
        processed_observation_ids=list(processed or []),
    )
    passed_on = ToolBatchEntry(
        call_id="call-surface",
        assistant_message_id="assistant-surface",
        source_index=0,
        tool_name=SURFACE_AGENT_QUESTIONS_TOOL_NAME,
        state="terminal",
        presentation_id="prs_held",
        buffered_terminal_result=ToolResult(
            call_id="call-surface",
            tool_name=SURFACE_AGENT_QUESTIONS_TOOL_NAME,
            status="completed",
            content=[],
            artifact_refs=[],
        ),
    )
    return run.model_copy(
        update={
            "status": status,  # type: ignore[arg-type]
            "transcript": [*run.transcript, assistant, surface],
            "tool_batches": [
                ToolCallBatch(assistant_message_id="assistant-1", entries=[held]),
                ToolCallBatch(
                    assistant_message_id="assistant-surface",
                    entries=[passed_on],
                    results_flushed=True,
                ),
            ],
        }
    )


def _kernel(
    run: OrchestratorRunState,
    *,
    run_store: InMemoryOrchestratorRunStore | None = None,
    tool_runtime: RecordingFakeToolRuntime | None = None,
) -> tuple[OrchestratorKernel, InMemoryOrchestratorRunStore]:
    store = run_store or InMemoryOrchestratorRunStore()
    store.runs[run.run_id] = run
    kernel = OrchestratorKernel(
        model_loop=model_loop_for,
        run_store=store,
        model_runtime=object(),  # type: ignore[arg-type]
        tool_runtime=tool_runtime or RecordingFakeToolRuntime(),
        tool_catalog=None,
        context_compiler=object(),  # type: ignore[arg-type]
        budget_policy=object(),  # type: ignore[arg-type]
        projection_driver=InMemoryProjectionDriver(store),
        clock=FixedClock(),
        id_factory=FixedIDs(),
    )
    return kernel, store


def pass_on(
    *,
    interaction_id: str = INTERACTION_ID,
    revision: int = REVISION,
    call_id: str = CALL_ID,
) -> ToolObservation:
    return client_question_action_observation(
        call_id=call_id,
        interaction_id=interaction_id,
        interaction_revision=revision,
        observed_at=NOW,
    )


@pytest.mark.asyncio
async def test_a_pass_on_is_checkpointed_once_and_reenters_the_run():
    run = held_run()
    kernel, store = _kernel(run)

    result = await kernel.observe_tool(run.run_id, pass_on(), signal=NeverCancelled())

    latest = store.runs[run.run_id]
    assert result.outcome == "waiting_external"
    assert latest.status == "waiting_external"
    entry = latest.tool_batches[0].entries[0]
    assert entry.held_interaction_id == INTERACTION_ID
    assert entry.state == "input_required"
    assert entry.processed_observation_ids == [f"pass_on:{INTERACTION_ID}:{REVISION}"]
    # The observation checkpoint and the re-entry's wait checkpoint ran in the
    # same call, after this Run was put in the held state by hand.
    assert latest.state_version == run.state_version + 2


@pytest.mark.asyncio
async def test_a_repeated_pass_on_is_deduplicated():
    run = held_run()
    kernel, store = _kernel(run)
    observation = pass_on()
    await kernel.observe_tool(run.run_id, observation, signal=NeverCancelled())
    after_first = store.runs[run.run_id]

    result = await kernel.observe_tool(run.run_id, observation, signal=NeverCancelled())

    assert result.outcome == "waiting_external"
    assert store.runs[run.run_id].state_version == after_first.state_version
    assert store.runs[run.run_id].tool_batches[0].entries[
        0
    ].processed_observation_ids == [observation.observation_id]


@pytest.mark.asyncio
async def test_a_pass_on_of_the_next_question_is_a_new_action():
    run = held_run()
    kernel, store = _kernel(run)
    await kernel.observe_tool(run.run_id, pass_on(), signal=NeverCancelled())
    current = store.runs[run.run_id]
    entry = (
        current.tool_batches[0]
        .entries[0]
        .model_copy(
            update={
                "interaction_id": "inter-2",
                "interaction_fingerprint": "fp:inter-2",
                "held_interaction_id": "inter-2",
            }
        )
    )
    store.runs[run.run_id] = current.model_copy(
        update={
            "tool_batches": [
                current.tool_batches[0].model_copy(update={"entries": [entry]}),
                current.tool_batches[1],
            ]
        }
    )

    await kernel.observe_tool(
        run.run_id,
        pass_on(interaction_id="inter-2", revision=1),
        signal=NeverCancelled(),
    )

    processed = (
        store.runs[run.run_id].tool_batches[0].entries[0].processed_observation_ids
    )
    assert processed == [f"pass_on:{INTERACTION_ID}:{REVISION}", "pass_on:inter-2:1"]


def test_an_answers_pass_on_shares_the_identity():
    first = pass_on()
    again = pass_on()

    assert first.observation_id == again.observation_id


@pytest.mark.asyncio
async def test_a_terminal_run_refuses_a_new_pass_on():
    run = held_run(status="completed")
    kernel, store = _kernel(run)

    with pytest.raises(KernelConflict):
        await kernel.observe_tool(run.run_id, pass_on(), signal=NeverCancelled())

    assert store.runs[run.run_id].state_version == run.state_version


@pytest.mark.asyncio
async def test_a_canceling_run_refuses_a_new_pass_on():
    run = held_run(status="canceling").model_copy(
        update={
            "cancellation_command_id": "cancel-1",
            "cancellation_requested_at": NOW,
            "cancellation_cause": "user_requested",
        }
    )
    kernel, _store = _kernel(run)

    with pytest.raises(KernelConflict):
        await kernel.observe_tool(run.run_id, pass_on(), signal=NeverCancelled())


@pytest.mark.asyncio
async def test_the_run_addressed_sink_delivers_a_pass_on_without_a_live_session():
    run = held_run()
    held_kernel, store = _kernel(run)
    sink = RunAddressedToolObservationSink(
        run_store=store,
        kernel_factory=lambda loaded: held_kernel,
        signal_factory=NeverCancelled,
        clock=FixedClock(),
    )

    await sink.deliver(run.run_id, pass_on())

    latest = store.runs[run.run_id]
    assert latest.tool_batches[0].entries[0].processed_observation_ids == [
        pass_on().observation_id
    ]
    assert latest.status == "waiting_external"


def _answer_runtime(sessions: dict[str, object]) -> SimpleNamespace:
    host = SimpleNamespace(
        get_session=sessions.get,
        observe_tool=AsyncMock(return_value="observed"),
    )
    sink = SimpleNamespace(deliver=AsyncMock(return_value="delivered"))
    return SimpleNamespace(session_host=host, observation_sink=sink)


async def test_a_pass_on_never_uses_a_live_session():
    runtime = _answer_runtime(
        {
            "run-1": SimpleNamespace(owns_run=lambda candidate: candidate == "run-1"),
            "room-1": SimpleNamespace(owns_run=lambda candidate: candidate == "run-1"),
        }
    )
    run = SimpleNamespace(run_id="run-1", conversation_id="room-1")

    result = await container._deliver_client_question_action(
        runtime, run, "observation"
    )

    assert result == "delivered"
    runtime.session_host.observe_tool.assert_not_awaited()
    runtime.observation_sink.deliver.assert_awaited_once_with("run-1", "observation")


def test_a_pass_on_waits_while_a_driver_holds_the_lease():
    run = SimpleNamespace(recovery_claim=SimpleNamespace(owner_id="session:room-1"))

    assert container.client_question_action_busy(run) is True
    run = SimpleNamespace(recovery_claim=SimpleNamespace(owner_id=None))
    assert container.client_question_action_busy(run) is False


@pytest.mark.asyncio
async def test_a_pass_on_to_a_live_run_raises_busy_before_delivery():
    runtime = _answer_runtime({})
    run = SimpleNamespace(
        run_id="run-1",
        conversation_id="room-1",
        recovery_claim=SimpleNamespace(owner_id="session:room-1"),
    )

    with pytest.raises(container.ClientQuestionActionBusy):
        await container.deliver_client_question_action(runtime, run, "observation")

    runtime.observation_sink.deliver.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_lease_held_by_an_expired_owner_is_still_busy():
    store = MongoOrchestratorRunStore(FakeCollection(), FakeCollection())
    stored = held_run()
    await store.create(stored, command_id="create:run-1")
    owner = "session:room-1"
    claimed_at = NOW
    claimed = await store.claim_recovery(
        stored.run_id,
        expected_state_version=stored.state_version,
        owner_id=owner,
        lease_expires_at=claimed_at + timedelta(seconds=1),
        claimed_at=claimed_at,
        allow_scheduled=True,
    )
    assert claimed.run is not None
    loaded = await store.load(stored.run_id)
    assert loaded is not None
    assert container.client_question_action_busy(loaded) is True
    # A held Run is not interrupted when its driver's lease lapses.
    assert interrupted_run_needs_settlement(loaded.status, owner) is False


@pytest.mark.asyncio
async def test_recovery_releases_an_expired_owner_and_a_pass_on_is_accepted():
    store = MongoOrchestratorRunStore(FakeCollection(), FakeCollection())
    stored = held_run()
    await store.create(stored, command_id="create:run-1")
    owner = "recovery:token"
    claimed = await store.claim_recovery(
        stored.run_id,
        expected_state_version=stored.state_version,
        owner_id=owner,
        lease_expires_at=NOW + timedelta(seconds=1),
        claimed_at=NOW,
        allow_scheduled=True,
    )
    assert claimed.run is not None

    released = await store.release_recovery(
        stored.run_id,
        expected_state_version=claimed.run.state_version,
        owner_id=owner,
        next_attempt_at=None,
    )

    assert released.run is not None
    assert released.run.status == "waiting_external"
    assert container.client_question_action_busy(released.run) is False
