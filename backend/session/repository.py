"""``core_sessions`` and ``core_steps``; every write is part of a commit."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from common.protocols import MongoDAL
from common.utils.mongo_indexes import create_index
from events import Change, Lost
from session.models import (
    OpenStep,
    SessionFilter,
    SessionRecord,
    StepRecord,
    StepState,
    StepSummary,
)

SESSIONS_COLLECTION = "core_sessions"
STEPS_COLLECTION = "core_steps"
_ALL = SessionFilter()
# A Step's fields that a Session's state and agents read.
SUMMARY_PROJECTION = {
    "_id": 0,
    "session_id": 1,
    "step_id": 1,
    "agent_id": 1,
    "agent_name": 1,
    "state": 1,
    "error.code": 1,
    "rule_id": 1,
}


def _query(where: SessionFilter) -> dict[str, Any]:
    query: dict[str, Any] = {}
    if where.client_ids is not None:
        query["client_id"] = {"$in": where.client_ids}
    if where.session_ids is not None:
        query["session_id"] = {"$in": list(where.session_ids)}
    if where.active_since is not None:
        query["last_activity_at"] = {"$gte": where.active_since}
    return query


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
        self,
        where: SessionFilter,
        *,
        limit: int,
        before: tuple[datetime, str] | None = None,
    ) -> list[SessionRecord]:
        """The ``limit`` Sessions of latest activity, newest first; with ``before``,
        a time and a Session's id, only those the order puts after that point."""
        query = _query(where)
        if before is not None:
            at, session_id = before
            query["last_activity_at"] = query.get("last_activity_at", {}) | {"$lte": at}
            query["$or"] = [
                {"last_activity_at": {"$lt": at}},
                {"session_id": {"$gt": session_id}},
            ]
        documents = await self._mongo.collection(SESSIONS_COLLECTION).find(
            query,
            sort=[("last_activity_at", -1), ("session_id", 1)],
            limit=limit,
        )
        return [SessionRecord.from_doc(document) for document in documents]

    async def oldest(
        self,
        where: SessionFilter,
        *,
        limit: int,
        after: tuple[datetime, str] | None = None,
    ) -> list[SessionRecord]:
        """``newest`` from its other end: the ``limit`` Sessions of earliest activity,
        oldest first; with ``after``, only those this order puts after that point."""
        query = _query(where)
        if after is not None:
            at, session_id = after
            query["last_activity_at"] = {"$gte": at}
            query["$or"] = [
                {"last_activity_at": {"$gt": at}},
                {"session_id": {"$lt": session_id}},
            ]
        documents = await self._mongo.collection(SESSIONS_COLLECTION).find(
            query,
            sort=[("last_activity_at", 1), ("session_id", -1)],
            limit=limit,
        )
        return [SessionRecord.from_doc(document) for document in documents]

    async def by_ids(
        self, session_ids: list[str], where: SessionFilter = _ALL
    ) -> list[SessionRecord]:
        """These Sessions, in the order given, without the ones that do not fit."""
        if where.session_ids is not None:
            session_ids = [given for given in session_ids if given in where.session_ids]
        if not session_ids:
            return []
        query = _query(where) | {"session_id": {"$in": session_ids}}
        documents = await self._mongo.collection(SESSIONS_COLLECTION).find(
            query, limit=len(session_ids)
        )
        found = {document["session_id"]: document for document in documents}
        return [
            SessionRecord.from_doc(found[session_id])
            for session_id in session_ids
            if session_id in found
        ]

    async def count(self, where: SessionFilter) -> int:
        return await self._mongo.collection(SESSIONS_COLLECTION).count(_query(where))


