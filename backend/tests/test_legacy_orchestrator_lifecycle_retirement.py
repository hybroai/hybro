"""C2 step 3: legacy orchestrator runs are deleted and their branches retired."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from scripts.delete_legacy_orchestrator_runs import delete_legacy_orchestrator_runs
from tests.test_legacy_lifecycle_readiness import FakeDatabase, _matches

BACKEND = Path(__file__).resolve().parents[1]


class DeletingCollection:
    def __init__(self, documents: list[dict[str, Any]]) -> None:
        self.documents = documents

    def find(self, query: dict[str, Any], projection: dict[str, int] | None = None):
        rows = [dict(row) for row in self.documents if _matches(row, query)]

        class _Cursor:
            async def to_list(self, length=None):
                return rows

        return _Cursor()

    async def count_documents(self, query: dict[str, Any]) -> int:
        return sum(1 for row in self.documents if _matches(row, query))

    async def delete_many(self, query: dict[str, Any]):
        kept = [row for row in self.documents if not _in_matches(row, query)]
        deleted = len(self.documents) - len(kept)
        self.documents[:] = kept
        return type("Result", (), {"deleted_count": deleted})()


def _in_matches(row: dict[str, Any], query: dict[str, Any]) -> bool:
    for key, condition in query.items():
        if key == "$and":
            if not all(_in_matches(row, branch) for branch in condition):
                return False
        elif isinstance(condition, dict) and "$in" in condition and len(condition) == 1:
            if row.get(key) not in condition["$in"]:
                return False
        elif not _matches(row, {key: condition}):
            return False
    return True


class DeletingDatabase(FakeDatabase):
    def __init__(self, collections: dict[str, list[dict[str, Any]]]) -> None:
        super().__init__(collections)
        self._handles = {
            name: DeletingCollection(rows) for name, rows in collections.items()
        }

    def __getitem__(self, name: str) -> DeletingCollection:
        if name not in self._handles:
            self.collections[name] = []
            self._handles[name] = DeletingCollection(self.collections[name])
        return self._handles[name]


def _database() -> DeletingDatabase:
    return DeletingDatabase(
        {
            "orchestrator_runs": [
                {"run_id": "v5", "schema_version": 5, "status": "completed"},
                {"run_id": "legacy", "lifecycle_family": "legacy", "status": "failed"},
                {"run_id": "unmarked", "status": "running"},
                {
                    "run_id": "canonical",
                    "lifecycle_family": "canonical",
                    "schema_version": 6,
                    "status": "running",
                },
            ],
            "orchestrator_run_events": [
                {"run_id": "v5", "sequence": 1},
                {"run_id": "legacy", "sequence": 1},
                {"run_id": "canonical", "sequence": 1},
            ],
            "orchestrator_recovery_leases": [
                {"run_id": "unmarked"},
                {"run_id": "canonical"},
            ],
            "orchestrator_agent_calls": [
                {"run_id": "legacy", "status": "working"},
                {"run_id": "canonical", "status": "working"},
            ],
            "orchestrator_agent_tool_bindings": [
                {"run_id": "v5"},
                {"run_id": "canonical"},
            ],
        }
    )


@pytest.mark.asyncio
async def test_dry_run_counts_legacy_runs_without_deleting():
    database = _database()

    result = await delete_legacy_orchestrator_runs(database, apply=False)

    assert result.matched_run_ids == ["v5", "legacy", "unmarked"]
    assert result.deleted == {}
    assert len(database.collections["orchestrator_runs"]) == 4


@pytest.mark.asyncio
async def test_apply_deletes_legacy_runs_and_their_run_scoped_rows():
    database = _database()

    result = await delete_legacy_orchestrator_runs(database, apply=True)

    assert result.deleted == {
        "orchestrator_run_events": 2,
        "orchestrator_recovery_leases": 1,
        "orchestrator_agent_calls": 1,
        "orchestrator_agent_tool_bindings": 1,
        "orchestrator_runs": 3,
    }
    for name in (
        "orchestrator_runs",
        "orchestrator_run_events",
        "orchestrator_recovery_leases",
        "orchestrator_agent_calls",
        "orchestrator_agent_tool_bindings",
    ):
        assert [row["run_id"] for row in database.collections[name]] == ["canonical"]


@pytest.mark.asyncio
async def test_apply_is_a_no_op_when_no_legacy_runs_remain():
    database = DeletingDatabase(
        {"orchestrator_runs": [{"run_id": "c", "lifecycle_family": "canonical"}]}
    )

    result = await delete_legacy_orchestrator_runs(database, apply=True)

    assert result.matched_run_ids == []
    assert result.deleted == {}


def test_producer_policy_marks_private_fields_without_legacy_wording():
    source = (BACKEND / "delivery" / "producer_policy.py").read_text()

    assert "private_legacy_only" not in source
    assert '"private_only"' in source
