"""A kernel with no model loop ends a model-loop Run instead of running it.

Room chat runs on the bundled orchestrator, so production builds kernels with
no model loop. A ``fast`` or ``ultimate`` Run that an answer, an observation,
a parked answer or a recovery still reaches ends ``failed`` ``interrupted``,
and the kernel makes no model turn and no tool call for it. A ``passthrough``
Run needs no loop; a ``canceling``, terminal, pending-termination or
``finalizing`` Run keeps its own branch.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from execution.model_loop import ContextCompiler, model_loop_for
from execution.orchestrator.budget import BudgetPolicy
from execution.orchestrator.kernel import OrchestratorKernel
from execution.orchestrator.models import (
    AssistantMessage,
    PendingTermination,
    SessionNotice,
    TextPart,
)
from tests._orchestrator_helpers import (
    NOW,
    FixedClock,
    FixedIDs,
    NeverCancelled,
    ScriptedModelRuntime,
    final_events,
    make_run,
    tool_events,
)
from tests.orchestrator_harness.fake_tools import (
    RecordingFakeToolRuntime,
    StaticFakeToolCatalog,
)
from tests.orchestrator_harness.in_memory import (
    InMemoryOrchestratorRunStore,
    InMemoryProjectionDriver,
)


def _kernel(store, *, model_loop, scripts=(), tools=None, supervisor_hitl=None):
    model = ScriptedModelRuntime(list(scripts))
    tools = tools or RecordingFakeToolRuntime()
    kernel = OrchestratorKernel(
        run_store=store,
        model_runtime=model,
        tool_runtime=tools,
        tool_catalog=StaticFakeToolCatalog(),
        context_compiler=ContextCompiler(),
        budget_policy=BudgetPolicy(),
        projection_driver=InMemoryProjectionDriver(store),
        clock=FixedClock(),
        id_factory=FixedIDs(),
        supervisor_hitl=supervisor_hitl,
        model_loop=model_loop,
    )
    return kernel, model, tools


def _run_of(profile_id: str, **updates):
    run = make_run()
    return run.model_copy(
        update={
            "profile": run.profile.model_copy(update={"profile_id": profile_id}),
            **updates,
        }
    )


async def _stored(run) -> InMemoryOrchestratorRunStore:
    store = InMemoryOrchestratorRunStore()
    assert (await store.create(run, command_id="create")).outcome == "accepted"
    return store


def _assert_interrupted(result):
    assert result.outcome == "failed"
    assert result.run.status == "failed"
    assert result.run.terminal_reason == "interrupted"


@pytest.mark.parametrize("profile_id", ["fast", "ultimate"])
async def test_a_model_loop_run_ends_interrupted_without_a_model_turn(profile_id):
    run = _run_of(profile_id)
    store = await _stored(run)
    kernel, model, tools = _kernel(store, model_loop=None, scripts=[final_events()])

    result = await kernel.run(run.run_id, signal=NeverCancelled())

    _assert_interrupted(result)
    assert model.requests == []
    assert tools.accept_log == []
    assert tools.execute_log == []


async def _parked_waiting_external(profile_id):
    run = _run_of(profile_id)
    store = await _stored(run)
    kernel, _, _ = _kernel(
        store,
        model_loop=model_loop_for,
        scripts=[
            tool_events(("call-1", "fake_agent_pause", '{"status":"waiting_external"}'))
        ],
    )
    parked = await kernel.run(run.run_id, signal=NeverCancelled())
    assert parked.run.status == "waiting_external"
    return store, run.run_id


async def _parked_awaiting_user(profile_id):
    run = _run_of(profile_id)
    store = await _stored(run)
    kernel, _, _ = _kernel(
        store,
        model_loop=model_loop_for,
        scripts=[
            tool_events(("ask-1", "request_user_input", '{"question":"Which city?"}'))
        ],
        supervisor_hitl=AsyncMock(),
    )
    parked = await kernel.run(run.run_id, signal=NeverCancelled())
    assert parked.run.status == "awaiting_user"
    return store, run.run_id


@pytest.mark.parametrize("profile_id", ["fast", "ultimate"])
@pytest.mark.parametrize("park", [_parked_waiting_external, _parked_awaiting_user])
async def test_a_parked_model_loop_run_reached_again_ends_interrupted(profile_id, park):
    """An observation, an answer's resume or a recovery reaches the parked Run."""
    store, run_id = await park(profile_id)
    kernel, model, tools = _kernel(
        store, model_loop=None, scripts=[final_events()], supervisor_hitl=AsyncMock()
    )

    result = await kernel.run(run_id, signal=NeverCancelled())

    _assert_interrupted(result)
    assert model.requests == []
    assert tools.accept_log == []
    assert tools.execute_log == []


