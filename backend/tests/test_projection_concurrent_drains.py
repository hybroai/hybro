"""Concurrent projection drains must leave every terminal Run settled.

Each finished Run nudges the shared ``ProjectionOutboxWorker``, and the
recovery cycle and the projection job drain it on the same interval, so
several callers ask for a drain at once. The worker runs one drain at a time
and coalesces the calls that arrive while it runs into one more drain; a
complete, release, block or settle that loses to another writer's version
bump is retried while the intent is still the worker's.
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from execution.orchestrator.projection import ProjectionOutboxWorker
from execution.repository.orchestrator.run_store import MongoOrchestratorRunStore
from tests.orchestrator_harness.in_memory import InMemoryOrchestratorRunStore

from ._orchestrator_helpers import NOW
from .test_orchestrator_a2a_mongo_parity import FakeCollection
from .test_orchestrator_projection_worker import _stored_terminal_run

KINDS = (
    "append_orchestrator_event",
    "deliver_final_message",
    "project_terminal_run_status",
)


async def _yielding_project(intent, run):
    # A real projector awaits Mongo and the event publisher.
    for _ in range(3):
        await asyncio.sleep(0)
    return "accepted"


def _worker(store, project=_yielding_project, **kwargs) -> ProjectionOutboxWorker:
    return ProjectionOutboxWorker(
        run_store=store, projectors=dict.fromkeys(KINDS, project), **kwargs
    )


async def _store_runs(store, count: int) -> list[str]:
    run_ids = [f"run-{i}" for i in range(count)]
    for run_id in run_ids:
        await _stored_terminal_run(
            store=store,
            run_id=run_id,
            conversation_id=f"room-{run_id}",
            final_message_id=f"final-{run_id}",
        )
    return run_ids


async def _states(store, run_ids):
    states = {}
    for run_id in run_ids:
        run = await store.load(run_id)
        assert run is not None
        states[run_id] = (
            run.projection_state,
            sorted(item.status for item in run.projection_outbox),
        )
    return states


SETTLED = ("settled", ["completed", "completed", "completed"])


class _CountingStore(InMemoryOrchestratorRunStore):
    """Counts listings of due intents."""

    def __init__(self) -> None:
        super().__init__()
        self.listings = 0

    async def list_due_projection_intents(self, *, due_at, limit):
        self.listings += 1
        return await super().list_due_projection_intents(due_at=due_at, limit=limit)


# -- Collisions ---------------------------------------------------------------


async def test_concurrent_drains_settle_every_run() -> None:
    store = InMemoryOrchestratorRunStore()
    run_ids = await _store_runs(store, 4)
    worker = _worker(store)

    # One nudge per finished Run, as Steps that end together produce.
    await asyncio.gather(*(worker.run_once(due_at=NOW) for _ in run_ids))

    assert await _states(store, run_ids) == dict.fromkeys(run_ids, SETTLED)


class _AwaitingLoadRunStore(MongoOrchestratorRunStore):
    """A Mongo run store whose reads yield, as a real Mongo round trip does."""

    async def load(self, run_id):
        await asyncio.sleep(0)
        return await super().load(run_id)


async def test_two_drains_never_project_one_intent_twice() -> None:
    store = _AwaitingLoadRunStore(FakeCollection(), FakeCollection())
    await _stored_terminal_run(store=store)
    projected: list[str] = []

    async def project(intent, run):
        projected.append(intent.intent_id)
        return await _yielding_project(intent, run)

    # The production worker: one instance, its default worker_id.
    worker = _worker(store, project)
    await asyncio.gather(worker.run_once(due_at=NOW), worker.run_once(due_at=NOW))

    assert len(projected) == len(set(projected)), projected
    assert {"intent-event", "intent-message"} <= set(projected)


# -- Single flight --------------------------------------------------------------


async def test_concurrent_calls_coalesce_into_at_most_two_drains() -> None:
    store = _CountingStore()
    run_ids = await _store_runs(store, 4)
    worker = _worker(store)

    async def call():
        await worker.run_once(due_at=NOW)
        # Every call returns only once the Runs are settled.
        return await _states(store, run_ids)

    results = await asyncio.gather(*(call() for _ in range(8)))

    assert store.listings <= 2
    assert all(states == dict.fromkeys(run_ids, SETTLED) for states in results)


async def test_a_call_made_during_a_drain_waits_for_a_later_drain() -> None:
    store = InMemoryOrchestratorRunStore()
    run_ids = await _store_runs(store, 2)
    late: list[asyncio.Task] = []

    async def project(intent, run):
        if not late:
            # A Run ends while the drain runs, and its nudge arrives.
            await _stored_terminal_run(
                store=store,
                run_id="run-late",
                conversation_id="room-late",
                final_message_id="final-late",
            )

            async def nudge():
                await worker.run_once(due_at=NOW)
                return await _states(store, ["run-late"])

            late.append(asyncio.create_task(nudge()))
        return await _yielding_project(intent, run)

    worker = _worker(store, project)
    await worker.run_once(due_at=NOW)

    assert await late[0] == {"run-late": SETTLED}
    assert await _states(store, run_ids) == dict.fromkeys(run_ids, SETTLED)


class _GatedListingStore(_CountingStore):
    """The first listing waits on ``gate``; later listings do not."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()

    async def list_due_projection_intents(self, *, due_at, limit):
        first = self.listings == 0
        self.listings += 1
        if first:
            await self.gate.wait()
        return await InMemoryOrchestratorRunStore.list_due_projection_intents(
            self, due_at=due_at, limit=limit
        )


