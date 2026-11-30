"""Room ids that have an active canonical orchestrator Run."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from execution.orchestrator.persistence import (
    NON_TERMINAL_RUN_STATUSES,
    ORCHESTRATOR_RUNS_COLLECTION,
    TERMINAL_RUN_STATUSES,
)

if TYPE_CHECKING:
    from execution.repository.orchestrator.stores import AsyncMongoCollection

# A Run that ended longer ago than this is no longer settling: one that never
# settles must not hold a closed Session's streams open. Its Step stays
# readable through GET.
SETTLING_WINDOW = timedelta(minutes=2)


def settling_runs_filter(conversation_id: str, *, now: datetime) -> dict[str, Any]:
    """Runs of the room that ended recently with ``run_settled`` not yet in
    its log. A ``blocked`` projection is left out: it does not settle by
    itself."""
    return {
        "room_id": conversation_id,
        "status": {"$in": list(TERMINAL_RUN_STATUSES)},
        "projection_state": "pending",
        "updated_at": {"$gte": now - SETTLING_WINDOW},
    }


async def has_settling_run(
    collection: AsyncMongoCollection, conversation_id: str, *, now: datetime
) -> bool:
    """Whether the room has a settling Run, read through the run store's
    collection boundary (its ``find_one`` takes only a query)."""
    document = await collection.find_one(settling_runs_filter(conversation_id, now=now))
    return document is not None


class CanonicalActiveRunRoomReader:
    """Reads ``orchestrator_runs`` for non-terminal Runs of every profile.

    Lookup errors propagate so callers that gate on this answer fail closed.
    """

    def __init__(self, mongo) -> None:
        self._runs = mongo.collection(ORCHESTRATOR_RUNS_COLLECTION)

    async def get_room_ids_with_non_terminal_runs(self) -> list[str]:
        ids = await self._runs.distinct(
            "room_id",
            {"status": {"$in": list(NON_TERMINAL_RUN_STATUSES)}},
        )
        return [str(conversation_id) for conversation_id in ids if conversation_id]
