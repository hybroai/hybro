"""The upgrade's startup step: open model-loop Runs are canceled as by Stop.

Room chat runs on the bundled orchestrator, so a chat Run of ``fast`` or
``ultimate`` still open at the upgrade is asked to cancel through Stop's
durable CAS at startup; cancellation recovery then ends it.
"""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest

from execution.model_loop_upgrade import UpgradeCounts, end_model_loop_runs
from execution.orchestrator.models import RecoveryClaim
from execution.orchestrator.persistence import (
    NON_TERMINAL_RUN_STATUSES,
    OpenModelLoopRun,
)
from execution.repository.orchestrator.run_store import (
    OPEN_MODEL_LOOP_RUNS_PAGE,
    MongoOrchestratorRunStore,
    open_model_loop_runs_pipeline,
)
from tests.orchestrator_harness.in_memory import InMemoryOrchestratorRunStore
from tests.test_orchestrator_a2a_mongo_parity import FakeCollection

from ._orchestrator_helpers import make_run


def _run(run_id: str, *, status: str, profile_id: str = "fast", room: str = ""):
    run = make_run()
    room_id = room or f"room-{run_id}"
    updates: dict[str, object] = {
        "run_id": run_id,
        "session_id": room_id,
        "conversation_id": room_id,
        "client_request_id": f"request-{run_id}",
        "status": status,
        "profile": run.profile.model_copy(update={"profile_id": profile_id}),
        "request": run.request.model_copy(
            update={
                "request_fingerprint": f"fingerprint-{run_id}",
                "user_message_id": f"user-{run_id}",
            }
        ),
    }
    if status in {"canceling", "canceled"}:
        updates.update(
            cancellation_command_id=f"cancel:{run_id}:user_requested",
            cancellation_requested_at=datetime(2026, 1, 1, tzinfo=UTC),
            cancellation_cause="user_requested",
            recovery_claim=RecoveryClaim(kind="cancellation"),
        )
    return run.model_copy(update=updates)


def _stores():
    return [
        pytest.param(InMemoryOrchestratorRunStore, id="in_memory"),
        pytest.param(
            lambda: MongoOrchestratorRunStore(FakeCollection(), FakeCollection()),
            id="mongo",
        ),
    ]


async def _create(store, *runs):
    for run in runs:
        assert (await store.create(run, command_id=f"create:{run.run_id}")).run


# -- the store read -----------------------------------------------------------


@pytest.mark.parametrize("make_store", _stores())
async def test_the_read_lists_open_model_loop_runs_only(make_store):
    store = make_store()
    open_runs = [
        _run(f"{profile_id}-{status}", status=status, profile_id=profile_id)
        for profile_id in ("fast", "ultimate")
        for status in NON_TERMINAL_RUN_STATUSES
    ]
    await _create(
        store,
        *open_runs,
        _run("passthrough-running", status="running", profile_id="passthrough"),
        _run("passthrough-awaiting", status="awaiting_user", profile_id="passthrough"),
        _run("fast-completed", status="completed"),
        _run("ultimate-canceled", status="canceled", profile_id="ultimate"),
        _run("fast-failed", status="failed"),
    )

    listed = await store.list_open_model_loop_runs()

    assert sorted(listed, key=lambda item: item.run_id) == sorted(
        (
            OpenModelLoopRun(
                run_id=run.run_id, room_id=run.conversation_id, status=run.status
            )
            for run in open_runs
        ),
        key=lambda item: item.run_id,
    )


@pytest.mark.parametrize("make_store", _stores())
async def test_the_read_pages_to_the_end(make_store):
    store = make_store()
    count = OPEN_MODEL_LOOP_RUNS_PAGE * 2 + 3
    await _create(
        store, *(_run(f"run-{index:04d}", status="running") for index in range(count))
    )

    listed = await store.list_open_model_loop_runs()

    assert len(listed) == count
    assert len({item.run_id for item in listed}) == count


def test_the_pipeline_matches_the_index_filter_and_pages_by_room():
    assert open_model_loop_runs_pipeline(None) == [
        {
            "$match": {
                "status": {"$in": list(NON_TERMINAL_RUN_STATUSES)},
                "profile.profile_id": {"$in": ["fast", "ultimate"]},
            }
        },
        {"$sort": {"room_id": 1}},
        {"$limit": 500},
        {"$project": {"_id": 0, "run_id": 1, "room_id": 1, "status": 1}},
    ]
    assert open_model_loop_runs_pipeline("room-9")[0]["$match"]["room_id"] == {
        "$gt": "room-9"
    }


