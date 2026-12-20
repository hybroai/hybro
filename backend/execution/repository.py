"""``core_agent_calls``: one record per Agent call."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from common.protocols import MongoDAL
from common.utils.mongo_indexes import create_index
from common.utils.time import ensure_utc
from events import Change
from execution.models import AgentCall, CallOutcome

AGENT_CALLS_COLLECTION = "core_agent_calls"


def _call(document: dict[str, Any]) -> AgentCall:
    return AgentCall(
        call_id=document["call_id"],
        session_id=document["session_id"],
        step_id=document["step_id"],
        agent_id=document["agent_id"],
        agent_url=document["agent_url"],
        skill_id=document.get("skill_id"),
        message_id=document["message_id"],
        started_at=ensure_utc(document["started_at"]),
    )


class MongoAgentCallRepository:
    def __init__(self, mongo: MongoDAL) -> None:
        self._mongo = mongo

    async def ensure_indexes(self) -> None:
        collection = self._mongo.collection(AGENT_CALLS_COLLECTION)
        await create_index(
            collection,
            AGENT_CALLS_COLLECTION,
            [("call_id", 1)],
            name="core_agent_call_id_unique",
            unique=True,
            critical=True,
        )
        await create_index(
            collection,
            AGENT_CALLS_COLLECTION,
            [("session_id", 1), ("step_id", 1)],
            name="core_agent_call_step",
            critical=True,
        )
        await create_index(
            collection,
            AGENT_CALLS_COLLECTION,
            [("state", 1), ("call_id", 1)],
            name="core_agent_call_running",
            partialFilterExpression={"state": "running"},
            critical=True,
        )

    async def create(self, change: Change, call: AgentCall) -> None:
        await change.collection(AGENT_CALLS_COLLECTION).insert_one(
            {
                "call_id": call.call_id,
                "session_id": call.session_id,
                "step_id": call.step_id,
                "agent_id": call.agent_id,
                "agent_url": call.agent_url,
                "skill_id": call.skill_id,
                "mode": None,
                "message_id": call.message_id,
                "task_id": None,
                "context_id": None,
                "state": "running",
                "error": None,
                "started_at": call.started_at,
                "ended_at": None,
            }
        )

    async def end(self, change: Change, call_id: str, outcome: CallOutcome) -> None:
        """End a running call; ``Lost`` when it is no longer running."""
        await change.collection(AGENT_CALLS_COLLECTION).find_one_and_update(
            {"call_id": call_id, "state": "running"},
            {
                "$set": {
                    "state": outcome.state,
                    "mode": outcome.mode,
                    "task_id": outcome.task_id,
                    "context_id": outcome.context_id,
                    "error": outcome.error.to_doc() if outcome.error else None,
                    "ended_at": change.at,
                }
            },
            projection={"_id": 0, "call_id": 1},
        )

    async def delete(self, change: Change, session_id: str) -> None:
        """Delete the Session's calls."""
        await change.collection(AGENT_CALLS_COLLECTION).delete_many(
            {"session_id": session_id}
        )

    async def times(
        self, call_ids: list[str]
    ) -> dict[str, tuple[datetime | None, datetime | None]]:
        """Each call's ``started_at`` and ``ended_at``."""
        if not call_ids:
            return {}
        documents = await self._mongo.collection(AGENT_CALLS_COLLECTION).find(
            {"call_id": {"$in": call_ids}},
            projection={"_id": 0, "call_id": 1, "started_at": 1, "ended_at": 1},
            limit=len(call_ids),
        )
        return {
            d["call_id"]: (
                ensure_utc(d["started_at"]) if d.get("started_at") else None,
                ensure_utc(d["ended_at"]) if d.get("ended_at") else None,
            )
            for d in documents
        }

    async def unended(self, *, after: str, limit: int) -> list[AgentCall]:
        """Running calls after ``after`` in call id order, at most ``limit``."""
        documents = await self._mongo.collection(AGENT_CALLS_COLLECTION).find(
            {"state": "running", "call_id": {"$gt": after}},
            sort=[("call_id", 1)],
            limit=limit,
        )
        return [_call(document) for document in documents]


__all__ = ["AGENT_CALLS_COLLECTION", "MongoAgentCallRepository"]