class MongoStepRepository:
    def __init__(self, mongo: MongoDAL) -> None:
        self._mongo = mongo

    async def ensure_indexes(self) -> None:
        collection = self._mongo.collection(STEPS_COLLECTION)
        for keys, name, unique in (
            ([("client_id", 1), ("step_id", 1)], "core_step_client_request", True),
            ([("session_id", 1), ("step_id", 1)], "core_step_session_step", True),
            ([("session_id", 1), ("seq", 1)], "core_step_session_seq", False),
            # The filters of the owner's list. Neither field ever changes.
            ([("agent_id", 1), ("session_id", 1)], "core_step_agent_session", False),
            ([("rule_id", 1), ("session_id", 1)], "core_step_rule_session", False),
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
        step: OpenStep,
        *,
        state: StepState,
        result: str | None,
        reply_files: list[dict[str, Any]],
        error: dict[str, Any] | None,
        at: datetime,
    ) -> StepRecord:
        """End a Step; ``Lost`` when it is no longer as ``step`` read it."""
        ended = {
            "state": state,
            "result": result,
            "reply_files": reply_files,
            "error": error,
            "finished_at": at,
        }
        current = {
            "session_id": session_id,
            "step_id": step.step_id,
            "state": step.state,
            "call_id": step.call_id,
        }
        return await self._move(change, current, ended)

    async def start(
        self, change: Change, session_id: str, step_id: str, *, call_id: str
    ) -> StepRecord:
        """Run a waiting Step's call: its first, or the one whose agent asked;
        ``Lost`` when it no longer waits."""
        return await self._move(
            change,
            {
                "session_id": session_id,
                "step_id": step_id,
                "state": {"$in": ["waiting_on_owner", "waiting_on_client"]},
                "call_id": {"$in": [None, call_id]},
            },
            {"state": "running", "call_id": call_id},
        )

    async def pause(
        self, change: Change, session_id: str, step_id: str, *, call_id: str
    ) -> StepRecord:
        """Let a Step that runs this call wait for its client; ``Lost`` when it no
        longer runs it."""
        return await self._move(
            change,
            {
                "session_id": session_id,
                "step_id": step_id,
                "state": "running",
                "call_id": call_id,
            },
            {"state": "waiting_on_client"},
        )

    @staticmethod
    async def _move(
        change: Change, query: dict[str, Any], fields: dict[str, Any]
    ) -> StepRecord:
        document = await change.collection(STEPS_COLLECTION).find_one_and_update(
            query, {"$set": fields}, projection={"_id": 0}
        )
        return StepRecord.from_doc(document)

    async def unended(
        self, change: Change, session_id: str, *, step_id: str | None = None
    ) -> list[OpenStep]:
        """Every Step that has not ended, in creation order. ``step_id`` reads only
        that Step."""
        query: dict[str, Any] = {
            "session_id": session_id,
            "state": {"$in": ["waiting_on_owner", "waiting_on_client", "running"]},
        }
        if step_id is not None:
            query["step_id"] = step_id
        documents = await change.collection(STEPS_COLLECTION).find(
            query,
            projection={"_id": 0, "step_id": 1, "call_id": 1, "state": 1},
            sort=[("seq", 1)],
        )
        return [OpenStep(**document) for document in documents]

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

    async def session_ids(
        self, *, agent_ids: list[str] | None, rule_id: str | None
    ) -> frozenset[str] | None:
        """The Sessions with a Step of one of these agents and a Step that this rule
        asked about or denied, maybe not the same Step; None when neither is given."""
        queries: list[dict[str, Any]] = []
        if agent_ids is not None:
            queries.append({"agent_id": {"$in": agent_ids}})
        if rule_id is not None:
            queries.append({"rule_id": rule_id})
        if not queries:
            return None
        collection = self._mongo.collection(STEPS_COLLECTION)
        found = [await collection.distinct("session_id", query) for query in queries]
        return frozenset(found[0]).intersection(*found[1:])

    async def summaries(
        self, session_ids: Sequence[str]
    ) -> dict[str, list[StepSummary]]:
        """Every Step of each of these Sessions, in creation order, without the
        prompt and the reply."""
        documents = await self._mongo.collection(STEPS_COLLECTION).find(
            {"session_id": {"$in": list(session_ids)}},
            projection=SUMMARY_PROJECTION,
            sort=[("session_id", 1), ("seq", 1)],
        )
        found: dict[str, list[StepSummary]] = {given: [] for given in session_ids}
        for document in documents:
            found[document["session_id"]].append(StepSummary.from_doc(document))
        return found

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
