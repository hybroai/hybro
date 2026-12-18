"""The upgrade ends a call that an older build held on its Run.

Since the wait for the owner is the Step's, nothing resumes a Run whose call a
check rule held. Such a Run is asked to cancel at startup, as by a Stop;
cancellation recovery then ends it and closes its question.
``fixtures/held_calls`` has one, with the owner's open question.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from approval.exceptions import HITLConflictError
from execution.model_loop_upgrade import end_held_runs
from execution.orchestrator.models import (
    OrchestratorRunState,
    RuleHold,
    ToolSuspension,
)
from execution.repository.orchestrator.run_store import MongoOrchestratorRunStore
from session.projection import resolve_state
from session.waiter import SessionWaiter
from tests._held_calls import held_call_document
from tests._model_loop_runs import run_document
from tests._orchestrator_helpers import NeverCancelled
from tests._reply_harness import ModelLoopWorld
from tests.orchestrator_harness.in_memory import InMemoryOrchestratorRunStore
from tests.test_orchestrator_a2a_mongo_parity import FakeCollection
from tests.test_orchestrator_passthrough import (
    AGENT,
    AgentRuntime,
    ProcessDied,
    _complete,
    make_passthrough_kernel,
    make_passthrough_run,
)

# The Agent took the call and works on it.
WAITS = ToolSuspension(invocation_id="placeholder", status="waiting_external")


def _stored(value):
    """A document as Mongo holds it: its times are datetimes."""
    if isinstance(value, dict):
        return {name: _stored(item) for name, item in value.items()}
    if isinstance(value, list):
        return [_stored(item) for item in value]
    try:
        return datetime.fromisoformat(value) if "+00:00" in str(value) else value
    except ValueError:
        return value


async def held_world(monkeypatch) -> tuple[ModelLoopWorld, dict]:
    """The process that starts after the one that held the call stopped."""
    # Its clock is ahead of the tests'; recovery takes only what is due.
    frozen = json.loads(
        json.dumps(held_call_document("passthrough_rule_hold")).replace(
            "2030-", "2026-"
        )
    )
    # Recovery needs the Run's catalog, which this fixture was stored without.
    frozen["run"]["tool_catalog"] = run_document("world_agent_question")["tool_catalog"]
    world = await ModelLoopWorld.holding(
        monkeypatch,
        {"run": frozen["run"], "room_log": [], "call": None, "interaction": None},
    )
    question = _stored(frozen["interaction"])
    service = world.service
    await service._lifecycle._interactions.insert_one(question)
    await service.persistence._requests._hitl_requests.insert_one(
        _stored(frozen["request"])
    )
    return world, question


async def _answer(world, question, text="Approve"):
    return await world.service.handle_batch_response(
        conversation_id=world.room_id,
        interaction_id=question["interaction_id"],
        answers=[{"request_id": question["request_ids"][0], "user_input": text}],
        user_id="owner-1",
        answered_by_client_id="client_ci",
    )


async def test_the_upgrade_ends_the_run_and_closes_its_question(monkeypatch):
    world, question = await held_world(monkeypatch)
    assert len(await world.pending_approval_rows()) == 1

    assert await end_held_runs(world.store) == 1
    await world.runtime.recovery_cycle.run_once()
    await world.runtime.projection_worker.run_once()

    ended = await world.run()
    assert (ended.status, ended.cancellation_cause) == ("canceled", "user_requested")
    assert await world.pending_approval_rows() == []
    (response,) = [
        record for record in await world.records() if record["kind"] == "hitl_response"
    ]
    assert response["payload_public"]["status"] == "canceled"
    outcome = await SessionWaiter(world.room.store, start_grace_seconds=10).scan(
        world.room_id, ended.client_request_id, after=0
    )
    assert resolve_state(outcome, closed=False)[0] in {"failed", "rejected"}
    assert world.agent.canceled == []


async def test_a_late_answer_to_a_held_run_is_no_longer_pending(monkeypatch):
    """Also before the Run ended: nothing resumes it, and nothing is sent."""
    world, question = await held_world(monkeypatch)

    result = await _answer(world, question)

    assert result["status"] == "canceled"
    stored = await world.service._lifecycle.get_interaction_strict(
        question["interaction_id"]
    )
    assert stored["status"] == "failed"
    assert (await world.run()).tool_batches[0].entries[0].rule_hold.state == "asked"

    await end_held_runs(world.store)
    await world.runtime.recovery_cycle.run_once()
    assert (await world.run()).status == "canceled"
    with pytest.raises(HITLConflictError):
        await _answer(world, question)


# -- The read ---------------------------------------------------------------------


def _held(run_id: str, *, status: str = "awaiting_user", state: str = "asked"):
    document = held_call_document("passthrough_rule_hold")["run"]
    document.update(run_id=run_id, status=status, client_request_id=f"request-{run_id}")
    document["tool_batches"][0]["entries"][0]["rule_hold"]["state"] = state
    return OrchestratorRunState.model_validate(document)


@pytest.mark.parametrize(
    "make_store",
    [
        InMemoryOrchestratorRunStore,
        lambda: MongoOrchestratorRunStore(FakeCollection(), FakeCollection()),
    ],
    ids=["in_memory", "mongo"],
)
async def test_only_a_run_that_waits_for_the_owner_is_asked_to_cancel(
    make_store, monkeypatch
):
    monkeypatch.setattr("execution.repository.orchestrator.run_store.HELD_RUNS_PAGE", 2)
    store = make_store()
    held = [_held(f"held-{index}") for index in range(4)]
    # Its process stopped between the hold and the Run's own suspension.
    held.append(_held("held-running", status="running"))
    left = [
        _held("approved", status="running", state="approved"),
        _held("finalizing", status="finalizing"),
        make_passthrough_run().model_copy(
            update={"run_id": "plain", "client_request_id": "request-plain"}
        ),
    ]
    for run in [*held, *left]:
        assert (await store.create(run, command_id=f"create:{run.run_id}")).run

    assert await end_held_runs(store) == len(held)

    for run in held:
        assert (await store.load(run.run_id)).status == "canceling"
    for run in left:
        assert (await store.load(run.run_id)).status == run.status
    assert await end_held_runs(store) == 0


async def test_a_run_that_cannot_be_canceled_is_logged_and_the_others_end(caplog):
    store = InMemoryOrchestratorRunStore()
    for run_id in ("held-1", "held-2"):
        await store.create(_held(run_id), command_id=f"create:{run_id}")
    load = store.load

    async def failing_load(run_id):
        if run_id == "held-1":
            raise RuntimeError("store down: secret detail")
        return await load(run_id)

    store.load = failing_load

    with caplog.at_level("INFO"):
        assert await end_held_runs(store) == 1

    assert (await load("held-2")).status == "canceling"
    (skipped,) = [r for r in caplog.records if r.msg == "held_run_upgrade_skipped"]
    assert (skipped.run_id, skipped.error_class) == ("held-1", "RuntimeError")
    assert "secret detail" not in caplog.text


# -- A call the owner had already approved ----------------------------------------


class _DiesAtAcceptance(AgentRuntime):
    """The process stops once, right before the call is accepted."""

    died = False

    async def accept(self, invocation):
        if not self.died:
            self.died = True
            raise ProcessDied
        return await super().accept(invocation)


async def test_an_approved_call_goes_on():
    """The owner had approved it when the old process stopped.

    The Run's suspension for the Agent needs a checkpoint of its own, since
    the hold wrote the batch's first one.
    """
    runtime = _DiesAtAcceptance()
    runtime.answers[AGENT] = [WAITS]
    kernel, store, _runtime, history, run_id = await make_passthrough_kernel(
        runtime=runtime
    )

    async def start():
        return await kernel.run(
            run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
        )

    with pytest.raises(ProcessDied):
        await start()
    run = store.runs[run_id]
    (batch,) = run.tool_batches
    approved = batch.entries[0].model_copy(
        update={"rule_hold": RuleHold(rule_id="r1", state="approved")}
    )
    hold_command = f"suspend-tool-batch:{batch.assistant_message_id}"
    store.runs[run_id] = run.model_copy(
        update={
            "tool_batches": [batch.model_copy(update={"entries": [approved]})],
            "processed_command_ids": [*run.processed_command_ids, hold_command],
        }
    )
    store.commands[(run_id, hold_command)] = store.runs[run_id]

    result = await start()

    assert len(runtime.execute_log) == 1
    assert result.outcome == "waiting_external"
    (entry,) = result.run.tool_batches[0].entries
    assert (result.run.status, entry.state) == ("waiting_external", "waiting_external")
    done = await kernel.observe_tool(
        run_id,
        _complete(entry, "Booked.", observation_id="obs-1"),
        signal=NeverCancelled(),
        lifecycle=history.lifecycle,
    )
    assert done.run.status == "completed"


def test_the_lifespan_ends_held_runs_before_recovery_starts():
    source = (Path(__file__).resolve().parents[1] / "container.py").read_text()
    step = source.index("await end_held_runs(")
    assert source.index("execution_facade.bind_run_store(") < step
    assert step < source.index("await orchestrator_recovery_job.start()")
    assert step < source.index("owner_wait.enable_starts()")
