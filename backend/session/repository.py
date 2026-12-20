"""``core_sessions`` and ``core_steps``; every write is part of a commit."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from common.protocols import MongoDAL
from common.utils.mongo_indexes import create_index
from events import Change, Lost
from session.models import SessionRecord, StepRecord, StepSummary

SESSIONS_COLLECTION = "core_sessions"
STEPS_COLLECTION = "core_steps"
# A Step's fields that a Session's state and agents read.
SUMMARY_PROJECTION = {
    "_id": 0,
    "agent_id": 1,
    "agent_name": 1,
    "state": 1,
    "error.code": 1,
    "seq": 1,
}


class MongoSessionRepository:
    def __init__(self, mongo: MongoDAL) -> None:
        self._mongo = mongo

    async def ensure_indexes(self) -> None:
        collection = self._mongo.collection(SESSIONS_COLLECTION)
        for keys, name, extra in (
            ([("session_id", 1)], "core_session_id_unique", {"unique": True}),
            (
                [("client_id", 1), ("open_request_id", 1)],
                "core_session_open_request_unique",
                {
                    "unique": True,
                    "partialFilterExpression": {"open_request_id": {"$exists": True}},
                },
            ),
            # The owner list's sort, its tie-break included.
            (
                [("last_activity_at", -1), ("session_id", 1)],
                "core_session_activity",
                {},
            ),
            (
                [("client_id", 1), ("last_activity_at", -1), ("session_id", 1)],
                "core_session_client_activity",
                {},
            ),
        ):
            await create_index(
                collection, SESSIONS_COLLECTION, keys, name=name, critical=True, **extra
            )

    async def create(self, change: Change, record: SessionRecord) -> None:
        await change.collection(SESSIONS_COLLECTION).insert_one(record.to_doc())

    async def touch(
        self,
        change: Change,
        session_id: str,
        *,
        at: datetime,
        require_open: bool = False,
        title: str | None = None,
    ) -> SessionRecord:
        """Raise ``last_activity_at`` to ``at``; ``Lost`` when the Session is
        gone, or closed with ``require_open``. ``title`` is set only on a
        Session without one."""
        collection = change.collection(SESSIONS_COLLECTION)
        query: dict[str, Any] = {"session_id": session_id}
        if require_open:
            query["status"] = "open"
        update: dict[str, Any] = {"$max": {"last_activity_at": at}}
        if title is not None:
            current = await collection.find_one(query, projection={"title": 1})
            if current is not None and current.get("title") is None:
                update["$set"] = {"title": title}
        document = await collection.find_one_and_update(
            query, update, projection={"_id": 0}
        )
        return SessionRecord.from_doc(document)

    async def close(
        self, change: Change, session_id: str, *, at: datetime
    ) -> SessionRecord:
        """Close an open Session; ``Lost`` when it is closed or gone."""
        document = await change.collection(SESSIONS_COLLECTION).find_one_and_update(
            {"session_id": session_id, "status": "open"},
            {
                "$set": {"status": "closed", "closed_at": at},
                "$max": {"last_activity_at": at},
            },
            projection={"_id": 0},
        )
        return SessionRecord.from_doc(document)

    async def delete(self, change: Change, session_id: str) -> None:
        """Delete the Session's record; ``Lost`` when it is gone."""
        deleted = await change.collection(SESSIONS_COLLECTION).delete_many(
            {"session_id": session_id}
        )
        if not deleted:
            raise Lost

    async def get(self, session_id: str) -> SessionRecord | None:
        document = await self._mongo.collection(SESSIONS_COLLECTION).find_one(
            {"session_id": session_id}
        )
        return SessionRecord.from_doc(document) if document else None

    async def get_opened(
        self, client_id: str, open_request_id: str
    ) -> SessionRecord | None:
        document = await self._mongo.collection(SESSIONS_COLLECTION).find_one(
            {"client_id": client_id, "open_request_id": open_request_id}
        )
        return SessionRecord.from_doc(document) if document else None

    async def newest(
        self, *, limit: int, client_ids: list[str] | None
    ) -> list[SessionRecord]:
        """The ``limit`` Sessions of latest activity, newest first."""
        query: dict[str, Any] = {}
        if client_ids is not None:
            query["client_id"] = {"$in": client_ids}
        documents = await self._mongo.collection(SESSIONS_COLLECTION).find(
            query,
            sort=[("last_activity_at", -1), ("session_id", 1)],
            limit=limit,
        )
        return [SessionRecord.from_doc(document) for document in documents]


