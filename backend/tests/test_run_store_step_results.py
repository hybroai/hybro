"""``load_step_results`` on the Mongo and the in-memory Run stores.

The Mongo store is tested over a collection fake that runs the aggregate's
``$match`` and ``$project`` stages with Mongo's path and ``$arrayElemAt``
semantics; documents are written as the store writes them (``model_dump``
by alias, so the container is ``room_id``).
"""

from __future__ import annotations

import logging
from copy import deepcopy
from typing import Any

import pytest

from execution.orchestrator.models import OrchestratorRunState, StoredStepResult
from execution.repository.orchestrator.run_store import MongoOrchestratorRunStore
from tests.orchestrator_harness.in_memory import InMemoryOrchestratorRunStore
from tests.test_execution_step_results import _agent_failure, _run
from tests.test_orchestrator_passthrough import answer

_MISSING = object()
FILE = "f" * 32


def _path(value: Any, path: str) -> Any:
    """Mongo's ``$a.b``: through an array, each element's field."""
    for part in path.split("."):
        if isinstance(value, list):
            value = [
                item[part] for item in value if isinstance(item, dict) and part in item
            ]
        elif isinstance(value, dict):
            value = value.get(part, _MISSING)
        else:
            return _MISSING
        if value is _MISSING:
            return _MISSING
    return value


def _evaluate(document: dict, expression: Any) -> Any:
    if isinstance(expression, str) and expression.startswith("$"):
        return _path(document, expression[1:])
    if isinstance(expression, dict) and set(expression) == {"$arrayElemAt"}:
        array, index = expression["$arrayElemAt"]
        value = _evaluate(document, array)
        if not isinstance(value, list) or not -len(value) <= index < len(value):
            return _MISSING
        return value[index]
    raise AssertionError(f"unsupported expression {expression!r}")


def _matches(document: dict, query: dict) -> bool:
    for key, condition in query.items():
        value = _path(document, key)
        if isinstance(condition, dict) and set(condition) == {"$in"}:
            if value is _MISSING or value not in condition["$in"]:
                return False
        elif isinstance(condition, dict):
            raise AssertionError(f"unsupported condition {condition!r}")
        elif value != condition:
            return False
    return True


def _project(document: dict, projection: dict) -> dict:
    projected: dict = {}
    for key, spec in projection.items():
        if spec == 0:
            continue
        value = _path(document, key) if spec == 1 else _evaluate(document, spec)
        if value is not _MISSING:
            projected[key] = value
    return projected


class _Cursor:
    def __init__(self, values: list[dict]) -> None:
        self.values = values

    async def to_list(self, length=None):
        return deepcopy(self.values)


class AggregatingCollection:
    def __init__(self, documents: list[dict]) -> None:
        self.documents = documents
        self.pipelines: list[list[dict]] = []
        self.outputs: list[dict] = []

    def aggregate(self, pipeline: list[dict]) -> _Cursor:
        self.pipelines.append(pipeline)
        values = deepcopy(self.documents)
        for stage in pipeline:
            if "$match" in stage:
                values = [item for item in values if _matches(item, stage["$match"])]
            elif "$project" in stage:
                values = [_project(item, stage["$project"]) for item in values]
            else:
                raise AssertionError(f"unsupported stage {stage!r}")
        self.outputs.extend(values)
        return _Cursor(values)


def _document(run: OrchestratorRunState) -> dict:
    return run.model_dump(mode="python")


async def _runs() -> list[OrchestratorRunState]:
    failed = await _run(
        _agent_failure(
            agent_error_code="quota",
            agent_error_message="No quota.",
            error_message="never read",
            artifact_refs=[f"/api/v1/files/{FILE}/content"],
        ),
        run_id="run-failed",
    )
    completed = await _run(answer("The answer."), run_id="run-completed")
    other_room = completed.model_copy(
        update={"run_id": "run-other-room", "conversation_id": "room-2"}
    )
    return [failed, completed, other_room]