def test_the_pipeline_carries_the_index_partial_filter_exactly():
    from execution.orchestrator.persistence import ORCHESTRATOR_RUN_INDEXES

    (index,) = [
        item
        for item in ORCHESTRATOR_RUN_INDEXES
        if item.name == "orchestrator_active_room_model_loop_unique"
    ]
    match = open_model_loop_runs_pipeline(None)[0]["$match"]
    assert match == dict(index.partial_filter)
    assert index.keys == (("room_id", 1),)


# -- the step -----------------------------------------------------------------


@pytest.fixture
def no_network(monkeypatch):
    async def refuse(*_args, **_kwargs):
        raise AssertionError("the upgrade step makes no network call")

    monkeypatch.setattr(httpx.AsyncClient, "send", refuse)


def _events(caplog, name):
    return [
        record
        for record in caplog.records
        if getattr(record, "_hybro_event", False) and record.msg == name
    ]


@pytest.mark.parametrize("make_store", _stores())
async def test_the_step_cancels_cancelable_runs_and_leaves_the_rest(
    make_store, no_network, caplog
):
    store = make_store()
    cancelable = [
        _run("queued-fast", status="queued"),
        _run("awaiting-ultimate", status="awaiting_user", profile_id="ultimate"),
        _run("waiting-ultimate", status="waiting_external", profile_id="ultimate"),
        _run("running-fast", status="running"),
    ]
    untouched = [
        _run("canceling-fast", status="canceling"),
        _run("finalizing-ultimate", status="finalizing", profile_id="ultimate"),
        _run("passthrough", status="awaiting_user", profile_id="passthrough"),
        _run("completed-fast", status="completed"),
    ]
    await _create(store, *cancelable, *untouched)
    before = {run.run_id: await store.load(run.run_id) for run in untouched}

    with caplog.at_level("INFO"):
        counts = await end_model_loop_runs(store)

    assert counts == UpgradeCounts(
        requested=4, already_canceling=1, left_finalizing=1, skipped=0
    )
    for run in cancelable:
        current = await store.load(run.run_id)
        assert current.status == "canceling"
        assert current.cancellation_cause == "user_requested"
        assert current.cancellation_command_id == f"cancel:{run.run_id}:user_requested"
        assert current.recovery_claim.kind == "cancellation"
        assert current.recovery_claim.next_attempt_at is not None
        assert current.recovery_claim.next_attempt_at <= datetime.now(UTC)
    for run in untouched:
        assert await store.load(run.run_id) == before[run.run_id]
    (logged,) = _events(caplog, "model_loop_runs_ended_at_upgrade")
    assert (
        logged.requested,
        logged.already_canceling,
        logged.left_finalizing,
        logged.skipped,
    ) == (4, 1, 1, 0)


async def test_a_run_whose_cas_never_converges_is_skipped_and_logged(caplog):
    store = InMemoryOrchestratorRunStore()
    await _create(
        store,
        _run("stuck", status="running"),
        _run("other", status="awaiting_user", profile_id="ultimate"),
    )
    real = store.request_cancellation

    async def always_moved(run_id, **kwargs):
        if run_id != "stuck":
            return await real(run_id, **kwargs)
        current = await store.load(run_id)
        moved = current.model_copy(update={"state_version": current.state_version + 1})
        store.runs[run_id] = moved
        return type(await real("missing", **kwargs))("conflict", moved)

    store.request_cancellation = always_moved

    with caplog.at_level("INFO"):
        counts = await end_model_loop_runs(store)

    assert counts == UpgradeCounts(requested=1, skipped=1)
    assert (await store.load("other")).status == "canceling"
    assert (await store.load("stuck")).status == "running"
    (skipped,) = _events(caplog, "model_loop_run_upgrade_skipped")
    assert skipped.run_id == "stuck"
    assert skipped.error_class == "OrchestratorRoutingError"


async def test_a_per_run_store_error_is_skipped_and_its_id_logged_safely(caplog):
    store = InMemoryOrchestratorRunStore()
    odd = "run with spaces"
    await _create(store, _run(odd, status="running"), _run("ok", status="running"))
    real = store.load

    async def failing_load(run_id):
        if run_id == odd:
            raise RuntimeError("store down: secret detail")
        return await real(run_id)

    store.load = failing_load

    with caplog.at_level("INFO"):
        counts = await end_model_loop_runs(store)

    assert counts == UpgradeCounts(requested=1, skipped=1)
    (skipped,) = _events(caplog, "model_loop_run_upgrade_skipped")
    assert skipped.run_id == "invalid"
    assert skipped.error_class == "RuntimeError"
    assert "secret detail" not in caplog.text