async def _settle_tasks() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


async def test_a_cancelled_holder_lets_the_waiting_call_drain() -> None:
    store = _GatedListingStore()
    run_ids = await _store_runs(store, 2)
    worker = _worker(store)

    holder = asyncio.create_task(worker.run_once(due_at=NOW))
    await _settle_tasks()
    waiter = asyncio.create_task(worker.run_once(due_at=NOW))
    await _settle_tasks()
    # The second call waits for the running drain instead of listing.
    assert store.listings == 1

    holder.cancel()
    with pytest.raises(asyncio.CancelledError):
        await holder
    await asyncio.wait_for(waiter, 1)

    assert store.listings == 2
    assert await _states(store, run_ids) == dict.fromkeys(run_ids, SETTLED)


class _SteppedListingStore(_CountingStore):
    """Listing ``n`` (from 1) waits on ``gates[n]`` when there is one, then
    raises ``failures[n]`` when there is one."""

    def __init__(self) -> None:
        super().__init__()
        self.gates: dict[int, asyncio.Event] = {}
        self.entered: dict[int, asyncio.Event] = {}
        self.failures: dict[int, Exception] = {}

    async def list_due_projection_intents(self, *, due_at, limit):
        self.listings += 1
        number = self.listings
        if number in self.entered:
            self.entered[number].set()
        if number in self.gates:
            await self.gates[number].wait()
        if number in self.failures:
            raise self.failures[number]
        return await InMemoryOrchestratorRunStore.list_due_projection_intents(
            self, due_at=due_at, limit=limit
        )


