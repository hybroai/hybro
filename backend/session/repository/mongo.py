"""Mongo persistence for sessions (``sessions``) and their steps
(``session_steps``)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from client.protocols import NO_TOKEN_CLIENT_ID
from common.observability import events as E
from common.protocols import MongoDAL
from common.utils.logger import get_logger
from common.utils.time import utcnow
from session.models import (
    HoldState,
    RecordedStep,
    SessionRecord,
    SessionStepRecord,
    StepHold,
)

logger = get_logger(__name__)

_PROJECTION = {"_id": 0}
# Oldest first; steps recorded in the same millisecond keep their insert order.
_STEP_ORDER = [("sent_at", 1), ("_id", 1)]

SESSION_INDEXES: tuple[dict[str, Any], ...] = (
    {"keys": [("session_id", 1)], "name": "session_id_unique", "unique": True},
    {
        # One session per owner, client and creation request; retries of a
        # first send load the reserved record instead of opening a second
        # session, and another client's request id never matches. A session
        # stored under the old field name source_id has no client_id and stays
        # outside.
        "keys": [("owner_user_id", 1), ("client_id", 1), ("creation_request_id", 1)],
        "name": "session_client_creation_request",
        "unique": True,
        "partialFilterExpression": {
            "creation_request_id": {"$type": "string"},
            "client_id": {"$type": "string"},
        },
    },
    {
        "keys": [("owner_user_id", 1), ("status", 1), ("last_activity_at", -1)],
        "name": "session_owner_status_activity",
    },
    {
        # The owner's list by client, most recently active first.
        "keys": [("owner_user_id", 1), ("client_id", 1), ("last_activity_at", -1)],
        "name": "session_owner_client_activity",
    },
    {
        # The close sweep reads the closes still pending, oldest first.
        "keys": [("close_pending_at", 1)],
        "name": "session_close_pending",
        "partialFilterExpression": {"close_pending_at": {"$type": "date"}},
    },
    # The sweep reads the deletes still pending, oldest first.
    {
        "keys": [("deleting_at", 1)],
        "name": "session_delete_pending",
        "partialFilterExpression": {"deleting_at": {"$type": "date"}},
    },
)

SESSION_STEP_INDEXES: tuple[dict[str, Any], ...] = (
    # A step's id is the client's request id, unique within its session; a
    # retry or a concurrent send of the same request finds the stored step.
    {
        "keys": [("session_id", 1), ("step_id", 1)],
        "name": "session_step_unique",
        "unique": True,
    },
    # Steps read oldest first; ``_id`` keeps steps of the same millisecond in
    # insert order, and the index serves that sort.
    {
        "keys": [("session_id", 1), ("sent_at", 1), ("_id", 1)],
        "name": "session_step_order",
    },
    # The few Steps that wait for the owner or whose Run is not confirmed:
    # read by Session, and by message for the unstarted sweep.
    {
        "keys": [("session_id", 1)],
        "name": "session_step_open_hold",
        "partialFilterExpression": {"hold.open": True},
    },
    {
        "keys": [("user_message_id", 1)],
        "name": "session_step_open_hold_message",
        "partialFilterExpression": {"hold.open": True},
    },
    {
        # The sweep reads the holds with work due, oldest first.
        "keys": [("hold.pending_at", 1)],
        "name": "session_step_hold_pending",
        "partialFilterExpression": {"hold.pending_at": {"$type": "date"}},
    },
)
# A hold that is not finished: open, or with work due.
_UNFINISHED_HOLD = (
    {"hold.open": True},
    {"hold.pending_at": {"$type": "date"}},
)

# The record of the one-time copy of ``requests[]`` into ``session_steps``.
STEP_COPY_MARKER_COLLECTION = "migration_markers"
STEP_COPY_MARKER_ID = "session_steps_copy"
STEP_COPY_VERSION = 1
# The record fields the steps replace; the copy removes them.
_REQUEST_FIELDS = (
    "requests",
    "last_client_request_id",
    "last_user_message_id",
    "last_accepted_agent_id",
    "last_send_event_seq",
)
_COPY_PAGE = 100
_STEP_PAGE = 200


# Unique per owner only, from before clients; it would refuse client B a request
# id that client A already used. The second keyed on ``source_id``, the field's
# name before the rename to ``client_id``.
_OBSOLETE_INDEXES = ("session_creation_request", "session_source_creation_request")


def _create_options(index: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in index.items() if key != "keys"}


def _hold_document(hold: StepHold) -> dict[str, Any]:
    document = hold.model_dump()
    if hold.pending_at is None:
        # Absent, not null, so the marker's index holds only work that is due.
        del document["pending_at"]
    return document


def _step_document(step: SessionStepRecord) -> dict[str, Any]:
    document = step.model_dump()
    if step.hold is None:
        del document["hold"]
    else:
        document["hold"] = _hold_document(step.hold)
    return document


def _client_clause(client_ids: list[str] | None) -> dict[str, Any]:
    """The sessions of these clients; none given, every session.

    A session from before clients has a null or missing ``client_id`` and
    counts as "No token"; ``None`` in ``$in`` matches both.
    """
    if client_ids is None:
        return {}
    values: list[str | None] = list(client_ids)
    if NO_TOKEN_CLIENT_ID in client_ids:
        values.append(None)
    return {"client_id": {"$in": values}}


class MongoSessionRepository:
    def __init__(
        self,
        mongo: MongoDAL,
        collection_name: str = "sessions",
        steps_collection_name: str = "session_steps",
    ) -> None:
        self._sessions = mongo.collection(collection_name)
        self._steps = mongo.collection(steps_collection_name)
        self._markers = mongo.collection(STEP_COPY_MARKER_COLLECTION)

    async def ensure_indexes(self) -> None:
        existing = await self._sessions.index_information()
        for name in _OBSOLETE_INDEXES:
            if name in existing:
                await self._sessions.drop_index(name)
        for index in SESSION_INDEXES:
            await self._sessions.create_index(index["keys"], **_create_options(index))
        for index in SESSION_STEP_INDEXES:
            await self._steps.create_index(index["keys"], **_create_options(index))

    async def reserve(self, record: SessionRecord) -> SessionRecord:
        try:
            await self._sessions.insert_one(record.model_dump())
        except DuplicateKeyError:
            existing = await self._sessions.find_one(
                {
                    "owner_user_id": record.owner_user_id,
                    "client_id": record.client_id,
                    "creation_request_id": record.creation_request_id,
                },
                projection=_PROJECTION,
            )
            if existing is None:
                raise
            return SessionRecord.model_validate(existing)
        return record

    async def get(self, session_id: str) -> SessionRecord | None:
        doc = await self._sessions.find_one(
            {"session_id": session_id}, projection=_PROJECTION
        )
        return SessionRecord.model_validate(doc) if doc is not None else None

    async def set_conversation_if_unset(
        self, session_id: str, conversation_id: str
    ) -> SessionRecord | None:
        # A deleting session gets no container: the delete may have read it
        # without one already.
        doc = await self._update(
            {"session_id": session_id, "conversation_id": None, "deleting_at": None},
            {"conversation_id": conversation_id},
        )
        if doc is not None:
            return doc
        return await self.get(session_id)

    async def set_title_if_unset(
        self, session_id: str, title: str
    ) -> SessionRecord | None:
        """Name a session that has no title yet; None if it is gone."""
        doc = await self._update(
            {"session_id": session_id, "title": None}, {"title": title}
        )
        if doc is not None:
            return doc
        return await self.get(session_id)

    async def record_step(self, step: SessionStepRecord) -> RecordedStep:
        """Record a step once; a later write of the same step changes nothing.

        Concurrent sends of one request both reach here; the unique index lets
        one insert, and ``created`` tells the caller which one did. The
        session's activity moves to the stored step's time, never back, on
        every write, so a write that stored the step but failed before moving
        the session is repaired by the next write of the same step.
        """
        try:
            created = await self._steps.update_one(
                {"session_id": step.session_id, "step_id": step.step_id},
                {"$setOnInsert": _step_document(step)},
                upsert=True,
            )
        except DuplicateKeyError:
            created = False
        stored = step
        if not created:
            found = await self.step(step.session_id, step.step_id)
            if found is None:
                raise RuntimeError("The session step was not stored")
            stored = found
        doc = await self._sessions.find_one_and_update(
            {"session_id": step.session_id},
            {"$max": {"last_activity_at": stored.sent_at}},
            projection=_PROJECTION,
            return_document=ReturnDocument.AFTER,
        )
        return RecordedStep(
            session=SessionRecord.model_validate(doc) if doc is not None else None,
            step=stored,
            created=bool(created),
        )

    async def step(self, session_id: str, step_id: str) -> SessionStepRecord | None:
        doc = await self._steps.find_one(
            {"session_id": session_id, "step_id": step_id}, projection=_PROJECTION
        )
        return SessionStepRecord.model_validate(doc) if doc is not None else None

    async def steps(self, session_id: str) -> list[SessionStepRecord]:
        """Every step of the session, oldest first, read in bounded pages."""
        return await self._read_steps({"session_id": session_id})

    async def newest_steps(
        self, session_id: str, limit: int
    ) -> list[SessionStepRecord]:
        """The session's newest ``limit`` steps, oldest first: one read of the
        step order index backwards."""
        docs = await self._steps.find(
            {"session_id": session_id},
            sort=[(key, -1) for key, _direction in _STEP_ORDER],
            limit=limit,
        )
        return [SessionStepRecord.model_validate(doc) for doc in reversed(docs)]

    async def steps_since(
        self, session_id: str, step_id: str
    ) -> list[SessionStepRecord] | None:
        """The step ``step_id`` and every later one, oldest first, read in
        bounded pages; None when the session has no such step."""
        anchor = await self._steps.find_one(
            {"session_id": session_id, "step_id": step_id},
            projection={"_id": 1, "sent_at": 1},
        )
        if anchor is None:
            return None
        return await self._read_steps(
            {
                "session_id": session_id,
                "$or": [
                    {"sent_at": {"$gt": anchor["sent_at"]}},
                    {"sent_at": anchor["sent_at"], "_id": {"$gte": anchor["_id"]}},
                ],
            }
        )

    async def count_steps(self, session_id: str) -> int:
        return await self._steps.count({"session_id": session_id})

    async def active_steps(
        self,
        session_id: str,
        *,
        user_message_ids: list[str],
        sent_since: datetime,
    ) -> list[SessionStepRecord]:
        """The steps that may be active, oldest first.

        A step is read when its message triggers one of the given Runs, when
        it was sent at or after ``sent_since`` (the start grace), or while its
        hold is open, so the read is bounded by the active Runs, the grace
        window and the waiting steps.
        """
        return await self._read_steps(
            {
                "session_id": session_id,
                "$or": [
                    {"user_message_id": {"$in": user_message_ids}},
                    {"sent_at": {"$gte": sent_since}},
                    {"hold.open": True},
                ],
            }
        )

    async def add_hold(
        self, step: SessionStepRecord, hold: StepHold
    ) -> SessionStepRecord | None:
        """Hold a stored step; None when it has a hold, its client canceled
        it, or it is gone. The hold's question and Run go by the message of
        ``step``, the one its send created."""
        return await self._update_step(
            {
                "session_id": step.session_id,
                "step_id": step.step_id,
                "hold": None,
                "client_canceled_at": None,
            },
            {
                "$set": {
                    "hold": _hold_document(hold),
                    "user_message_id": step.user_message_id,
                }
            },
        )

    async def move_hold(
        self,
        session_id: str,
        step_id: str,
        expected: HoldState,
        state: HoldState,
        *,
        at: datetime,
        answer: Literal["approve", "reject"] | None = None,
        reason: str | None = None,
        client_canceled_at: datetime | None = None,
    ) -> SessionStepRecord | None:
        """Move a hold from the state the caller read; None when another
        caller moved it first. The move sets the marker."""
        fields: dict[str, Any] = {
            "hold.state": state,
            "hold.open": state in ("waiting", "approved"),
            "hold.pending_at": at,
            "hold.changed_at": at,
        }
        if answer is not None:
            fields["hold.answer"] = answer
        if reason is not None:
            fields["hold.reason"] = reason
        if client_canceled_at is not None:
            fields["client_canceled_at"] = client_canceled_at
        return await self._update_step(
            {"session_id": session_id, "step_id": step_id, "hold.state": expected},
            {"$set": fields},
        )

    async def request_hold_cancel(
        self, session_id: str, step_id: str, at: datetime
    ) -> SessionStepRecord | None:
        """Record once that the client asked to cancel an approved Step whose
        hold is open; a later ask keeps the first time, and any other hold is
        not touched. Returns the Step as it stands, None when not stored."""
        await self._steps.update_one(
            {
                "session_id": session_id,
                "step_id": step_id,
                "hold.state": "approved",
                "hold.open": True,
                "hold.cancel_requested_at": None,
            },
            {"$set": {"hold.cancel_requested_at": at}},
        )
        return await self.step(session_id, step_id)

    async def clear_hold_pending(self, step: SessionStepRecord, *, open: bool) -> bool:
        """Say that no work is due on the hold ``step`` was read with.

        Only that state and that marker are cleared: one another caller set
        in between stays for the sweep. Returns whether none is due.
        """
        assert step.hold is not None
        cleared = await self._update_step(
            {
                "session_id": step.session_id,
                "step_id": step.step_id,
                "hold.state": step.hold.state,
                "hold.pending_at": step.hold.pending_at,
            },
            {"$set": {"hold.open": open}, "$unset": {"hold.pending_at": ""}},
        )
        return cleared is not None

    async def mark_hold_pending(
        self,
        session_id: str,
        step_id: str,
        *,
        at: datetime,
        expected: datetime | None = None,
    ) -> None:
        """Mark work due on a hold from ``at``; with ``expected``, only while
        its marker is the one the caller read."""
        query: dict[str, Any] = {
            "session_id": session_id,
            "step_id": step_id,
            "hold.state": {"$exists": True},
        }
        if expected is not None:
            query["hold.pending_at"] = expected
        await self._steps.update_one(query, {"$set": {"hold.pending_at": at}})

    async def holds_due(
        self, *, before: datetime, limit: int
    ) -> list[SessionStepRecord]:
        """Steps whose hold has had work due since ``before`` or earlier,
        oldest first; one bounded page per sweep cycle."""
        docs = await self._steps.find(
            # The $type repeats the partial index's filter.
            {"hold.pending_at": {"$type": "date", "$lte": before}},
            projection=_PROJECTION,
            sort=[("hold.pending_at", 1)],
            limit=limit,
        )
        return [SessionStepRecord.model_validate(doc) for doc in docs]

    async def held_steps(self, session_id: str) -> list[SessionStepRecord]:
        """The session's steps whose hold is open or has work due."""
        return await self._read_steps(
            {"session_id": session_id, "$or": list(_UNFINISHED_HOLD)}
        )

    async def has_unfinished_hold(self, user_message_id: str) -> bool:
        """Whether a Step of this message is the owner's wait's to end."""
        for clause in _UNFINISHED_HOLD:
            if await self._steps.find_one(
                {"user_message_id": user_message_id, **clause},
                projection={"_id": 1},
            ):
                return True
        return False

    async def sessions_waiting(
        self, session_ids: list[str], *, limit: int
    ) -> list[str]:
        """At most ``limit`` of these sessions that have a step waiting for the
        owner, however many such steps one of them has."""
        found = await self._steps.distinct(
            "session_id",
            {
                "session_id": {"$in": session_ids},
                "hold.open": True,
                "hold.state": "waiting",
            },
        )
        return found[:limit]

    async def delete_step(self, session_id: str, step_id: str) -> None:
        """Delete one step: a send stored it after its session was deleted."""
        await self._steps.delete_many({"session_id": session_id, "step_id": step_id})

    async def _update_step(
        self, query: dict[str, Any], update: dict[str, Any]
    ) -> SessionStepRecord | None:
        doc = await self._steps.find_one_and_update(
            query,
            update,
            projection=_PROJECTION,
            return_document=ReturnDocument.AFTER,
        )
        return SessionStepRecord.model_validate(doc) if doc is not None else None

    async def _read_steps(self, query: dict[str, Any]) -> list[SessionStepRecord]:
        steps: list[SessionStepRecord] = []
        page_query = query
        while True:
            docs = await self._steps.find(
                page_query, sort=_STEP_ORDER, limit=_STEP_PAGE
            )
            steps.extend(SessionStepRecord.model_validate(doc) for doc in docs)
            if len(docs) < _STEP_PAGE:
                return steps
            last = docs[-1]
            after = {
                "$or": [
                    {"sent_at": {"$gt": last["sent_at"]}},
                    {"sent_at": last["sent_at"], "_id": {"$gt": last["_id"]}},
                ]
            }
            page_query = {"$and": [query, after]}

    async def latest_step(self, session_id: str) -> SessionStepRecord | None:
        docs = await self._steps.find(
            {"session_id": session_id},
            projection=_PROJECTION,
            sort=[(key, -1) for key, _direction in _STEP_ORDER],
            limit=1,
        )
        return SessionStepRecord.model_validate(docs[0]) if docs else None

    async def mark_step_canceled(
        self, session_id: str, step_id: str, at: datetime
    ) -> SessionStepRecord | None:
        """Record the client's cancel of a step once; a later one keeps the
        first time. None when the step is not stored."""
        await self._steps.update_one(
            {"session_id": session_id, "step_id": step_id, "client_canceled_at": None},
            {"$set": {"client_canceled_at": at}},
        )
        return await self.step(session_id, step_id)

    async def mark_closed(self, session_id: str, at: datetime) -> SessionRecord | None:
        """Close an open session and mark its close pending; None if it was
        not open, so only the first close sets the times."""
        doc = await self._sessions.find_one_and_update(
            {"session_id": session_id, "status": "open"},
            {
                "$set": {
                    "status": "closed",
                    "closed_at": at,
                    "last_activity_at": at,
                    "close_pending_at": at,
                },
                "$inc": {"close_epoch": 1},
            },
            projection=_PROJECTION,
            return_document=ReturnDocument.AFTER,
        )
        return SessionRecord.model_validate(doc) if doc is not None else None

    async def clear_close_pending(self, session_id: str, *, expected: int) -> None:
        """Mark the close finished: every step it cancels is canceled.

        Only the marker this close read (its ``close_epoch``) is cleared; one
        a send or another pass set since then stays for the sweep.
        """
        await self._sessions.update_one(
            {"session_id": session_id, "close_epoch": expected},
            {"$set": {"close_pending_at": None}},
        )

    async def mark_close_pending(self, session_id: str, at: datetime) -> None:
        """Mark a closed session's close pending again from ``at``, for the
        sweep: a cancel after the close failed, or a finish to retry later."""
        await self._sessions.update_one(
            {"session_id": session_id, "status": "closed"},
            {"$set": {"close_pending_at": at}, "$inc": {"close_epoch": 1}},
        )

    async def closes_pending(
        self, *, before: datetime, limit: int
    ) -> list[SessionRecord]:
        """Closed sessions whose close is pending since ``before`` or earlier,
        oldest first; one bounded page per sweep cycle."""
        docs = await self._sessions.find(
            # The $type repeats the partial index's filter, so the planner
            # uses that index.
            {
                "status": "closed",
                "close_pending_at": {"$type": "date", "$lte": before},
            },
            projection=_PROJECTION,
            sort=[("close_pending_at", 1)],
            limit=limit,
        )
        return [SessionRecord.model_validate(doc) for doc in docs]

    async def list_for_owner(
        self,
        owner_user_id: str,
        limit: int = 100,
        *,
        client_ids: list[str] | None = None,
    ) -> list[SessionRecord]:
        """The owner's most recently active sessions; with ``client_ids``, only
        those of these clients."""
        docs = await self._sessions.find(
            {
                "owner_user_id": owner_user_id,
                "deleting_at": None,
                **_client_clause(client_ids),
            },
            projection=_PROJECTION,
            sort=[("last_activity_at", -1)],
            limit=limit,
        )
        return [SessionRecord.model_validate(doc) for doc in docs]

    async def mark_deleting(
        self, session_id: str, at: datetime
    ) -> SessionRecord | None:
        """Mark a session deleting from ``at``; a later mark keeps the first
        time. None if the session is gone."""
        doc = await self._update(
            {"session_id": session_id, "deleting_at": None}, {"deleting_at": at}
        )
        if doc is not None:
            return doc
        return await self.get(session_id)

    async def mark_delete_pending(self, session_id: str, at: datetime) -> None:
        """Move a deleting session's mark to ``at``, so the sweep retries it
        after the others."""
        await self._sessions.update_one(
            {"session_id": session_id, "deleting_at": {"$type": "date"}},
            {"$set": {"deleting_at": at}},
        )

    async def deletes_pending(
        self, *, before: datetime, limit: int
    ) -> list[SessionRecord]:
        """Sessions deleting since ``before`` or earlier, oldest first; one
        bounded page per sweep cycle."""
        docs = await self._sessions.find(
            # The $type repeats the partial index's filter.
            {"deleting_at": {"$type": "date", "$lte": before}},
            projection=_PROJECTION,
            sort=[("deleting_at", 1)],
            limit=limit,
        )
        return [SessionRecord.model_validate(doc) for doc in docs]

    async def delete(self, session_id: str) -> None:
        """Delete the session's steps, then its record.

        The steps go again after the record: a step a send recorded before
        the record went goes with the second pass; a send that records its
        step after it finds no session and removes the step itself.
        """
        await self._steps.delete_many({"session_id": session_id})
        await self._sessions.delete_many({"session_id": session_id})
        await self._steps.delete_many({"session_id": session_id})

    async def list_open_conversations(
        self, owner_user_id: str, *, client_ids: list[str] | None = None
    ) -> dict[str, str]:
        """Every open session's conversation id, mapped to its session id;
        with ``client_ids``, only those of these clients."""
        docs = await self._sessions.find(
            {
                "owner_user_id": owner_user_id,
                "status": "open",
                "conversation_id": {"$type": "string"},
                **_client_clause(client_ids),
            },
            projection={"_id": 0, "session_id": 1, "conversation_id": 1},
        )
        return {doc["conversation_id"]: doc["session_id"] for doc in docs}

    async def copy_requests_to_steps(self, *, page_size: int = _COPY_PAGE) -> None:
        """Copy every session's ``requests[]`` into ``session_steps``, once.

        Runs at startup, before the routes serve. Each request becomes one
        step; the latest keeps the record's log position and accepted agent,
        the others read from the start of the log, as the history always did.
        A session's old fields are removed only after its steps are written,
        so a crash or a second process continues the copy, and the unique step
        index keeps one step per request. The marker is written once no
        session has ``requests`` left; a later start reads only the marker.
        """
        if await self._markers.find_one({"_id": STEP_COPY_MARKER_ID}) is not None:
            return
        sessions = steps = 0
        cursor: Any = None
        while True:
            query: dict[str, Any] = {"requests": {"$exists": True}}
            if cursor is not None:
                query["_id"] = {"$gt": cursor}
            page = await self._sessions.find(query, sort=[("_id", 1)], limit=page_size)
            for doc in page:
                steps += await self._copy_session(doc)
                sessions += 1
            if len(page) < page_size:
                break
            cursor = page[-1]["_id"]
        left = await self._sessions.count({"requests": {"$exists": True}})
        if left:
            raise RuntimeError(
                f"{left} sessions still hold requests after the copy to "
                "session_steps; restart to continue the copy"
            )
        await self._markers.update_one(
            {"_id": STEP_COPY_MARKER_ID},
            {
                "$set": {
                    "marker_id": STEP_COPY_MARKER_ID,
                    "version": STEP_COPY_VERSION,
                    "status": "complete",
                    "completed_at": utcnow(),
                }
            },
            upsert=True,
        )
        logger.emit(E.SESSION_STEPS_COPIED, sessions=sessions, steps=steps)

    async def _copy_session(self, doc: dict[str, Any]) -> int:
        session_id = doc["session_id"]
        requests = doc.get("requests") or []
        latest = doc.get("last_client_request_id")
        copied = 0
        for request in requests:
            is_latest = request["client_request_id"] == latest
            step = SessionStepRecord(
                session_id=session_id,
                step_id=request["client_request_id"],
                user_message_id=request["user_message_id"],
                agent_id=doc.get("last_accepted_agent_id") if is_latest else None,
                client_id=request.get("client_id"),
                sent_at=request["sent_at"],
                event_seq=int(doc.get("last_send_event_seq") or 0) if is_latest else 0,
            )
            try:
                created = await self._steps.update_one(
                    {"session_id": session_id, "step_id": step.step_id},
                    {"$setOnInsert": _step_document(step)},
                    upsert=True,
                )
            except DuplicateKeyError:
                # A concurrent copy wrote this step first.
                continue
            copied += bool(created)
        await self._sessions.update_one(
            {"_id": doc["_id"]},
            {"$unset": {field: "" for field in _REQUEST_FIELDS}},
        )
        return copied

    async def _update(
        self, query: dict[str, Any], fields: dict[str, Any]
    ) -> SessionRecord | None:
        doc = await self._sessions.find_one_and_update(
            query,
            {"$set": fields},
            projection=_PROJECTION,
            return_document=ReturnDocument.AFTER,
        )
        return SessionRecord.model_validate(doc) if doc is not None else None


__all__ = [
    "SESSION_INDEXES",
    "SESSION_STEP_INDEXES",
    "STEP_COPY_MARKER_ID",
    "MongoSessionRepository",
]
