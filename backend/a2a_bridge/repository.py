from __future__ import annotations

from datetime import datetime
from typing import Any

from pymongo import ReturnDocument

from a2a_bridge.models import STATE_SUBMITTED, STATE_WORKING
from common.protocols import MongoDAL
from common.utils.time import utcnow

CONTEXTS_COLLECTION = "a2a_bridge_contexts"
TASKS_COLLECTION = "a2a_bridge_tasks"

_CLAIM_CANDIDATES = 50


class A2ABridgeRepository:
    """Durable context map and FIFO task queue for the A2A bridge."""

    def __init__(self, mongo: MongoDAL) -> None:
        self._contexts = mongo.collection(CONTEXTS_COLLECTION)
        self._tasks = mongo.collection(TASKS_COLLECTION)

    async def ensure_indexes(self) -> None:
        await self._contexts.create_index(
            [("context_id", 1)], unique=True, name="unique_context_id"
        )
        await self._tasks.create_index(
            [("task_id", 1)], unique=True, name="unique_task_id"
        )
        await self._tasks.create_index(
            [("context_id", 1), ("seq", 1)], name="context_seq"
        )
        await self._tasks.create_index([("state", 1)], name="task_state")

    async def get_context(self, context_id: str) -> dict[str, Any] | None:
        return await self._contexts.find_one({"context_id": context_id})

    async def create_context(
        self,
        context_id: str,
        *,
        agent_id: str,
        harness_id: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        at = now or utcnow()
        created = await self._contexts.find_one_and_update(
            {"context_id": context_id},
            {
                "$setOnInsert": {
                    "context_id": context_id,
                    "agent_id": agent_id,
                    "harness_id": harness_id,
                    "last_response_id": None,
                    "next_seq": 0,
                    "created_at": at,
                    "updated_at": at,
                }
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        if created is not None:
            return created
        existing = await self.get_context(context_id)
        if existing is None:
            raise RuntimeError("A2A bridge context could not be created")
        return existing

    async def bump_seq(self, context_id: str) -> int:
        updated = await self._contexts.find_one_and_update(
            {"context_id": context_id},
            {"$inc": {"next_seq": 1}},
            return_document=ReturnDocument.AFTER,
        )
        if updated is None:
            raise RuntimeError("A2A bridge context is missing")
        return int(updated.get("next_seq") or 0)

    async def set_context_response(
        self,
        context_id: str,
        response_id: str,
        now: datetime | None = None,
    ) -> None:
        await self._contexts.update_one(
            {"context_id": context_id},
            {
                "$set": {
                    "last_response_id": response_id,
                    "updated_at": now or utcnow(),
                }
            },
        )

    async def create_task(self, document: dict[str, Any]) -> None:
        await self._tasks.insert_one(dict(document))

    async def get_task(self, task_id: str) -> dict[str, Any] | None:
        return await self._tasks.find_one({"task_id": task_id})

    async def update_task(self, task_id: str, updates: dict[str, Any]) -> bool:
        return await self._tasks.update_one(
            {"task_id": task_id},
            {"$set": dict(updates)},
        )

    async def list_working_tasks(self) -> list[dict[str, Any]]:
        return await self._tasks.find({"state": STATE_WORKING})

    async def claim_next_submitted(
        self, now: datetime | None = None
    ) -> dict[str, Any] | None:
        at = now or utcnow()
        blocked_rows = await self._tasks.find(
            {"state": STATE_WORKING},
            projection={"context_id": 1},
        )
        blocked = {
            row.get("context_id")
            for row in blocked_rows
            if isinstance(row.get("context_id"), str)
        }
        query: dict[str, Any] = {
            "state": STATE_SUBMITTED,
            "$or": [
                {"not_before": {"$exists": False}},
                {"not_before": None},
                {"not_before": {"$lte": at}},
            ],
        }
        # The blocked contexts are excluded by the query, not after the limit:
        # otherwise a full page of tasks waiting on busy contexts hides every
        # claimable task behind it.
        if blocked:
            query["context_id"] = {"$nin": sorted(blocked)}
        candidates = await self._tasks.find(
            query,
            sort=[("created_at", 1)],
            limit=_CLAIM_CANDIDATES,
        )
        for candidate in candidates:
            task_id = candidate.get("task_id")
            if not isinstance(task_id, str):
                continue
            claimed = await self._tasks.update_one(
                {"task_id": task_id, "state": STATE_SUBMITTED},
                {"$set": {"state": STATE_WORKING, "updated_at": at}},
            )
            if claimed:
                return await self.get_task(task_id)
        return None
