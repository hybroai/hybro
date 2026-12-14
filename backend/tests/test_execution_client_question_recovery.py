"""A held client question survives recovery and a cancel, on a real store."""

from __future__ import annotations

from datetime import timedelta

import pytest

from execution.model_loop import model_loop_for
from execution.model_loop.context import ContextCompiler
from execution.orchestrator.budget import BudgetPolicy
from execution.orchestrator.kernel import OrchestratorKernel
from execution.orchestrator.models import RecoveryClaim
from execution.repository.orchestrator.run_store import MongoOrchestratorRunStore
from tests._in_memory_mongo import collection
from tests.orchestrator_harness.fake_tools import StaticFakeToolCatalog
from tests.orchestrator_harness.in_memory import InMemoryProjectionDriver
from tests.test_orchestrator_passthrough import (
    AGENT,
    AgentRuntime,
    agent_tool,
    make_passthrough_kernel,
    question,
)

from ._orchestrator_helpers import (
    NOW,
    FixedClock,
    FixedIDs,
    NeverCancelled,
    ScriptedModelRuntime,
)
from .test_orchestrator_passthrough import _opted_in_run


async def _held_run():
    run = _opted_in_run()
    kernel, _store, _model, runtime, history, run_id = await make_passthrough_kernel(
        run=run
    )
    runtime.answers[AGENT] = [question()]
    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    assert result.outcome == "waiting_external"
    return result.run


def _real_store() -> MongoOrchestratorRunStore:
    return MongoOrchestratorRunStore(
        collection("orchestrator_runs"),
        collection("orchestrator_recovery_leases"),
    )


def _kernel(
    store: MongoOrchestratorRunStore, runtime: AgentRuntime
) -> OrchestratorKernel:
    return OrchestratorKernel(
        model_loop=model_loop_for,
        run_store=store,
        model_runtime=ScriptedModelRuntime([]),
        tool_runtime=runtime,
        tool_catalog=StaticFakeToolCatalog([agent_tool(AGENT, "Travel")]),
        context_compiler=ContextCompiler(),
        budget_policy=BudgetPolicy(),
        projection_driver=InMemoryProjectionDriver(store),
        clock=FixedClock(),
        id_factory=FixedIDs(),
    )


async def _claim(store: MongoOrchestratorRunStore, run_id: str):
    run = await store.load(run_id)
    assert run is not None
    claimed = await store.claim_recovery(
        run_id,
        expected_state_version=run.state_version,
        owner_id="recovery-1",
        lease_expires_at=NOW + timedelta(minutes=1),
        claimed_at=NOW,
        allow_scheduled=True,
    )
    assert claimed.outcome in {"accepted", "replayed"}
    return run


@pytest.mark.asyncio
async def test_recovery_replays_a_held_run_without_surfacing_or_holding_again():
    held = await _held_run()
    due = held.model_copy(
        update={
            "recovery_claim": RecoveryClaim(next_attempt_at=NOW - timedelta(hours=1))
        }
    )
    store = _real_store()
    await store.collection.insert_one(due.model_dump(mode="python"))
    await _claim(store, due.run_id)
    runtime = AgentRuntime()

    result = await _kernel(store, runtime).run(due.run_id, signal=NeverCancelled())

    assert result.outcome == "waiting_external"
    assert result.run.status == "waiting_external"
    assert result.run.tool_batches[0].entries[0].held_interaction_id == "interaction-1"
    assert runtime.client_questions == []
    assert runtime.published == []


@pytest.mark.asyncio
async def test_a_recovered_cancel_abandons_a_held_question_without_a_record():
    held = await _held_run()
    due = held.model_copy(
        update={
            "recovery_claim": RecoveryClaim(next_attempt_at=NOW - timedelta(hours=1))
        }
    )
    store = _real_store()
    await store.collection.insert_one(due.model_dump(mode="python"))
    await _claim(store, due.run_id)
    entry = due.tool_batches[0].entries[0]
    runtime = AgentRuntime()
    runtime.parked["parent-1"] = (entry.call_id, entry.tool_name)

    result = await _kernel(store, runtime).terminalize(
        due.run_id,
        status="canceled",
        reason="client_canceled",
        cancellation_cause="user_requested",
    )

    assert result.run.status == "canceled"
    assert runtime.client_questions == []
    assert runtime.abandoned == [("parent-1", "interaction-1")]


@pytest.mark.asyncio
async def test_a_refused_publication_is_retried_only_while_its_call_still_awaits():
    from types import SimpleNamespace

    from execution.orchestrator.kernel import SURFACE_AGENT_QUESTIONS_TOOL_NAME
    from execution.orchestrator.models import ToolResult

    store = _real_store()
    runtime = AgentRuntime()
    kernel = _kernel(store, runtime)
    entry = SimpleNamespace(
        tool_name=SURFACE_AGENT_QUESTIONS_TOOL_NAME,
        buffered_terminal_result=ToolResult(
            call_id="call-1",
            tool_name=SURFACE_AGENT_QUESTIONS_TOOL_NAME,
            status="canceled",
            content=[],
            artifact_refs=[],
            error_code="surface_publication_failed",
        ),
        suspended_call_record_id="parent-1",
        interaction_id="interaction-1",
    )
    run = SimpleNamespace(tool_batches=[SimpleNamespace(entries=[entry])])

    assert await kernel._passthrough_publication_moved_on(run) is True
    runtime.pending_interactions["parent-1"] = SimpleNamespace(
        interaction_id="interaction-1"
    )
    assert await kernel._passthrough_publication_moved_on(run) is False
    runtime.pending_interactions["parent-1"] = SimpleNamespace(
        interaction_id="interaction-2"
    )
    assert await kernel._passthrough_publication_moved_on(run) is True


@pytest.mark.asyncio
async def test_only_the_latest_refused_publication_decides_moved_on():
    from types import SimpleNamespace

    from execution.orchestrator.kernel import SURFACE_AGENT_QUESTIONS_TOOL_NAME
    from execution.orchestrator.models import ToolResult

    store = _real_store()
    runtime = AgentRuntime()
    kernel = _kernel(store, runtime)

    def failed(call_record_id: str, interaction_id: str):
        return SimpleNamespace(
            tool_name=SURFACE_AGENT_QUESTIONS_TOOL_NAME,
            buffered_terminal_result=ToolResult(
                call_id=f"call-{call_record_id}",
                tool_name=SURFACE_AGENT_QUESTIONS_TOOL_NAME,
                status="canceled",
                content=[],
                artifact_refs=[],
                error_code="surface_publication_failed",
            ),
            suspended_call_record_id=call_record_id,
            interaction_id=interaction_id,
        )

    old = failed("parent-1", "interaction-1")
    latest = failed("parent-2", "interaction-2")
    runtime.pending_interactions["parent-2"] = SimpleNamespace(
        interaction_id="interaction-2"
    )
    run = SimpleNamespace(tool_batches=[SimpleNamespace(entries=[old, latest])])

    assert await kernel._passthrough_publication_moved_on(run) is False