async def test_a_failed_read_fails_the_step():
    store = InMemoryOrchestratorRunStore()

    async def failing_read():
        raise RuntimeError("mongo down")

    store.list_open_model_loop_runs = failing_read

    with pytest.raises(RuntimeError, match="mongo down"):
        await end_model_loop_runs(store)


async def test_with_nothing_open_the_step_changes_nothing(caplog):
    store = InMemoryOrchestratorRunStore()
    await _create(store, _run("done", status="completed"))

    with caplog.at_level("INFO"):
        assert await end_model_loop_runs(store) == UpgradeCounts()

    assert len(_events(caplog, "model_loop_runs_ended_at_upgrade")) == 1


# The step, then cancellation recovery, on the production runtime. Each Run is
# made by today's code in its own world: the harness fixtures fix one room and
# one Run, so one runtime cannot hold all three.


async def _upgrade_and_recover(world) -> None:
    world.drop_session()
    assert await end_model_loop_runs(world.store) == UpgradeCounts(requested=1)
    await world.runtime.recovery_cycle.run_once()


async def _held_call_run(monkeypatch):
    from execution.orchestrator.models import ToolSuspension
    from tests._orchestrator_helpers import tool_events
    from tests._reply_harness import ModelLoopWorld
    from tests.test_orchestrator_a2a_hitl_recovery_auth import setup_waiting

    *_, call, _route = await setup_waiting()
    call = call.model_copy(
        update={
            "tool_name": "fake_agent_pause",
            "state": "working",
            "pending_interaction_id": None,
            "interaction_revision": None,
            "interaction_fingerprint": None,
        }
    )
    world = await ModelLoopWorld.start(
        monkeypatch,
        profile_id="fast",
        scripts=[
            tool_events(("call-1", "fake_agent_pause", '{"status":"input_required"}'))
        ],
        suspension=ToolSuspension(
            invocation_id=call.invocation_id,
            status="waiting_external",
            call_record_id=call.call_record_id,
        ),
        call=call,
    )
    assert world.outcome.outcome == "waiting_external"
    assert call.a2a_task_id == "task-1"
    return world


async def test_recovery_cancels_the_ask_cards_approval_rows(monkeypatch):
    from tests.test_model_loop_upgrade_cards import _ask_card_world

    world = await _ask_card_world(monkeypatch)
    message_id = (await world.run()).request.user_message_id

    await _upgrade_and_recover(world)

    assert (await world.run()).status == "canceled"
    # Recovery cancels the message's rows; the closeout may ask again.
    assert set(world.question_cancellations) == {message_id}
    assert await world.pending_approval_rows() == []
    assert world.agent.canceled == []


async def test_recovery_abandons_a_parked_question_and_cancels_its_task(monkeypatch):
    from tests.test_model_loop_upgrade_cards import _agent_question_world

    world = await _agent_question_world(monkeypatch)
    call = world.call
    assert call.a2a_task_id == "task-1"

    await _upgrade_and_recover(world)

    assert (await world.run()).status == "canceled"
    assert await world.owner.abandonment(call.pending_interaction_id) is not None
    assert [command.call_record_id for command in world.agent.canceled] == [
        call.call_record_id
    ]


async def test_recovery_cancels_a_held_calls_remote_task(monkeypatch):
    world = await _held_call_run(monkeypatch)
    call = world.call

    await _upgrade_and_recover(world)

    assert (await world.run()).status == "canceled"
    assert [command.call_record_id for command in world.agent.canceled] == [
        call.call_record_id
    ]


def test_the_lifespan_ends_model_loop_runs_before_recovery_starts():
    """After the Run store is bound, before the recovery and projection jobs."""
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "container.py").read_text()
    bound = source.index("execution_facade.bind_run_store(")
    step = source.index("await end_model_loop_runs(")
    recovery = source.index("await orchestrator_recovery_job.start()")
    projection = source.index("await orchestrator_projection_job.start()")
    assert bound < step < recovery < projection
    assert source.count("end_model_loop_runs(") == 1
