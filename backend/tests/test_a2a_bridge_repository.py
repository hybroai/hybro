from __future__ import annotations

from datetime import UTC, datetime, timedelta

from a2a_bridge.repository import (
    CONTEXTS_COLLECTION,
    TASKS_COLLECTION,
    A2ABridgeRepository,
)
from tests.fakes.a2a_bridge import FakeMongoDAL

NOW = datetime(2026, 1, 15, 12, 0, 0, tzinfo=UTC)


def _repository() -> tuple[A2ABridgeRepository, FakeMongoDAL]:
    dal = FakeMongoDAL()
    return A2ABridgeRepository(dal), dal


def _task(task_id: str, context_id: str, *, seq: int = 1, **overrides) -> dict:
    task = {
        "task_id": task_id,
        "seq": seq,
        "context_id": context_id,
        "agent_id": "agent-1",
        "harness_id": "harness-1",
        "message_text": "hi",
        "state": "submitted",
        "c1_response_id": None,
        "cancel_requested": False,
        "attempts": 0,
        "not_before": None,
        "created_at": NOW,
        "updated_at": NOW,
    }
    task.update(overrides)
    return task


async def test_ensure_indexes_creates_unique_and_lookup_indexes() -> None:
    repository, dal = _repository()

    await repository.ensure_indexes()

    assert len(dal.collections[CONTEXTS_COLLECTION].indexes) == 1
    assert dal.collections[CONTEXTS_COLLECTION].indexes[0][1]["unique"] is True
    tasks = dal.collections[TASKS_COLLECTION].indexes
    assert {kwargs.get("name") for _, kwargs in tasks} == {
        "unique_task_id",
        "context_seq",
        "task_state",
    }


async def test_create_context_is_idempotent_and_tracks_sequence() -> None:
    repository, _ = _repository()

    first = await repository.create_context(
        "ctx-1", agent_id="agent-1", harness_id="harness-1", now=NOW
    )
    await repository.set_context_response(
        "ctx-1", "resp-1", now=datetime(2026, 1, 15, 13, 0, 0, tzinfo=UTC)
    )
    second = await repository.create_context(
        "ctx-1", agent_id="agent-1", harness_id="harness-1", now=NOW
    )
    seq = await repository.bump_seq("ctx-1")

    assert first["next_seq"] == 0
    assert second["last_response_id"] == "resp-1"
    assert second["created_at"] == NOW
    assert second["updated_at"] == datetime(2026, 1, 15, 13, 0, 0, tzinfo=UTC)
    assert seq == 1


async def test_create_task_and_update_task() -> None:
    repository, _ = _repository()
    await repository.create_task(_task("task-1", "ctx-1"))

    assert (await repository.get_task("task-1"))["state"] == "submitted"
    assert await repository.update_task("task-1", {"state": "working"}) is True
    assert (await repository.get_task("task-1"))["state"] == "working"
    assert await repository.update_task("missing", {"state": "working"}) is False


async def test_claim_next_submitted_is_fifo_and_marks_working() -> None:
    repository, _ = _repository()
    await repository.create_task(_task("task-1", "ctx-1", seq=1))
    await repository.create_task(_task("task-2", "ctx-2", seq=1))
    await repository.create_task(_task("task-0", "ctx-0", seq=1))
    dal_task = repository._tasks
    dal_task.documents[2]["created_at"] = NOW - timedelta(seconds=5)

    claimed = await repository.claim_next_submitted(NOW)

    assert claimed["task_id"] == "task-0"
    assert claimed["state"] == "working"
    assert (await repository.get_task("task-1"))["state"] == "submitted"


async def test_claim_next_submitted_skips_context_with_working_task() -> None:
    repository, _ = _repository()
    await repository.create_task(_task("task-1", "ctx-1", state="working"))
    await repository.create_task(_task("task-2", "ctx-1", seq=2))
    await repository.create_task(_task("task-3", "ctx-2", seq=1))

    claimed = await repository.claim_next_submitted(NOW)

    assert claimed["task_id"] == "task-3"


async def test_claim_next_submitted_honors_not_before_backoff() -> None:
    repository, _ = _repository()
    await repository.create_task(
        _task("task-1", "ctx-1", not_before=NOW + timedelta(seconds=30))
    )
    await repository.create_task(_task("task-2", "ctx-2"))

    first = await repository.claim_next_submitted(NOW)
    assert first["task_id"] == "task-2"

    second = await repository.claim_next_submitted(NOW)
    assert second is None

    third = await repository.claim_next_submitted(NOW + timedelta(seconds=31))
    assert third["task_id"] == "task-1"


async def test_claim_next_submitted_does_not_reclaim_working_tasks() -> None:
    repository, _ = _repository()
    await repository.create_task(_task("task-1", "ctx-1", state="working"))

    assert await repository.claim_next_submitted(NOW) is None


async def test_list_working_tasks_returns_only_working_rows() -> None:
    repository, _ = _repository()
    await repository.create_task(_task("task-1", "ctx-1", state="working"))
    await repository.create_task(_task("task-2", "ctx-2", state="submitted"))

    rows = await repository.list_working_tasks()

    assert [row["task_id"] for row in rows] == ["task-1"]