@pytest.mark.parametrize("ends", ["cancelled", "raises"])
async def test_a_coalesced_drain_that_fails_covers_no_call(ends) -> None:
    # A drains; B and C arrive during it and share the next drain, which B
    # runs. B's drain ends without draining, so C must drain itself.
    store = _SteppedListingStore()
    run_ids = await _store_runs(store, 1)
    store.gates = {1: asyncio.Event(), 2: asyncio.Event()}
    store.entered = {2: asyncio.Event()}
    if ends == "raises":
        store.failures = {2: RuntimeError("listing failed")}
    worker = _worker(store)

    a = asyncio.create_task(worker.run_once(due_at=NOW))
    await _settle_tasks()
    b = asyncio.create_task(worker.run_once(due_at=NOW))
    await _settle_tasks()
    c = asyncio.create_task(worker.run_once(due_at=NOW))
    await _settle_tasks()
    store.gates[1].set()
    await asyncio.wait_for(a, 1)
    await asyncio.wait_for(store.entered[2].wait(), 1)
    # A Run ends after B's drain started; only a later drain can see it.
    await _stored_terminal_run(
        store=store,
        run_id="run-late",
        conversation_id="room-late",
        final_message_id="final-late",
    )
    if ends == "cancelled":
        b.cancel()
        with pytest.raises(asyncio.CancelledError):
            await b
    else:
        store.gates[2].set()
        with pytest.raises(RuntimeError, match="listing failed"):
            await b
    await asyncio.wait_for(c, 1)

    assert store.listings == 3
    assert await _states(store, [*run_ids, "run-late"]) == dict.fromkeys(
        [*run_ids, "run-late"], SETTLED
    )


async def test_a_holder_cancelled_mid_projection_leaves_its_claim() -> None:
    """Guard: passes before the change too."""
    store = InMemoryOrchestratorRunStore()
    run_ids = await _store_runs(store, 2)
    entered = asyncio.Event()
    calls = 0

    async def project(intent, run):
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await asyncio.Event().wait()
        return await _yielding_project(intent, run)

    worker = _worker(store, project)
    holder = asyncio.create_task(worker.run_once(due_at=NOW))
    await entered.wait()
    waiter = asyncio.create_task(worker.run_once(due_at=NOW))
    await _settle_tasks()
    holder.cancel()
    with pytest.raises(asyncio.CancelledError):
        await holder
    await asyncio.wait_for(waiter, 1)

    stuck = await store.load(run_ids[0])
    assert stuck.projection_state == "pending"
    assert [item.status for item in stuck.projection_outbox].count("claimed") == 1
    assert (await _states(store, run_ids[1:])) == {run_ids[1]: SETTLED}


async def test_a_projector_that_reenters_the_drain_gets_an_error() -> None:
    store, run = await _stored_terminal_run()
    errors: list[RuntimeError] = []

    async def project(intent, current):
        if not errors:
            try:
                await worker.run_once(due_at=NOW)
            except RuntimeError as exc:
                errors.append(exc)
            else:
                errors.append(None)  # type: ignore[arg-type]
        return "accepted"

    worker = _worker(store, project)
    async with asyncio.timeout(1):
        await worker.run_once(due_at=NOW)

    assert len(errors) == 1 and isinstance(errors[0], RuntimeError)


async def test_a_reentrant_nudge_is_logged_and_the_drain_goes_on(caplog) -> None:
    store, run = await _stored_terminal_run()
    nudged: list[bool] = []

    async def project(intent, current):
        if not nudged:
            nudged.append(True)
            await worker.nudge()
        return "accepted"

    worker = _worker(store, project)
    with caplog.at_level(logging.WARNING):
        async with asyncio.timeout(1):
            await worker.run_once(due_at=NOW)

    assert [
        record
        for record in caplog.records
        if record.getMessage() == "orchestrator_projection_nudge_failed"
    ]
    assert (await store.load(run.run_id)).projection_state == "settled"


# -- One drain's listings ----------------------------------------------------


class _DependentFirstStore(InMemoryOrchestratorRunStore):
    """Returns ``project_terminal_run_status`` before its siblings, as Mongo
    may for a tie in its sort."""

    async def list_due_projection_intents(self, *, due_at, limit):
        due = await super().list_due_projection_intents(due_at=due_at, limit=limit)
        return sorted(
            due, key=lambda item: item[1].kind != "project_terminal_run_status"
        )


async def test_a_dependent_listed_first_is_projected_after_its_siblings() -> None:
    store = _DependentFirstStore()
    await _stored_terminal_run(store=store)
    worker = _worker(store)

    await worker.run_once(due_at=NOW)

    assert await _states(store, ["run-1"]) == {"run-1": SETTLED}


