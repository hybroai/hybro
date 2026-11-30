"""The compaction sweep's active-room gate reads canonical orchestrator Runs."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from common.dto import CompactionResult
from execution.orchestrator.persistence import (
    NON_TERMINAL_RUN_STATUSES,
    ORCHESTRATOR_RUNS_COLLECTION,
)
from execution.repository.active_runs import CanonicalActiveRunRoomReader
from jobs.compaction_sweep import CompactionSweep, CompactionSweepDeps

ROOT_CONTAINER = Path(__file__).resolve().parents[1] / "container.py"


class _FakeRunsCollection:
    """Applies the ``distinct`` filter shape the reader sends."""

    def __init__(self, documents: list[dict[str, Any]]) -> None:
        self.documents = documents
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def distinct(self, key: str, query: dict | None = None) -> list:
        query = query or {}
        self.calls.append((key, query))
        allowed = set(query["status"]["$in"])
        values: list = []
        for document in self.documents:
            if document.get("status") not in allowed:
                continue
            value = document.get(key)
            if value not in values:
                values.append(value)
        return values


class _FakeMongo:
    def __init__(self, collection: _FakeRunsCollection) -> None:
        self.collection_names: list[str] = []
        self._collection = collection

    def collection(self, name: str) -> _FakeRunsCollection:
        self.collection_names.append(name)
        return self._collection


def _reader(documents: list[dict[str, Any]]):
    collection = _FakeRunsCollection(documents)
    mongo = _FakeMongo(collection)
    return CanonicalActiveRunRoomReader(mongo), mongo, collection


@pytest.mark.asyncio
async def test_reader_queries_orchestrator_runs_with_the_active_index_predicate():
    reader, mongo, collection = _reader([])

    assert await reader.get_room_ids_with_non_terminal_runs() == []

    assert mongo.collection_names == [ORCHESTRATOR_RUNS_COLLECTION]
    assert collection.calls == [
        ("room_id", {"status": {"$in": list(NON_TERMINAL_RUN_STATUSES)}})
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", NON_TERMINAL_RUN_STATUSES)
async def test_reader_reports_every_non_terminal_status(status: str):
    reader, _, _ = _reader([{"room_id": "room-1", "status": status}])

    assert await reader.get_room_ids_with_non_terminal_runs() == ["room-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status", ["completed", "failed", "canceled", "budget_exhausted"]
)
async def test_reader_ignores_terminal_runs(status: str):
    reader, _, _ = _reader([{"room_id": "room-1", "status": status}])

    assert await reader.get_room_ids_with_non_terminal_runs() == []


@pytest.mark.asyncio
async def test_reader_drops_empty_room_ids_and_returns_strings():
    collection = _FakeRunsCollection([])
    collection.distinct = AsyncMock(return_value=["room-a", None, "", 42])
    reader = CanonicalActiveRunRoomReader(_FakeMongo(collection))

    assert await reader.get_room_ids_with_non_terminal_runs() == ["room-a", "42"]


@pytest.mark.asyncio
async def test_reader_propagates_lookup_errors_so_the_sweep_fails_closed():
    collection = _FakeRunsCollection([])
    collection.distinct = AsyncMock(side_effect=RuntimeError("db down"))
    reader = CanonicalActiveRunRoomReader(_FakeMongo(collection))

    with pytest.raises(RuntimeError, match="db down"):
        await reader.get_room_ids_with_non_terminal_runs()


@pytest.mark.asyncio
async def test_sweep_skips_rooms_with_an_active_canonical_run():
    reader, _, _ = _reader(
        [
            {"room_id": "room-running", "status": "running"},
            {"room_id": "room-awaiting-user", "status": "awaiting_user"},
            {"room_id": "room-waiting-external", "status": "waiting_external"},
            {"room_id": "room-done", "status": "completed"},
        ]
    )
    compaction = AsyncMock()
    compaction.compact_if_needed = AsyncMock(
        return_value=CompactionResult(
            conversation_id="x", compacted_count=0, tokens_saved=0
        )
    )
    sweep = CompactionSweep(interval_minutes=60)
    sweep.set_sweep_deps(
        CompactionSweepDeps(
            list_room_ids_with_memory=AsyncMock(
                return_value=[
                    "room-running",
                    "room-awaiting-user",
                    "room-waiting-external",
                    "room-done",
                    "room-idle",
                ]
            ),
            get_room_ids_with_non_terminal_runs=(
                reader.get_room_ids_with_non_terminal_runs
            ),
            context_compaction=compaction,
        )
    )

    stats = await sweep.sweep()

    assert stats["scanned"] == 5
    assert stats["skipped"] == 3
    compacted = sorted(c.args[0] for c in compaction.compact_if_needed.await_args_list)
    assert compacted == ["room-done", "room-idle"]


def test_container_wires_the_canonical_reader_before_the_sweep_deps():
    source = ROOT_CONTAINER.read_text(encoding="utf-8")
    sweep_deps_at = source.index("compaction_sweep.set_sweep_deps(")
    reader_at = source.index("CanonicalActiveRunRoomReader(")

    assert reader_at < sweep_deps_at
    sweep_block = source[
        sweep_deps_at : source.index("orphaned_upload_cleaner", sweep_deps_at)
    ]
    assert '"run_repository"' not in sweep_block
    assert (
        "canonical_active_run_rooms.get_room_ids_with_non_terminal_runs" in sweep_block
    )


def _matches(document: dict[str, Any], query: dict[str, Any]) -> bool:
    """The operators ``settling_runs_filter`` uses: equality, $in, $gte."""
    for key, condition in query.items():
        value = document.get(key)
        if isinstance(condition, dict):
            if "$in" in condition and value not in condition["$in"]:
                return False
            if "$gte" in condition and (value is None or value < condition["$gte"]):
                return False
        elif value != condition:
            return False
    return True


@pytest.mark.parametrize(
    ("change", "settling"),
    [
        ({}, True),
        ({"projection_state": "blocked"}, False),
        ({"projection_state": "settled"}, False),
        ({"status": "running"}, False),
        ({"room_id": "room-2"}, False),
        ({"updated_at": "old"}, False),
    ],
)
def test_a_settling_run_is_terminal_pending_and_recent(change, settling):
    from datetime import UTC, datetime, timedelta

    from execution.repository.active_runs import SETTLING_WINDOW, settling_runs_filter

    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    document = {
        "room_id": "room-1",
        "status": "canceled",
        "projection_state": "pending",
        "updated_at": now - timedelta(seconds=5),
    }
    document.update(change)
    if document["updated_at"] == "old":
        document["updated_at"] = now - SETTLING_WINDOW - timedelta(seconds=1)

    query = settling_runs_filter("room-1", now=now)

    assert _matches(document, query) is settling
    assert "running" in NON_TERMINAL_RUN_STATUSES


class _FakeRawRunsCollection:
    """A Motor-like collection the run store's boundary wraps."""

    def __init__(self, documents: list[dict[str, Any]]) -> None:
        self.documents = documents

    async def find_one(self, query: dict[str, Any], *args: Any, **kwargs: Any):
        return next((d for d in self.documents if _matches(d, query)), None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("projection", "settling"), [("pending", True), ("settled", False)]
)
async def test_settling_runs_are_read_through_the_run_stores_boundary(
    projection, settling
):
    from datetime import UTC, datetime, timedelta

    from execution.repository.active_runs import has_settling_run
    from execution.repository.orchestrator.stores import _bounded

    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    collection = _bounded(
        _FakeRawRunsCollection(
            [
                {
                    "room_id": "room-1",
                    "status": "canceled",
                    "projection_state": projection,
                    "updated_at": now - timedelta(seconds=5),
                }
            ]
        )
    )

    assert await has_settling_run(collection, "room-1", now=now) is settling


def test_the_container_reads_settling_runs_through_the_shared_read():
    source = ROOT_CONTAINER.read_text()
    assert "has_settling_run(" in source
    assert "settling_runs_filter(" not in source
