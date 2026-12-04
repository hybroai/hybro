"""Concurrent projection drains must leave every terminal Run settled.

Each finished Run nudges the shared ``ProjectionOutboxWorker`` with a full
``run_once`` drain (``container.py``, ``_after_orchestrator_session_event``),
and the recovery cycle and the projection job drain it on the same interval.
So several drains run at once over the same Runs. Today a Step whose Run's
projection is left behind reads unfinished until a claim's lease expires
and a later periodic pass takes it.
"""

from __future__ import annotations

import asyncio

import pytest

from execution.orchestrator.projection import ProjectionOutboxWorker
from execution.repository.orchestrator.run_store import MongoOrchestratorRunStore
from tests.orchestrator_harness.in_memory import InMemoryOrchestratorRunStore

from ._orchestrator_helpers import NOW
from .test_orchestrator_a2a_mongo_parity import FakeCollection
from .test_orchestrator_projection_worker import _stored_terminal_run


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Concurrent run_once drains leave intents claimed or pending: "
        "complete compare-and-swaps on the Run version read at claim time, "
        "a sibling intent's write to the same Run makes it conflict, and the "
        "worker drops the intent until its 60 s lease expires and a later "
        "pass takes it. Two drains on one Run are enough."
    ),
)
async def test_concurrent_drains_settle_every_run() -> None:
    store = InMemoryOrchestratorRunStore()
    run_ids = [f"run-{i}" for i in range(4)]
    for run_id in run_ids:
        await _stored_terminal_run(
            store=store,
            run_id=run_id,
            conversation_id=f"room-{run_id}",
            final_message_id=f"final-{run_id}",
        )

    async def project(intent, run):
        # A real projector awaits Mongo and the event publisher.
        for _ in range(3):
            await asyncio.sleep(0)
        return "accepted"

    worker = ProjectionOutboxWorker(
        run_store=store,
        projectors={
            "append_orchestrator_event": project,
            "deliver_final_message": project,
            "project_terminal_run_status": project,
        },
    )

    # One nudge per finished Run, as Steps that end together produce.
    await asyncio.gather(*(worker.run_once(due_at=NOW) for _ in run_ids))

    states = {}
    for run_id in run_ids:
        run = await store.load(run_id)
        assert run is not None
        states[run_id] = (
            run.projection_state,
            sorted(item.status for item in run.projection_outbox),
        )
    assert states == {
        run_id: ("settled", ["completed", "completed", "completed"])
        for run_id in run_ids
    }


class _AwaitingLoadRunStore(MongoOrchestratorRunStore):
    """A Mongo run store whose reads yield, as a real Mongo round trip does."""

    async def load(self, run_id):
        await asyncio.sleep(0)
        return await super().load(run_id)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "A projection claim is not exclusive: its command id depends only on "
        "the intent and the Run version, so a concurrent claim at the same "
        "version reads as a retry and gets 'replayed', which the worker "
        "takes as a won claim; two drains project the same intent. The fix "
        "makes the claim exclusive, not 'replayed' a loss."
    ),
)
async def test_two_drains_never_project_one_intent_twice() -> None:
    store = _AwaitingLoadRunStore(FakeCollection(), FakeCollection())
    await _stored_terminal_run(store=store)
    projected: list[str] = []

    async def project(intent, run):
        projected.append(intent.intent_id)
        for _ in range(3):
            await asyncio.sleep(0)
        return "accepted"

    worker = ProjectionOutboxWorker(
        run_store=store,
        projectors={
            "append_orchestrator_event": project,
            "deliver_final_message": project,
            "project_terminal_run_status": project,
        },
    )

    # The production worker: one instance, its default worker_id.
    await asyncio.gather(worker.run_once(due_at=NOW), worker.run_once(due_at=NOW))

    assert len(projected) == len(set(projected)), projected
    assert {"intent-event", "intent-message"} <= set(projected)