async def test_a_drain_lists_again_while_a_full_listing_progressed() -> None:
    # Three intents per Run, three per listing: one listing per Run.
    store = _CountingStore()
    run_ids = await _store_runs(store, 3)
    worker = _worker(store, batch_limit=3)

    await worker.run_once(due_at=NOW)

    assert store.listings == 3
    assert await _states(store, run_ids) == dict.fromkeys(run_ids, SETTLED)


async def test_a_drain_stops_after_three_listings() -> None:
    store = _CountingStore()
    run_ids = await _store_runs(store, 4)
    worker = _worker(store, batch_limit=3)

    await worker.run_once(due_at=NOW)

    assert store.listings == 3
    assert await _states(store, run_ids[3:]) == {
        run_ids[3]: ("pending", ["pending", "pending", "pending"])
    }
    await worker.run_once(due_at=NOW)
    assert await _states(store, run_ids) == dict.fromkeys(run_ids, SETTLED)


async def test_a_full_listing_without_progress_is_not_listed_again() -> None:
    """Guard: passes before the change too (it listed once per call)."""
    # Every projection fails, so the drain makes no progress on a full
    # listing; the dependent intent stays due, but the drain stops.
    store = _CountingStore()
    await _store_runs(store, 1)

    async def fail(intent, run):
        return "error"

    worker = _worker(store, fail, batch_limit=3)
    assert await worker.run_once(due_at=NOW) == 0

    assert store.listings == 1


# -- Version bumps ---------------------------------------------------------------


def _in_memory_store():
    return InMemoryOrchestratorRunStore()


def _mongo_store():
    return MongoOrchestratorRunStore(FakeCollection(), FakeCollection())


STORES = pytest.mark.parametrize("make_store", [_in_memory_store, _mongo_store])


class _BumpingStore:
    """Bumps a Run's version before the first ``times`` calls of ``step``.

    The bump is a bookkeeping write an ended Run takes, as
    ``release_recovery`` does after a pass. ``step`` is ``complete``,
    ``release``, ``block`` or ``settle``.
    """

    def __init__(self, inner, *, step: str, times: int) -> None:
        self._inner = inner
        self._step = step
        self._left = times
        self.calls: list[str] = []

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def _before(self, step: str, run_id: str) -> None:
        if step != self._step:
            return
        self.calls.append(run_id)
        if self._left <= 0:
            return
        self._left -= 1
        run = await self._inner.load(run_id)
        claim = run.recovery_claim.model_copy(
            update={"failure_count": run.recovery_claim.failure_count + 1}
        )
        bumped = await self._inner.cas_mutate(
            run.model_copy(
                update={"recovery_claim": claim, "state_version": run.state_version + 1}
            ),
            expected_state_version=run.state_version,
            command_id=f"bump:{run.state_version}",
        )
        assert bumped.outcome == "accepted"

    async def complete_projection_intent(self, run_id, intent_id, **kwargs):
        await self._before("complete", run_id)
        return await self._inner.complete_projection_intent(run_id, intent_id, **kwargs)

    async def release_projection_intent(self, run_id, intent_id, **kwargs):
        await self._before("release", run_id)
        return await self._inner.release_projection_intent(run_id, intent_id, **kwargs)

    async def block_projection_intent(self, run_id, intent_id, **kwargs):
        await self._before("block", run_id)
        return await self._inner.block_projection_intent(run_id, intent_id, **kwargs)

    async def cas_mutate(self, run, *, expected_state_version, command_id):
        if command_id.startswith("settle:"):
            await self._before("settle", run.run_id)
        return await self._inner.cas_mutate(
            run, expected_state_version=expected_state_version, command_id=command_id
        )


def _intent(run, kind):
    return next(item for item in run.projection_outbox if item.kind == kind)


async def _noop_project(intent, run):
    return "accepted"


async def _fail_event(intent, run):
    return "error" if intent.kind == "append_orchestrator_event" else "accepted"


