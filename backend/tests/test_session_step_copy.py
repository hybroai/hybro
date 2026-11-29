"""The startup copy of existing Sessions' ``requests[]`` into ``session_steps``."""

from __future__ import annotations

import asyncio
import inspect
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pymongo.errors import DuplicateKeyError

import container
from session.repository.mongo import (
    STEP_COPY_MARKER_ID,
    MongoSessionRepository,
)
from tests.fakes.mongo_collection import FakeMongo

NOW = datetime(2026, 10, 14, tzinfo=UTC)
_OLD_FIELDS = (
    "requests",
    "last_client_request_id",
    "last_user_message_id",
    "last_accepted_agent_id",
    "last_send_event_seq",
)


def _old_session(session_id: str, *request_ids: str, **extra: Any) -> dict[str, Any]:
    requests = [
        {
            "client_request_id": request_id,
            "user_message_id": f"msg-{session_id}-{request_id}",
            "client_id": "client_ci",
            "sent_at": NOW + timedelta(seconds=index),
        }
        for index, request_id in enumerate(request_ids)
    ]
    doc: dict[str, Any] = {
        "session_id": session_id,
        "owner_user_id": "owner-1",
        "client_id": "client_ci",
        "client_label": "CI bot",
        "conversation_id": f"conv-{session_id}",
        "creation_request_id": f"open-{session_id}",
        "requests": requests,
        "last_client_request_id": request_ids[-1] if request_ids else None,
        "last_user_message_id": requests[-1]["user_message_id"] if requests else None,
        "last_accepted_agent_id": "agent-latest" if request_ids else None,
        "last_send_event_seq": 42 if request_ids else 0,
        "status": "open",
        "opened_at": NOW,
        "last_activity_at": NOW,
        "closed_at": None,
    }
    doc.update(extra)
    return doc


async def _ready(rows: dict[str, list[dict[str, Any]]]):
    mongo = FakeMongo(rows)
    repository = MongoSessionRepository(mongo)
    await repository.ensure_indexes()
    return repository, mongo


def _steps(mongo: FakeMongo) -> list[dict[str, Any]]:
    return sorted(
        (
            {key: value for key, value in row.items() if key != "_id"}
            for row in mongo.collection("session_steps").rows
        ),
        key=lambda row: (row["session_id"], row["sent_at"]),
    )


def _markers(mongo: FakeMongo) -> list[dict[str, Any]]:
    return mongo.collection("migration_markers").rows


@pytest.mark.asyncio
async def test_the_copy_moves_every_request_to_a_step_and_unsets_the_array():
    repository, mongo = await _ready(
        {"sessions": [_old_session("s1", "cr-1", "cr-2"), _old_session("s2", "cr-a")]}
    )

    await repository.copy_requests_to_steps()

    assert _steps(mongo) == [
        {
            "session_id": "s1",
            "step_id": "cr-1",
            "user_message_id": "msg-s1-cr-1",
            # Only the latest request kept its agent and its log position.
            "agent_id": None,
            "client_id": "client_ci",
            "sent_at": NOW,
            "event_seq": 0,
            "client_canceled_at": None,
        },
        {
            "session_id": "s1",
            "step_id": "cr-2",
            "user_message_id": "msg-s1-cr-2",
            "agent_id": "agent-latest",
            "client_id": "client_ci",
            "sent_at": NOW + timedelta(seconds=1),
            "event_seq": 42,
            "client_canceled_at": None,
        },
        {
            "session_id": "s2",
            "step_id": "cr-a",
            "user_message_id": "msg-s2-cr-a",
            "agent_id": "agent-latest",
            "client_id": "client_ci",
            "sent_at": NOW,
            "event_seq": 42,
            "client_canceled_at": None,
        },
    ]
    for row in mongo.collection("sessions").rows:
        for field in _OLD_FIELDS:
            assert field not in row
        # Everything else on the record stays.
        assert row["status"] == "open"
        assert row["conversation_id"] == f"conv-{row['session_id']}"
    [marker] = _markers(mongo)
    assert marker["_id"] == STEP_COPY_MARKER_ID
    assert marker["status"] == "complete"
    assert marker["version"] == 1


@pytest.mark.asyncio
async def test_a_request_from_before_clients_copies_without_a_client():
    old = _old_session("s1", "cr-1")
    old["requests"][0].pop("client_id")
    old["requests"][0]["source_id"] = "client_ci"
    repository, mongo = await _ready({"sessions": [old]})

    await repository.copy_requests_to_steps()

    [step] = _steps(mongo)
    assert step["client_id"] is None
    assert (await repository.steps("s1"))[0].client_id is None