def _expected() -> dict[str, StoredStepResult]:
    return {
        "run-failed": StoredStepResult(
            run_id="run-failed",
            status="failed",
            terminal_reason="agent_failed",
            result_status="failed",
            artifact_refs=[f"/api/v1/files/{FILE}/content"],
            error_code=None,
            agent_error_code="quota",
            agent_error_message="No quota.",
        ),
        "run-completed": StoredStepResult(
            run_id="run-completed",
            status="completed",
            terminal_reason="completed",
            result_status="completed",
            artifact_refs=[],
        ),
    }


async def test_the_mongo_store_reads_the_projected_fields_of_the_container():
    runs = await _runs()
    collection = AggregatingCollection([_document(run) for run in runs])
    assert "room_id" in collection.documents[0]
    assert "conversation_id" not in collection.documents[0]
    store = MongoOrchestratorRunStore(collection)

    loaded = await store.load_step_results(
        "room-1", ["run-failed", "run-completed", "run-other-room"]
    )

    assert {item.run_id: item for item in loaded} == _expected()
    # Neither the agent's full answer nor Hybro's message leaves the store.
    for output in collection.outputs:
        assert "content" not in output
        assert "error_message" not in output
        assert "tool_batches" not in output
        assert "transcript" not in output


async def test_the_mongo_store_reads_one_query_for_the_ids_it_is_given():
    runs = await _runs()
    collection = AggregatingCollection([_document(run) for run in runs])
    store = MongoOrchestratorRunStore(collection)

    await store.load_step_results("room-1", ["run-failed"])

    [pipeline] = collection.pipelines
    match = pipeline[0]["$match"]
    assert match["room_id"] == "room-1"
    assert match["run_id"] == {"$in": ["run-failed"]}
    assert match["schema_version"] == {"$in": [5, 6]}


async def test_the_mongo_store_reads_nothing_for_no_ids():
    collection = AggregatingCollection([])

    assert await MongoOrchestratorRunStore(collection).load_step_results("r", []) == []
    assert collection.pipelines == []


async def test_a_document_that_does_not_parse_is_left_out_and_logged(caplog):
    runs = await _runs()
    documents = [_document(run) for run in runs]
    broken = deepcopy(documents[0])
    broken["run_id"] = "run-broken"
    entry = broken["tool_batches"][0]["entries"][0]
    entry["buffered_terminal_result"]["artifact_refs"] = "not-a-list"
    collection = AggregatingCollection([*documents, broken])
    store = MongoOrchestratorRunStore(collection)

    with caplog.at_level(logging.WARNING):
        loaded = await store.load_step_results("room-1", ["run-failed", "run-broken"])

    assert [item.run_id for item in loaded] == ["run-failed"]
    [record] = [
        r for r in caplog.records if r.getMessage() == "step_result_parse_failed"
    ]
    assert record.run_id == "run-broken"


async def test_the_in_memory_store_reads_the_same_fields():
    store = InMemoryOrchestratorRunStore()
    for run in await _runs():
        store.runs[run.run_id] = run

    loaded = await store.load_step_results(
        "room-1", ["run-failed", "run-completed", "run-other-room", "missing"]
    )

    assert {item.run_id: item for item in loaded} == _expected()


@pytest.mark.parametrize("store_kind", ["mongo", "memory"])
async def test_unsettled_and_model_runs_are_left_out(store_kind):
    from tests._orchestrator_helpers import make_run

    [failed, *_rest] = await _runs()
    running = failed.model_copy(update={"run_id": "run-running", "status": "running"})
    model_run = make_run(profile_id="fast").model_copy(
        update={"run_id": "run-model", "status": "completed"}
    )
    if store_kind == "mongo":
        store: Any = MongoOrchestratorRunStore(
            AggregatingCollection(
                [_document(failed), _document(running), _document(model_run)]
            )
        )
    else:
        store = InMemoryOrchestratorRunStore()
        for run in (failed, running, model_run):
            store.runs[run.run_id] = run

    loaded = await store.load_step_results(
        "room-1", ["run-failed", "run-running", "run-model"]
    )

    assert [item.run_id for item in loaded] == ["run-failed"]