class MongoStepRepository:
    def __init__(self, mongo: MongoDAL) -> None:
        self._mongo = mongo

    async def ensure_indexes(self) -> None:
        collection = self._mongo.collection(STEPS_COLLECTION)
        for keys, name, unique in (
            ([("client_id", 1), ("step_id", 1)], "core_step_client_request", True),
            ([("session_id", 1), ("step_id", 1)], "core_step_session_step", True),
            ([("session_id", 1), ("seq", 1)], "core_step_session_seq", False),
        ):
            await create_index(
                collection,
                STEPS_COLLECTION,
                keys,
                name=name,
                unique=unique,
                critical=True,
            )

    async def create(self, change: Change, step: StepRecord) -> None:
        await change.collection(STEPS_COLLECTION).insert_one(step.to_doc())

    async def end(
        self,
        change: Change,
        session_id: str,
        step_id: str,
        *,
        state: str,
        result: str | None,
        error: dict[str, Any] | None,
        at: datetime,
    ) -> StepRecord:
        """End a running Step; ``Lost`` when it is no longer running."""
        document = await change.collection(STEPS_COLLECTION).find_one_and_update(
            {"session_id": session_id, "step_id": step_id, "state": "running"},
            {
                "$set": {
                    "state": state,
                    "result": result,
                    "error": error,
                    "finished_at": at,
                }
            },
            projection={"_id": 0},
        )
        return StepRecord.from_doc(document)

    async def running(self, change: Change, session_id: str) -> list[tuple[str, str]]:
        """The step id and call id of every running Step, in creation order."""
        documents = await change.collection(STEPS_COLLECTION).find(
            {"session_id": session_id, "state": "running"},
            projection={"_id": 0, "step_id": 1, "call_id": 1},
            sort=[("seq", 1)],
        )
        return [(document["step_id"], document["call_id"]) for document in documents]

    async def delete(self, change: Change, session_id: str) -> None:
        """Delete the Session's Steps."""
        await change.collection(STEPS_COLLECTION).delete_many(
            {"session_id": session_id}
        )

    async def get(self, session_id: str, step_id: str) -> StepRecord | None:
        document = await self._mongo.collection(STEPS_COLLECTION).find_one(
            {"session_id": session_id, "step_id": step_id}
        )
        return StepRecord.from_doc(document) if document else None

    async def get_for_client(self, client_id: str, step_id: str) -> StepRecord | None:
        document = await self._mongo.collection(STEPS_COLLECTION).find_one(
            {"client_id": client_id, "step_id": step_id}
        )
        return StepRecord.from_doc(document) if document else None

    async def page(
        self, session_id: str, *, after_seq: int, limit: int
    ) -> list[StepRecord]:
        """Steps created after ``after_seq``, in creation order."""
        documents = await self._mongo.collection(STEPS_COLLECTION).find(
            {"session_id": session_id, "seq": {"$gt": after_seq}},
            sort=[("seq", 1)],
            limit=limit,
        )
        return [StepRecord.from_doc(document) for document in documents]

    async def summaries(
        self, session_id: str, *, after_seq: int, limit: int
    ) -> list[StepSummary]:
        """``page`` without the prompt and the reply."""
        documents = await self._mongo.collection(STEPS_COLLECTION).find(
            {"session_id": session_id, "seq": {"$gt": after_seq}},
            projection=SUMMARY_PROJECTION,
            sort=[("seq", 1)],
            limit=limit,
        )
        return [StepSummary.from_doc(document) for document in documents]

    async def newest(self, session_id: str, *, limit: int) -> list[StepRecord]:
        """The ``limit`` newest Steps, oldest first."""
        documents = await self._mongo.collection(STEPS_COLLECTION).find(
            {"session_id": session_id}, sort=[("seq", -1)], limit=limit
        )
        return [StepRecord.from_doc(document) for document in reversed(documents)]

    async def count(self, session_id: str) -> int:
        return await self._mongo.collection(STEPS_COLLECTION).count(
            {"session_id": session_id}
        )


__all__ = [
    "SESSIONS_COLLECTION",
    "STEPS_COLLECTION",
    "MongoSessionRepository",
    "MongoStepRepository",
]