@pytest.mark.asyncio
async def test_a_session_without_requests_loses_the_old_fields_too():
    repository, mongo = await _ready({"sessions": [_old_session("s1")]})

    await repository.copy_requests_to_steps()

    assert _steps(mongo) == []
    [row] = mongo.collection("sessions").rows
    for field in _OLD_FIELDS:
        assert field not in row
    assert len(_markers(mongo)) == 1


@pytest.mark.asyncio
async def test_a_fresh_install_gets_the_marker():
    repository, mongo = await _ready({})

    await repository.copy_requests_to_steps()

    [marker] = _markers(mongo)
    assert marker["_id"] == STEP_COPY_MARKER_ID
    assert marker["status"] == "complete"


@pytest.mark.asyncio
async def test_a_second_run_reads_only_the_marker():
    repository, mongo = await _ready({"sessions": [_old_session("s1", "cr-1")]})
    await repository.copy_requests_to_steps()
    before = (_steps(mongo), list(_markers(mongo)))
    sessions = mongo.collection("sessions")

    async def no_scan(*args: Any, **kwargs: Any):
        raise AssertionError("the copy ran again")

    sessions.find = no_scan  # type: ignore[method-assign]
    await repository.copy_requests_to_steps()

    assert (_steps(mongo), list(_markers(mongo))) == before


@pytest.mark.asyncio
async def test_an_interrupted_copy_continues_without_a_second_step():
    repository, mongo = await _ready(
        {"sessions": [_old_session("s1", "cr-1", "cr-2"), _old_session("s2", "cr-a")]}
    )
    sessions = mongo.collection("sessions")
    # The steps of the first session are written, then its unset fails.
    sessions.fail_update_one = RuntimeError("connection lost")

    with pytest.raises(RuntimeError, match="connection lost"):
        await repository.copy_requests_to_steps()

    assert len(_steps(mongo)) == 2
    assert _markers(mongo) == []
    assert "requests" in sessions.rows[0]

    sessions.fail_update_one = None
    await repository.copy_requests_to_steps()

    assert [(s["session_id"], s["step_id"]) for s in _steps(mongo)] == [
        ("s1", "cr-1"),
        ("s1", "cr-2"),
        ("s2", "cr-a"),
    ]
    assert all("requests" not in row for row in sessions.rows)
    assert len(_markers(mongo)) == 1


@pytest.mark.asyncio
async def test_a_step_already_copied_keeps_its_first_write():
    repository, mongo = await _ready({"sessions": [_old_session("s1", "cr-1")]})
    await mongo.collection("session_steps").insert_one(
        {
            "session_id": "s1",
            "step_id": "cr-1",
            "user_message_id": "msg-s1-cr-1",
            "agent_id": "agent-latest",
            "client_id": "client_ci",
            "sent_at": NOW,
            "event_seq": 42,
        }
    )

    await repository.copy_requests_to_steps()

    assert len(_steps(mongo)) == 1


@pytest.mark.asyncio
async def test_a_copy_that_loses_a_step_to_another_copy_goes_on():
    repository, mongo = await _ready({"sessions": [_old_session("s1", "cr-1", "cr-2")]})
    steps = mongo.collection("session_steps")
    real_update = steps.update_one

    async def racing_update(query, update, **kwargs):
        # Another copy's upsert of the same step lands first.
        await real_update(query, update, **kwargs)
        raise DuplicateKeyError("dup")

    steps.update_one = racing_update  # type: ignore[method-assign]

    await repository.copy_requests_to_steps()

    assert [s["step_id"] for s in _steps(mongo)] == ["cr-1", "cr-2"]
    assert "requests" not in mongo.collection("sessions").rows[0]
    assert len(_markers(mongo)) == 1


@pytest.mark.asyncio
async def test_two_copies_at_once_leave_one_step_per_request():
    repository, mongo = await _ready(
        {"sessions": [_old_session("s1", "cr-1", "cr-2"), _old_session("s2", "cr-a")]}
    )
    steps = mongo.collection("session_steps")
    real_update = steps.update_one

    async def interleaving_update(query, update, **kwargs):
        await asyncio.sleep(0)
        return await real_update(query, update, **kwargs)

    steps.update_one = interleaving_update  # type: ignore[method-assign]

    await asyncio.gather(
        repository.copy_requests_to_steps(),
        MongoSessionRepository(mongo).copy_requests_to_steps(),
    )

    assert [(s["session_id"], s["step_id"]) for s in _steps(mongo)] == [
        ("s1", "cr-1"),
        ("s1", "cr-2"),
        ("s2", "cr-a"),
    ]
    assert all("requests" not in row for row in mongo.collection("sessions").rows)


