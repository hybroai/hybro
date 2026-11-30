"""Focused tests for step-3 orchestrator persistence wiring in container.py."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from execution.orchestrator.a2a_runtime.persistence import A2A_RUNTIME_COLLECTIONS
from execution.orchestrator.persistence import ORCHESTRATOR_COLLECTIONS
from execution.repository.orchestrator.epoch_bindings import (
    EpochScopedOrchestratorCleanup,
    bind_room_epoch_store,
    require_room_epoch_store,
    reset_room_epoch_store,
)
from execution.repository.orchestrator.stores import MongoRoomEpochStore

ROOT = Path(__file__).resolve().parents[1]


def _has_create_index(collection: MagicMock, keys, **kwargs) -> bool:
    return any(
        call.args == (keys,) and call.kwargs == kwargs
        for call in collection.create_index.call_args_list
    )


@pytest.mark.asyncio
async def test_ensure_orchestrator_indexes_registers_exact_metadata_inventory():
    from execution.repository.orchestrator.indexes import (
        ensure_orchestrator_indexes as _ensure_orchestrator_indexes,
    )

    collections: dict[str, MagicMock] = {}

    def _collection(name: str):
        if name not in collections:
            collection = MagicMock()
            collection.create_index = AsyncMock(return_value=f"{name}_idx")
            collection.drop_index = AsyncMock()
            collection.index_information = AsyncMock(return_value={})
            collections[name] = collection
        return collections[name]

    mongo = MagicMock()
    mongo.collection.side_effect = _collection

    await _ensure_orchestrator_indexes(mongo)

    expected_collections = {
        collection_definition.name
        for collection_definition in (
            *ORCHESTRATOR_COLLECTIONS,
            *A2A_RUNTIME_COLLECTIONS,
        )
    }
    assert set(collections) == expected_collections

    for collection_definition in (*ORCHESTRATOR_COLLECTIONS, *A2A_RUNTIME_COLLECTIONS):
        collection = collections[collection_definition.name]
        for index in collection_definition.indexes:
            kwargs = {"unique": index.unique, "name": index.name}
            if index.partial_filter is not None:
                kwargs["partialFilterExpression"] = dict(index.partial_filter)
            assert _has_create_index(
                collection,
                list(index.keys),
                **kwargs,
            ), f"{collection_definition.name}.{index.name}"


@pytest.mark.asyncio
async def test_ensure_orchestrator_indexes_removes_obsolete_active_room_index():
    from execution.repository.orchestrator.indexes import (
        ensure_orchestrator_indexes as _ensure_orchestrator_indexes,
    )

    collections: dict[str, MagicMock] = {}

    def _collection(name: str):
        if name not in collections:
            collection = MagicMock()
            collection.create_index = AsyncMock(return_value=f"{name}_idx")
            collection.drop_index = AsyncMock()
            collection.index_information = AsyncMock(
                return_value=(
                    {
                        "orchestrator_active_room_unique": {},
                        "orchestrator_active_room_unique_canceling": {},
                    }
                    if name == "orchestrator_runs"
                    else {}
                )
            )
            collections[name] = collection
        return collections[name]

    mongo = MagicMock()
    mongo.collection.side_effect = _collection

    await _ensure_orchestrator_indexes(mongo)

    runs = collections["orchestrator_runs"]
    assert [call.args for call in runs.drop_index.await_args_list] == [
        ("orchestrator_active_room_unique",),
        ("orchestrator_active_room_unique_canceling",),
    ]
    # One active Run per Room for the model loop; passthrough Runs (Session
    # steps) are left out, so several run at once.
    assert _has_create_index(
        runs,
        [("room_id", 1)],
        unique=True,
        name="orchestrator_active_room_model_loop_unique",
        partialFilterExpression={
            "status": {
                "$in": [
                    "queued",
                    "running",
                    "waiting_external",
                    "awaiting_user",
                    "canceling",
                    "finalizing",
                ]
            },
            "profile.profile_id": {"$in": ["fast", "ultimate"]},
        },
    )


@pytest.mark.asyncio
async def test_ensure_orchestrator_indexes_fails_if_obsolete_index_cannot_be_removed():
    from execution.repository.orchestrator.indexes import (
        ensure_orchestrator_indexes as _ensure_orchestrator_indexes,
    )

    runs = MagicMock()
    runs.index_information = AsyncMock(
        return_value={"orchestrator_active_room_unique": {}}
    )
    runs.drop_index = AsyncMock(side_effect=RuntimeError("drop failed"))
    mongo = MagicMock()
    mongo.collection.return_value = runs

    with pytest.raises(
        RuntimeError, match="obsolete orchestrator Run index removal failed"
    ):
        await _ensure_orchestrator_indexes(mongo)

    runs.create_index.assert_not_called()


def test_epoch_store_binding_is_bind_reset_and_fail_fast():
    with pytest.raises(RuntimeError, match="has not been bound"):
        require_room_epoch_store()

    first = MongoRoomEpochStore(MagicMock())
    second = MongoRoomEpochStore(MagicMock())
    bind_room_epoch_store(first)
    assert require_room_epoch_store() is first
    # Idempotent re-binding for lifespan restarts keeps the latest store.
    bind_room_epoch_store(second)
    assert require_room_epoch_store() is second

    reset_room_epoch_store()
    with pytest.raises(RuntimeError, match="has not been bound"):
        require_room_epoch_store()


class _RunIds:
    """The runs collection: an async cursor of run ids, and the delete."""

    def __init__(self, count: int) -> None:
        self.docs = [{"run_id": f"run-{n}"} for n in range(count)]
        self.find_calls: list[tuple] = []
        self.delete_many = AsyncMock(return_value=SimpleNamespace(deleted_count=2))
        self.order: list[str] | None = None

    def find(self, query, projection=None):
        self.find_calls.append((query, projection))
        docs = self.docs

        async def cursor():
            for doc in docs:
                yield doc

        return cursor()


@pytest.mark.asyncio
async def test_epoch_scoped_cleanup_deletes_every_collection_at_exact_epoch():
    stores = [
        SimpleNamespace(delete_by_epoch=AsyncMock(return_value=1)) for _ in range(6)
    ]
    runs = _RunIds(2)
    order: list[str] = []
    leases = SimpleNamespace(
        delete_many=AsyncMock(
            side_effect=lambda query: (
                order.append("leases") or SimpleNamespace(deleted_count=2)
            )
        )
    )
    runs.delete_many.side_effect = lambda query: (
        order.append("runs") or (SimpleNamespace(deleted_count=2))
    )
    cleanup = EpochScopedOrchestratorCleanup(
        bindings=stores[0],
        calls=stores[1],
        observations=stores[2],
        conflicts=stores[3],
        runs=runs,
        run_events=stores[4],
        hitl_interactions=stores[5],
        recovery_leases=leases,
    )

    assert await cleanup.delete_by_epoch("room-1", 3) == 10
    for store in stores:
        store.delete_by_epoch.assert_awaited_once_with("room-1", 3)
    query = {"room_id": "room-1", "request.room_epoch": 3}
    assert runs.find_calls == [(query, {"_id": 0, "run_id": 1})]
    leases.delete_many.assert_awaited_once_with({"run_id": {"$in": ["run-0", "run-1"]}})
    runs.delete_many.assert_awaited_once_with(query)
    # The leases go first, so a retry still finds their Runs.
    assert order == ["leases", "runs"]


@pytest.mark.asyncio
async def test_epoch_scoped_cleanup_deletes_leases_in_bounded_batches():
    stores = [
        SimpleNamespace(delete_by_epoch=AsyncMock(return_value=0)) for _ in range(6)
    ]
    runs = _RunIds(1001)
    leases = SimpleNamespace(
        delete_many=AsyncMock(return_value=SimpleNamespace(deleted_count=0))
    )
    cleanup = EpochScopedOrchestratorCleanup(
        bindings=stores[0],
        calls=stores[1],
        observations=stores[2],
        conflicts=stores[3],
        runs=runs,
        run_events=stores[4],
        hitl_interactions=stores[5],
        recovery_leases=leases,
    )

    await cleanup.delete_by_epoch("room-1", 3)

    sizes = [
        len(call.args[0]["run_id"]["$in"])
        for call in leases.delete_many.await_args_list
    ]
    assert sizes == [500, 500, 1]
