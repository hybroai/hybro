"""Process-global binding for the orchestrator room epoch store.

The epoch store is a Mongo repository injected at runtime startup. Keeping the
binding in ``execution.repository.orchestrator`` (rather than the production-unbound
``execution.orchestrator`` runtime) lets the runtime package stay free of
production composition concerns while still exposing a fail-fast dependency
for consumers that need the durable epoch store.
"""

from __future__ import annotations

from typing import Any

from .stores import MongoRoomEpochStore

_room_epoch_store: MongoRoomEpochStore | None = None


def bind_room_epoch_store(store: MongoRoomEpochStore) -> None:
    global _room_epoch_store

    _room_epoch_store = store


def reset_room_epoch_store() -> None:
    global _room_epoch_store

    _room_epoch_store = None


def require_room_epoch_store() -> MongoRoomEpochStore:
    if _room_epoch_store is None:
        raise RuntimeError("MongoRoomEpochStore has not been bound")
    return _room_epoch_store


# Run ids read per lease delete.
_LEASE_BATCH = 500


class EpochScopedOrchestratorCleanup:
    """Delete every orchestrator collection of one room at exact (conversation_id, epoch) scope.

    Room-state cleanup intentionally skips every orchestrator collection
    (``excluded_from_room_state_delete``) so a deletion can only remove the
    exact incarnation's data: bindings, calls, observations, conflicts and
    HITL interactions use their ``delete_by_epoch`` stores; Run events use the
    event store's epoch delete; the recovery leases of the epoch's Runs go
    before the Runs, which are deleted by ``request.room_epoch``, so a retry
    still finds the Runs of leases left behind. The epoch row itself is the
    tombstone/high-water mark and is never deleted here.
    """

    def __init__(
        self,
        *,
        bindings: Any,
        calls: Any,
        observations: Any,
        conflicts: Any,
        runs: Any,
        run_events: Any,
        hitl_interactions: Any,
        recovery_leases: Any,
    ) -> None:
        self._bindings = bindings
        self._calls = calls
        self._observations = observations
        self._conflicts = conflicts
        self._runs = runs
        self._run_events = run_events
        self._hitl_interactions = hitl_interactions
        self._recovery_leases = recovery_leases

    async def delete_by_epoch(self, conversation_id: str, room_epoch: int) -> int:
        deleted = 0
        for store in (
            self._bindings,
            self._calls,
            self._observations,
            self._conflicts,
            self._run_events,
            self._hitl_interactions,
        ):
            deleted += await store.delete_by_epoch(conversation_id, room_epoch)
        query = {"room_id": conversation_id, "request.room_epoch": room_epoch}
        deleted += await self._delete_leases(query)
        result = await self._runs.delete_many(query)
        deleted += int(getattr(result, "deleted_count", 0) or 0)
        return deleted

    async def _delete_leases(self, runs_query: dict[str, Any]) -> int:
        """Delete the recovery leases of the Runs ``runs_query`` matches, in
        bounded batches of Run ids."""
        deleted = 0
        batch: list[str] = []
        async for doc in self._runs.find(
            runs_query, projection={"_id": 0, "run_id": 1}
        ):
            run_id = doc.get("run_id")
            if isinstance(run_id, str):
                batch.append(run_id)
            if len(batch) == _LEASE_BATCH:
                deleted += await self._delete_lease_batch(batch)
                batch = []
        if batch:
            deleted += await self._delete_lease_batch(batch)
        return deleted

    async def _delete_lease_batch(self, run_ids: list[str]) -> int:
        result = await self._recovery_leases.delete_many({"run_id": {"$in": run_ids}})
        return int(getattr(result, "deleted_count", 0) or 0)