@pytest.mark.asyncio
async def test_a_copy_that_leaves_requests_behind_fails_without_the_marker():
    repository, mongo = await _ready({"sessions": [_old_session("s1", "cr-1")]})
    sessions = mongo.collection("sessions")

    async def unset_nothing(query, update, **kwargs):
        return False

    sessions.update_one = unset_nothing  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="session_steps"):
        await repository.copy_requests_to_steps()

    assert _markers(mongo) == []


@pytest.mark.asyncio
async def test_the_copy_reads_sessions_in_bounded_pages():
    repository, mongo = await _ready(
        {"sessions": [_old_session(f"s{n}", "cr-1") for n in range(5)]}
    )
    sessions = mongo.collection("sessions")
    real_find = sessions.find
    limits: list[int | None] = []

    async def find(query, **kwargs):
        limits.append(kwargs.get("limit"))
        return await real_find(query, **kwargs)

    sessions.find = find  # type: ignore[method-assign]

    await repository.copy_requests_to_steps(page_size=2)

    assert limits == [2, 2, 2]
    assert len(_steps(mongo)) == 5
    assert len(_markers(mongo)) == 1


def test_startup_runs_the_copy_after_the_indexes_and_before_the_facade():
    source = inspect.getsource(container._runtime_lifespan)

    indexes = source.index("await session_repository.ensure_indexes()")
    copy = source.index("await session_repository.copy_requests_to_steps()")
    facade = source.index("session_facade = SessionFacade(")
    assert indexes < copy < facade


@pytest.mark.asyncio
async def test_the_copy_counts_only_the_steps_it_wrote(monkeypatch):
    repository, mongo = await _ready({"sessions": [_old_session("s1", "cr-1", "cr-2")]})
    await mongo.collection("session_steps").insert_one(
        {"session_id": "s1", "step_id": "cr-1", "user_message_id": "m", "sent_at": NOW}
    )
    emitted: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "session.repository.mongo.logger.emit",
        lambda event, **fields: emitted.append(fields),
    )

    await repository.copy_requests_to_steps()

    assert emitted == [{"sessions": 1, "steps": 1}]


async def _reads(h, session_id: str):
    from tests.test_session_facade import OWNER

    return (
        await h.check(),
        await h.facade.steps_for_owner(session_id, owner=OWNER),
        await h.facade.record_for_owner(session_id, owner=OWNER),
    )


async def _copied_reads_the_same(h, session_id: str):
    before = await _reads(h, session_id)
    # The same session as an old document with its request list.
    record = h.store.records[session_id]
    steps = h.store.steps_by_session[session_id]
    old = record.model_dump()
    old.update(
        requests=[
            {
                "client_request_id": step.step_id,
                "user_message_id": step.user_message_id,
                "client_id": step.client_id,
                "sent_at": step.sent_at,
            }
            for step in steps
        ],
        last_client_request_id=steps[-1].step_id,
        last_user_message_id=steps[-1].user_message_id,
        last_accepted_agent_id=steps[-1].agent_id,
        last_send_event_seq=steps[-1].event_seq,
    )
    repository, _mongo = await _ready({"sessions": [old]})
    await repository.copy_requests_to_steps()
    h.facade._store = repository

    after = await _reads(h, session_id)

    assert after == before
    return after


@pytest.mark.asyncio
async def test_a_copied_session_reads_the_same_through_the_facade():
    from tests.test_session_facade import _two_completed_requests, make_harness

    h = make_harness(start_grace_seconds=1.0)
    first = await _two_completed_requests(h)
    h.clock.now = 60.0

    await _copied_reads_the_same(h, first.session_id)


@pytest.mark.asyncio
async def test_a_copied_waiting_session_names_the_same_paused_agent():
    from tests.test_session_facade import AGENT, WAITING, make_harness, started

    h = make_harness(start_grace_seconds=1.0)
    h.engine.on_schedule = [started("msg-1"), WAITING]
    first = await h.send()
    # No run reports the trigger, so the agent comes from the step.
    h.engine.runs = []
    h.clock.now = 60.0

    _status, _steps, record = await _copied_reads_the_same(h, first.session_id)

    assert record.state == "waiting_on_owner"
    assert record.paused_agent_id == AGENT