async def test_a_checkpointed_tool_terminal_is_published_before_the_end():
    run = _run_of("fast")
    store = await _stored(run)
    kernel, _, _ = _kernel(
        store,
        model_loop=model_loop_for,
        scripts=[tool_events(("call-1", "fake_agent_echo", '{"value":"hi"}'))],
    )

    async def crash_on_tool_end(event_type, _run, _payload):
        if event_type == "tool_execution_completed":
            raise RuntimeError("process stopped")

    with pytest.raises(RuntimeError, match="process stopped"):
        await kernel.run(
            run.run_id, signal=NeverCancelled(), lifecycle=crash_on_tool_end
        )
    stopped = await store.load(run.run_id)
    (entry,) = stopped.tool_batches[0].entries
    assert entry.state == "terminal"
    assert not entry.public_terminal_emitted

    kernel, model, tools = _kernel(store, model_loop=None, scripts=[final_events()])
    events: list[str] = []

    async def record(event_type, _run, _payload):
        events.append(event_type)

    result = await kernel.run(run.run_id, signal=NeverCancelled(), lifecycle=record)

    _assert_interrupted(result)
    assert "tool_execution_completed" in events
    assert model.requests == []
    assert tools.execute_log == []


async def test_a_canceling_run_keeps_its_own_branch():
    run = _run_of(
        "fast",
        status="canceling",
        cancellation_cause="user_requested",
        cancellation_command_id="stop-1",
        cancellation_requested_at=NOW,
    )
    store = await _stored(run)
    kernel, model, _ = _kernel(store, model_loop=None)

    result = await kernel.run(run.run_id, signal=NeverCancelled())

    assert result.outcome == "cancellation_pending"
    assert (await store.load(run.run_id)).status == "canceling"
    assert model.requests == []


async def test_a_pending_termination_keeps_its_own_decision():
    run = _run_of(
        "fast",
        status="running",
        pending_termination=PendingTermination(
            status="failed", reason="model_error", cancellation_cause=None
        ),
    )
    store = await _stored(run)
    kernel, model, _ = _kernel(store, model_loop=None)

    result = await kernel.run(run.run_id, signal=NeverCancelled())

    assert result.run.status == "failed"
    assert result.run.terminal_reason == "model_error"
    assert model.requests == []


async def test_a_finalizing_run_completes_and_skips_an_overflow_resume():
    assistant = AssistantMessage(
        message_id="pending-final",
        content=[TextPart(text="durable answer")],
        tool_calls=[],
        finish_reason="stop",
        usage=None,
        created_at=NOW,
    )
    notice = SessionNotice(
        notice_id="context-overflow:1",
        code="context_overflow",
        content="The context was too long.",
        created_at=NOW,
    )
    base = _run_of("ultimate")
    run = base.model_copy(
        update={
            "status": "finalizing",
            "proposed_final_message_id": assistant.message_id,
            "transcript": [*base.transcript, notice, assistant],
        }
    )
    store = await _stored(run)
    kernel, model, _ = _kernel(store, model_loop=None)

    result = await kernel.run(run.run_id, signal=NeverCancelled())

    assert result.outcome == "final_answer"
    assert result.run.status == "completed"
    assert f"resumed:{notice.notice_id}" not in result.run.processed_command_ids
    assert model.requests == []


async def test_a_passthrough_run_runs_with_no_model_loop():
    from tests.test_orchestrator_passthrough import (
        AGENT,
        answer,
        make_passthrough_kernel,
    )

    kernel, _store, model, runtime, history, run_id = await make_passthrough_kernel()
    kernel.model_loop_factory = None
    runtime.answers[AGENT] = [answer("Works were voted in 2023.")]

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "final_answer"
    assert result.run.status == "completed"
    assert model.requests == []
    assert runtime.tasks == ["hello"]


async def test_the_guard_closes_an_open_card_and_the_room_folds(monkeypatch):
    """A recovery reaches a Run waiting on a card; its end leaves no open row."""
    from tests._reply_harness import ModelLoopWorld

    loop = {"factory": model_loop_for}

    def kernel_wrapper(kernel_type):
        def create_kernel(**kwargs):
            return kernel_type(**kwargs, model_loop=loop["factory"])

        return create_kernel

    world = await ModelLoopWorld.start(
        monkeypatch,
        profile_id="ultimate",
        scripts=[
            tool_events(("ask-1", "request_user_input", '{"question":"Which city?"}'))
        ],
        kernel_wrapper=kernel_wrapper,
    )
    assert world.outcome.outcome == "awaiting_user"
    assert len(await world.pending_approval_rows()) == 1

    # The upgraded process has no loop, and recovery reaches the Run.
    loop["factory"] = None
    world.drop_session()
    run = await world.run()
    due = run.recovery_claim.model_copy(
        update={"next_attempt_at": datetime.now(UTC) - timedelta(seconds=1)}
    )
    world.store.runs[run.run_id] = run.model_copy(update={"recovery_claim": due})
    await world.runtime.recovery_cycle.run_once()
    await world.runtime.projection_worker.run_once()

    ended = await world.run()
    assert ended.status == "failed"
    assert ended.terminal_reason == "interrupted"
    assert world.model.requests[1:] == []
    assert await world.pending_approval_rows() == []
    snapshot = await world.snapshot()
    (turn,) = snapshot["turns"]
    assert turn["state"] == "failed"
    assert turn["active_interaction_id"] is None
