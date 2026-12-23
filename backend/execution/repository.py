"""``core_agent_calls``: one record per Agent call."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from a2a_adapter.step_call import CallProgress
from common.protocols import MongoDAL
from common.utils.mongo_indexes import create_index
from common.utils.time import ensure_utc
from events import Change
from execution.models import AgentCall, CallOutcome

AGENT_CALLS_COLLECTION = "core_agent_calls"
UNENDED = ["running", "waiting"]
# How many waiting calls a Session's delete reads at a time.
DELETE_PAGE = 1000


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
        sent_at=ensure_utc(document["sent_at"]),
        task_id=document.get("task_id"),
        context_id=document.get("context_id"),
        used_seconds=document["used_seconds"],
        asked_message_id=document["asked_message_id"],
    )


def _reached(outcome: CallOutcome, state: str) -> dict[str, Any]:
    """The fields of a call in ``state``. What the outcome does not know keeps its
    stored value: a cancel knows no ids, and a call that resumed and then found
    no card has chosen no mode."""
    reached = {
        "mode": outcome.mode,
        "task_id": outcome.task_id,
        "context_id": outcome.context_id,
    }
    return {"state": state} | {k: v for k, v in reached.items() if v is not None}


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
                "asked_message_id": None,
                "used_seconds": 0,
                "state": "running",
                "error": None,
                "started_at": call.started_at,
                "sent_at": call.sent_at,
                "ended_at": None,
            }
        )

    async def keep_task(
        self, change: Change, call_id: str, progress: CallProgress
    ) -> None:
        """Store the task of a running call; ``Lost`` when it no longer runs."""
        reached = {
            "mode": progress.mode,
            "task_id": progress.task_id,
            "context_id": progress.context_id,
        }
        await self._move(change, call_id, ["running"], reached)

    async def pause(self, change: Change, call_id: str, outcome: CallOutcome) -> None:
        """Let a running call wait for its client; ``Lost`` when it no longer
        runs."""
        asked = _reached(outcome, "waiting") | {
            "asked_message_id": outcome.asked_message_id,
            "used_seconds": outcome.used_seconds,
        }
        await self._move(change, call_id, ["running"], asked)

    async def resume(self, change: Change, call_id: str) -> AgentCall:
        """Run a waiting call again; ``Lost`` when it no longer waits."""
        running = {"state": "running", "sent_at": change.at}
        return await self._move(change, call_id, ["waiting"], running)

    async def end(
        self, change: Change, call_id: str, outcome: CallOutcome
    ) -> AgentCall:
        """End a call; ``Lost`` when it has ended or is gone."""
        ended = _reached(outcome, outcome.state) | {
            "error": outcome.error.to_doc() if outcome.error else None,
            "ended_at": change.at,
        }
        return await self._move(change, call_id, UNENDED, ended)

    @staticmethod
    async def _move(
        change: Change, call_id: str, states: list[str], fields: dict[str, Any]
    ) -> AgentCall:
        document = await change.collection(AGENT_CALLS_COLLECTION).find_one_and_update(
            {"call_id": call_id, "state": {"$in": states}},
            {"$set": fields},
            projection={"_id": 0},
        )
        return _call(document)

    async def delete(self, change: Change, session_id: str) -> list[AgentCall]:
        """Delete the Session's calls; the ones that were waiting."""
        collection = change.collection(AGENT_CALLS_COLLECTION)
        waiting: list[AgentCall] = []
        while page := await collection.find(
            {"session_id": session_id, "state": "waiting"},
            projection={"_id": 0},
            limit=DELETE_PAGE,
        ):
            calls = [_call(document) for document in page]
            await collection.delete_many(
                {"call_id": {"$in": [call.call_id for call in calls]}}
            )
            waiting += calls
        await collection.delete_many({"session_id": session_id})
        return waiting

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