@STORES
@pytest.mark.parametrize(("times", "settled"), [(2, True), (3, False)])
async def test_complete_survives_two_version_bumps(make_store, times, settled):
    """The three-bump case is a guard: it passes before the change too."""
    inner = make_store()
    await _stored_terminal_run(store=inner)
    store = _BumpingStore(inner, step="complete", times=times)
    worker = _worker(store, _noop_project)

    await worker.run_once(due_at=NOW)

    run = await inner.load("run-1")
    first = _intent(run, "append_orchestrator_event")
    if settled:
        assert first.status == "completed"
        assert run.projection_state == "settled"
    else:
        assert first.status == "claimed"
        assert run.projection_state == "pending"


@STORES
@pytest.mark.parametrize(("times", "released"), [(2, True), (3, False)])
async def test_backoff_release_survives_two_version_bumps(make_store, times, released):
    """The three-bump case is a guard: it passes before the change too."""
    inner = make_store()
    await _stored_terminal_run(store=inner)
    store = _BumpingStore(inner, step="release", times=times)
    worker = _worker(store, _fail_event)

    await worker.run_once(due_at=NOW)

    event = _intent(await inner.load("run-1"), "append_orchestrator_event")
    if released:
        assert event.status == "pending"
        assert event.next_attempt_at is not None and event.next_attempt_at > NOW
    else:
        assert event.status == "claimed"


@STORES
@pytest.mark.parametrize(("times", "blocked"), [(2, True), (3, False)])
async def test_block_survives_two_version_bumps(make_store, times, blocked):
    """The three-bump case is a guard: it passes before the change too."""
    inner = make_store()
    await _stored_terminal_run(store=inner)
    store = _BumpingStore(inner, step="block", times=times)
    worker = _worker(store, _fail_event, max_attempts=1)

    await worker.run_once(due_at=NOW)

    event = _intent(await inner.load("run-1"), "append_orchestrator_event")
    assert event.status == ("blocked" if blocked else "claimed")


@STORES
@pytest.mark.parametrize(("times", "settled"), [(2, True), (3, False)])
async def test_settle_survives_two_version_bumps(make_store, times, settled):
    """The three-bump case is a guard: it passes before the change too."""
    inner = make_store()
    await _stored_terminal_run(store=inner)
    store = _BumpingStore(inner, step="settle", times=times)
    worker = _worker(store, _noop_project)

    await worker.run_once(due_at=NOW)

    run = await inner.load("run-1")
    assert {item.status for item in run.projection_outbox} == {"completed"}
    assert run.projection_state == ("settled" if settled else "pending")


class _TakenAwayStore(_BumpingStore):
    """Before the first complete, the claim is released by someone else."""

    async def _before(self, step: str, run_id: str) -> None:
        if step != "complete":
            return
        self.calls.append(run_id)
        if self._left <= 0:
            return
        self._left -= 1
        run = await self._inner.load(run_id)
        claimed = next(i for i in run.projection_outbox if i.status == "claimed")
        released = await self._inner.release_projection_intent(
            run_id,
            claimed.intent_id,
            expected_state_version=run.state_version,
            owner_id=claimed.claim_owner,
            next_attempt_at=NOW,
            now=NOW,
        )
        assert released.outcome == "accepted"


@STORES
async def test_complete_is_not_retried_once_the_claim_is_gone(make_store):
    """Guard: passes before the change too."""
    inner = make_store()
    await _stored_terminal_run(store=inner)
    store = _TakenAwayStore(inner, step="complete", times=1)
    projected: list[str] = []

    async def project(intent, run):
        projected.append(intent.kind)
        return "accepted"

    worker = _worker(store, project)
    await worker.run_once(due_at=NOW)

    run = await inner.load("run-1")
    first = _intent(run, projected[0])
    # One complete per projected intent: the lost one was not retried.
    assert len(store.calls) == len(projected)
    assert first.status == "pending"
    assert run.projection_state == "pending"
