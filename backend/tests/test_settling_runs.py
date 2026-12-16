"""A closed Session's streams stay open while one of its Runs is settling."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from execution.orchestrator.persistence import NON_TERMINAL_RUN_STATUSES
from execution.repository.active_runs import (
    SETTLING_WINDOW,
    has_settling_run,
    settling_runs_filter,
)
from execution.repository.orchestrator.stores import _bounded

ROOT_CONTAINER = Path(__file__).resolve().parents[1] / "container.py"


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
