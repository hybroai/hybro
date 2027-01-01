"""Append-only public room event log with per-room monotonic sequencing.

The ``room_events`` collection is the source of truth for the realtime UI. One
transaction raises the room's counter and inserts the event, so a ``room_seq``
exists only with its event: a refused write leaves the counter unchanged and
the log has no gap. Both writes are rerun on a temporary error, such as two
writers of one room at the same time; any other error reaches the caller.

Older releases filled a number that no event took with a ``skipped`` row.
Nothing writes such rows now, but stored ones are still read.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Any, Protocol

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError, PyMongoError

from common.observability import events as E
from common.observability import get_logger, log_id, traced_create_task

logger = get_logger(__name__)

# How long a write is rerun, as long as Motor's ``with_transaction`` does.
_RETRY_SECONDS = 120
# The longest a canceled ``append`` waits for the one attempt its write still ends.
_CANCEL_SECONDS = 5
# After an unknown commit result the event may be stored. Its id does not change,
# so the rerun then finds it as a duplicate and stores nothing.
_RETRIED = ("TransientTransactionError", "UnknownTransactionCommitResult")


@dataclass(frozen=True, slots=True)
class RoomEventAppend:
    room_seq: int
    room_event_id: str


class RoomEventStore(Protocol):
    """Single writer surface for the public room event log."""

    async def append(
        self,
        *,
        conversation_id: str,
        kind: str,
        payload_public: dict[str, Any],
        event_id: str | None = None,
        idempotency_key: str | None = None,
        parent_event_id: str | None = None,
        run_id: str | None = None,
        persist_state: str = "settled",
        ts: datetime | None = None,
    ) -> RoomEventAppend: ...

    async def latest_seq(self, conversation_id: str) -> int: ...

    async def read_range(
        self,
        conversation_id: str,
        *,
        after: int = 0,
        limit: int = 500,
        include_skipped: bool = False,
    ) -> list[dict[str, Any]]: ...


class MongoRoomEventStore:
    """Transactional room_events writer over Motor/MongoDB."""

    def __init__(
        self,
        *,
        mongo: Any,
        events_collection: str = "room_events",
        seq_collection: str = "room_event_seq",
    ) -> None:
        self._events = mongo.collection(events_collection)
        self._seq = mongo.collection(seq_collection)
        self._mongo = mongo
        # Writes whose ``append`` was canceled, until they end: they are not rerun,
        # and the event loop alone does not keep a task alive.
        self._canceled: set[asyncio.Task[int]] = set()

    async def ensure_indexes(self) -> None:
        # Establish the unique room sequence index before accepting writes.
        # Existing ambiguous rows make startup fail instead of allowing two
        # events at one room sequence.
        await self._events.create_index(
            [("room_id", 1), ("room_seq", 1)],
            name="room_id_seq_unique",
            unique=True,
        )
        await self._events.create_index([("room_id", 1), ("ts", 1)], name="room_id_ts")
        # MongoDB before 4.4 cannot create the counter's collection inside the
        # first append's transaction. Asking for its ``_id`` index creates it.
        await self._seq.create_index([("_id", 1)], name="_id_")

    async def delete_room(self, conversation_id: str) -> int:
        """Delete a deleted room's events, then its sequence counter.

        Returns how many events were deleted. A retry deletes what is left.
        """
        deleted = await self._events.delete_many({"room_id": conversation_id})
        await self._seq.delete_one({"_id": conversation_id})
        return int(deleted)

    async def append(
        self,
        *,
        conversation_id: str,
        kind: str,
        payload_public: dict[str, Any],
        event_id: str | None = None,
        idempotency_key: str | None = None,
        parent_event_id: str | None = None,
        run_id: str | None = None,
        persist_state: str = "settled",
        ts: datetime | None = None,
    ) -> RoomEventAppend:
        _id = (
            idempotency_key
            or event_id
            or f"{conversation_id}:{kind}:{uuid.uuid4().hex}"
        )
        doc = _room_event_doc(
            _id=_id,
            conversation_id=conversation_id,
            kind=kind,
            payload_public=payload_public,
            event_id=event_id,
            parent_event_id=parent_event_id,
            run_id=run_id,
            persist_state=persist_state,
            ts=ts,
        )

        # A cancel must not reach the write: the driver's thread would still send
        # the command it holds, by then outside the transaction, and so store the
        # number without its event. The running attempt ends first, and is not
        # rerun; then the cancel stands.
        write = traced_create_task(self._write(conversation_id, doc))
        try:
            room_seq = await asyncio.shield(write)
        except asyncio.CancelledError:
            self._canceled.add(write)
            write.add_done_callback(partial(self._canceled_ended, doc))
            await asyncio.wait({write}, timeout=_CANCEL_SECONDS)
            raise
        except DuplicateKeyError:
            # A repeated write returns the event the first one stored.
            existing = await self._events.find_one(
                {"_id": _id, "room_id": conversation_id}
            )
            if existing is None:
                raise
            room_seq = int(existing["room_seq"])
        return RoomEventAppend(room_seq=room_seq, room_event_id=str(_id))

    async def _write(self, conversation_id: str, doc: dict[str, Any]) -> int:
        """Take the room's next number and insert the event, or do neither.

        Not Motor's ``with_transaction``: it does not rerun a failed commit.
        """
        deadline = time.monotonic() + _RETRY_SECONDS
        async with self._mongo.start_session() as session:
            while True:
                try:
                    async with session.start_transaction():
                        counter = await self._seq.raw_collection.find_one_and_update(
                            {"_id": conversation_id},
                            {"$inc": {"seq": 1}},
                            upsert=True,
                            return_document=ReturnDocument.AFTER,
                            session=session,
                        )
                        room_seq = int(counter["seq"])
                        await self._events.raw_collection.insert_one(
                            {**doc, "room_seq": room_seq}, session=session
                        )
                    return room_seq
                except PyMongoError as exc:
                    if (
                        asyncio.current_task() in self._canceled
                        or time.monotonic() > deadline
                        or not any(exc.has_error_label(label) for label in _RETRIED)
                    ):
                        raise

    def _canceled_ended(self, doc: dict[str, Any], write: asyncio.Task[int]) -> None:
        """Log the failed write of a canceled ``append``: no caller gets the error."""
        self._canceled.discard(write)
        error = None if write.cancelled() else write.exception()
        if error is not None:
            logger.emit(
                E.DELIVERY_FAILED,
                exc=error,
                conversation_id=log_id(doc["room_id"]),
                event_type=log_id(doc["kind"]),
                stage="persist",
            )

    async def has_status(
        self, conversation_id: str, message_id: str, statuses: Iterable[str]
    ) -> bool:
        """Whether the room logged one of ``statuses`` for ``message_id``."""
        doc = await self._events.find_one(
            {
                "room_id": conversation_id,
                "kind": "processing_status",
                "payload_public.message_id": message_id,
                "payload_public.status": {"$in": list(statuses)},
            }
        )
        return doc is not None

    async def latest_seq(self, conversation_id: str) -> int:
        counter = await self._seq.find_one({"_id": conversation_id})
        if not counter:
            return 0
        return int(counter.get("seq") or 0)

    async def read_range(
        self,
        conversation_id: str,
        *,
        after: int = 0,
        limit: int = 500,
        include_skipped: bool = False,
    ) -> list[dict[str, Any]]:
        query: dict[str, Any] = {"room_id": conversation_id, "room_seq": {"$gt": after}}
        if not include_skipped:
            query["kind"] = {"$ne": "skipped"}
        docs = await self._events.find(
            query,
            sort=[("room_seq", 1)],
            limit=limit,
        )
        records = []
        for doc in docs:
            records.append(
                {
                    "room_seq": int(doc.get("room_seq") or 0),
                    "room_event_id": str(doc.get("_id") or ""),
                    "event_id": doc.get("event_id"),
                    "parent_event_id": doc.get("parent_event_id"),
                    "run_id": doc.get("run_id"),
                    "kind": doc.get("kind"),
                    "ts": doc.get("ts"),
                    "payload_public": doc.get("payload_public") or {},
                    "persist_state": doc.get("persist_state"),
                }
            )
        return records


def _room_event_doc(
    *,
    _id: str,
    conversation_id: str,
    kind: str,
    payload_public: dict[str, Any],
    event_id: str | None,
    parent_event_id: str | None,
    run_id: str | None,
    persist_state: str,
    ts: datetime | None,
) -> dict[str, Any]:
    return {
        "_id": _id,
        "room_id": conversation_id,
        "kind": kind,
        "event_id": event_id,
        "parent_event_id": parent_event_id,
        "run_id": run_id,
        "ts": ts.isoformat() if ts is not None else None,
        "payload_public": payload_public,
        "persist_state": persist_state,
    }


__all__ = [
    "MongoRoomEventStore",
    "RoomEventAppend",
    "RoomEventStore",
]
