"""Write the 0.4.10 fixtures: run from 0.4.10's own ``backend/`` directory.

See ``README.md`` beside this file. This script imports 0.4.10's code, so it
does not run on a later checkout.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock

from execution.orchestrator.compaction import ModelBackedCompactor
from execution.orchestrator.context import ContextCompiler

from execution.orchestrator.budget import BudgetPolicy
from execution.orchestrator.kernel import OrchestratorKernel
from execution.orchestrator.models import (
    ModelMessage,
    ModelStreamEvent,
    ModelTextPart,
)
from tests._orchestrator_helpers import (
    FixedClock,
    FixedIDs,
    NeverCancelled,
    ScriptedModelRuntime,
    final_events,
    make_kernel,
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
from tests.test_orchestrator_context import pair
from tests.test_orchestrator_model_first_kernel import (
    InteractionRuntime,
    _interaction_suspension,
)


def _run(profile_id: str, **updates):
    run = make_run(context_window=updates.pop("context_window", 4096))
    return run.model_copy(
        update={
            "profile": run.profile.model_copy(update={"profile_id": profile_id}),
            **updates,
        }
    )


async def _ended(scripts, run, *, outcome, status, tools=None):
    kernel, _store, _model, _tools = await make_kernel(
        scripts, run=run, tool_runtime=tools, supervisor_hitl=AsyncMock()
    )
    result = await kernel.run(run.run_id, signal=NeverCancelled())
    assert (result.outcome, result.run.status) == (outcome, status)
    return result.run


async def fast_completed():
    return await _ended(
        [
            tool_events(("call-1", "fake_agent_echo", '{"value":"hi"}')),
            final_events("The agent said hi."),
        ],
        _run("fast"),
        outcome="final_answer",
        status="completed",
    )


async def ultimate_ask():
    return await _ended(
        [tool_events(("ask-1", "request_user_input", '{"question":"Which city?"}'))],
        _run("ultimate"),
        outcome="awaiting_user",
        status="awaiting_user",
    )


def _parked_tools() -> InteractionRuntime:
    tools = InteractionRuntime()
    tools.suspensions["call-1"] = _interaction_suspension("call-1")
    return tools


async def ultimate_agent_question():
    return await _ended(
        [
            tool_events(("call-1", "fake_agent_pause", '{"status":"input_required"}')),
            tool_events(("call-2", "surface_agent_questions", "{}")),
        ],
        _run("ultimate"),
        tools=_parked_tools(),
        outcome="awaiting_user",
        status="awaiting_user",
    )


async def fast_waiting_external():
    return await _ended(
        [tool_events(("call-1", "fake_agent_pause", '{"status":"waiting_external"}'))],
        _run("fast"),
        outcome="waiting_external",
        status="waiting_external",
    )


class _ProcessStopped(BaseException):
    pass


async def ultimate_finalizing():
    """The answer is stored; the process stops before its parked call closes."""
    tools = _parked_tools()
    run = _run("ultimate")

    async def stop(**_kwargs):
        raise _ProcessStopped

    tools.abandon_parked_interaction = stop
    kernel, store, _model, _tools = await make_kernel(
        [
            tool_events(("call-1", "fake_agent_pause", '{"status":"input_required"}')),
            final_events("Use either."),
        ],
        run=run,
        tool_runtime=tools,
    )
    try:
        await kernel.run(run.run_id, signal=NeverCancelled())
    except _ProcessStopped:
        pass
    stopped = await store.load(run.run_id)
    assert stopped.status == "finalizing"
    assert stopped.tool_batches[0].entries[0].state == "input_required"
    return stopped


async def ultimate_compacted():
    run = _run("ultimate", context_window=1_000)
    first = run.transcript[0]
    run = run.model_copy(
        update={"transcript": [first, *pair(1), *pair(2), *pair(3), *pair(4)]}
    )
    run = run.model_copy(
        update={
            "profile": run.profile.model_copy(
                update={
                    "model": run.profile.model.model_copy(
                        update={"max_output_tokens": 100}
                    )
                }
            )
        }
    )
    store = InMemoryOrchestratorRunStore()
    assert (await store.create(run, command_id="create")).outcome == "accepted"
    summary = [
        ModelStreamEvent(kind="attempt_started", attempt=1),
        ModelStreamEvent(kind="text_delta", attempt=1, delta="The agents echoed x."),
        ModelStreamEvent(kind="finish", attempt=1, finish_reason="stop"),
    ]
    kernel = OrchestratorKernel(
        run_store=store,
        model_runtime=ScriptedModelRuntime([final_events("All echoed.")]),
        tool_runtime=RecordingFakeToolRuntime(),
        tool_catalog=StaticFakeToolCatalog(),
        context_compiler=ContextCompiler(),
        context_compactor=ModelBackedCompactor(
            ScriptedModelRuntime([summary]), model=run.profile.model
        ),
        budget_policy=BudgetPolicy(),
        projection_driver=InMemoryProjectionDriver(store),
        clock=FixedClock(),
        id_factory=FixedIDs(),
    )
    result = await kernel.run(run.run_id, signal=NeverCancelled())
    assert result.run.status == "completed"
    assert result.run.compaction_summary
    return result.run


async def fast_with_background():
    return await _ended(
        [final_events("As I said, Rome.")],
        _run(
            "fast",
            background_context=[
                ModelMessage(role="user", content=[ModelTextPart(text="Which city?")]),
                ModelMessage(role="assistant", content=[ModelTextPart(text="Rome.")]),
            ],
        ),
        outcome="final_answer",
        status="completed",
    )


RUNS = (
    fast_completed,
    ultimate_ask,
    ultimate_agent_question,
    fast_waiting_external,
    ultimate_finalizing,
    ultimate_compacted,
    fast_with_background,
)


async def main(target: Path) -> None:
    for make in RUNS:
        run = await make()
        document = run.model_dump(mode="json")
        path = target / f"0_4_10_{make.__name__}.json"
        path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
        print(path.name, run.status)


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1])))
