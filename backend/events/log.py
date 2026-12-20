"""The Session's event log: one transaction per state change.

``MongoEventLog.commit(session_id, write)`` runs ``write(change)`` in one
MongoDB transaction. ``change.collection(name)`` is the one way to write a
``core_*`` collection: every write passes the transaction's session.
``change.event(...)`` takes the Session's next seq at once, with ``$inc`` on its
counter in the same transaction, and returns it. The commit inserts the Events,
commits, then wakes this process's readers of that Session.

``with_transaction`` reruns ``write`` on a transient error; each attempt gets a
fresh ``change`` and only the attempt that committed counts. A conditional
write that matches nothing raises ``Lost`` and the transaction writes nothing.
Every commit writes its Session's counter, so commits and seq numbers have one
order. Two open commits on a Session whose counter exists conflict, and the
later one reruns; a commit that creates the counter may instead wait for the
other. Only a Session's opening commit creates it, and no write callback waits
on anything outside MongoDB. ``change.delete_log()`` deletes the Session's
Events and counter; an open commit of that Session conflicts with it, reruns and
finds its record gone.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from types import TracebackType
from typing import Any

from pymongo import ReturnDocument

from common.observability import events as E
from common.observability import get_logger
from common.protocols import MongoDAL
from common.utils.mongo_indexes import create_index
from common.utils.time import ensure_utc

EVENTS_COLLECTION = "core_events"
logger = get_logger(__name__)
SEQ_COLLECTION = "core_event_seq"


class Lost(Exception):
    """A conditional write found its record no longer in the state it read."""


@dataclass(frozen=True, slots=True)
class Event:
    """One line of a Session's log; it never changes."""

    session_id: str
    seq: int
    at: datetime
    record: str
    record_id: str
    step_id: str | None
    client_request_id: str | None
    state: str
    data: dict[str, Any]


def _event(document: dict[str, Any]) -> Event:
    return Event(
        session_id=document["session_id"],
        seq=int(document["seq"]),
        at=ensure_utc(document["at"]),
        record=document["record"],
        record_id=document["record_id"],
        step_id=document.get("step_id"),
        client_request_id=document.get("client_request_id"),
        state=document["state"],
        data=dict(document.get("data") or {}),
    )


class CoreCollection:
    """A ``core_*`` collection inside one commit: every write is session-bound."""

    def __init__(self, raw: Any, session: Any) -> None:
        self._raw = raw
        self._session = session

    async def find_one(self, query: dict, **kwargs: Any) -> dict | None:
        return await self._raw.find_one(query, session=self._session, **kwargs)

    async def find(self, query: dict, **kwargs: Any) -> list[dict]:
        """Every document ``query`` matches, the commit's own writes included."""
        cursor = self._raw.find(query, session=self._session, **kwargs)
        return await cursor.to_list(None)

    async def insert_one(self, document: dict) -> None:
        await self._raw.insert_one(document, session=self._session)

    async def delete_many(self, query: dict) -> int:
        """Delete every document ``query`` matches; return how many."""
        result = await self._raw.delete_many(query, session=self._session)
        return int(result.deleted_count)

    async def find_one_and_update(
        self, query: dict, update: dict, *, projection: dict | None = None
    ) -> dict:
        """Apply ``update`` to the one record ``query`` names; ``Lost`` if none.

        Returns the record after the update.
        """
        kwargs: dict[str, Any] = {"return_document": ReturnDocument.AFTER}
        if projection is not None:
            kwargs["projection"] = projection
        document = await self._raw.find_one_and_update(
            query, update, session=self._session, **kwargs
        )
        if document is None:
            raise Lost
        return document


class Change:
    """The writes of one commit attempt."""

    def __init__(self, mongo: MongoDAL, session: Any, session_id: str) -> None:
        self._mongo = mongo
        self._session = session
        self._session_id = session_id
        self._events: list[dict[str, Any]] = []
        self._log_deleted = False
        self.at = datetime.now(UTC)

    def collection(self, name: str) -> CoreCollection:
        return CoreCollection(
            self._mongo.collection(name).raw_collection, self._session
        )

    async def event(
        self,
        *,
        record: str,
        record_id: str,
        state: str,
        data: dict[str, Any],
        step_id: str | None = None,
        client_request_id: str | None = None,
    ) -> int:
        """Take the Session's next seq for one Event and return it."""
        seq = await self._take_seq(1)
        self._events.append(
            {
                "session_id": self._session_id,
                "seq": seq,
                "at": self.at,
                "record": record,
                "record_id": record_id,
                "step_id": step_id,
                "client_request_id": client_request_id,
                "state": state,
                "data": data,
            }
        )
        return seq

    async def delete_log(self) -> None:
        """Delete the Session's Events and counter; the commit writes neither."""
        self._log_deleted = True
        await self.collection(EVENTS_COLLECTION).delete_many(
            {"session_id": self._session_id}
        )
        await self.collection(SEQ_COLLECTION).delete_many({"_id": self._session_id})

    async def _take_seq(self, step: int) -> int:
        # ``writes`` changes on every call, an event-less commit's too, so two
        # open commits on one Session always change the counter and conflict.
        counter = await self._mongo.collection(
            SEQ_COLLECTION
        ).raw_collection.find_one_and_update(
            {"_id": self._session_id},
            {"$inc": {"seq": step, "writes": 1}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
            session=self._session,
        )
        return int(counter["seq"])

    async def _finish(self) -> None:
        if self._log_deleted:
            # The deleted counter makes the commits on this Session conflict.
            return
        if not self._events:
            # Every commit writes the counter: commits on one Session conflict,
            # so they and their seq numbers have one order.
            await self._take_seq(0)
            return
        await self._mongo.collection(EVENTS_COLLECTION).raw_collection.insert_many(
            self._events, session=self._session
        )


class _Waiter:
    def __init__(self, log: MongoEventLog, session_id: str) -> None:
        self._log = log
        self._session_id = session_id
        self._woken = asyncio.Event()
        self.closed = False

    def _wake(self) -> None:
        self._woken.set()

    def _close(self) -> None:
        self.closed = True
        self._woken.set()

    async def wait(self, timeout: float) -> bool:
        """Wait for a commit on the Session since the last wait; False on timeout.

        A commit made after registration and before this call is not missed.
        ``close()`` wakes every waiter and sets ``closed``.
        """
        try:
            await asyncio.wait_for(self._woken.wait(), timeout)
        except TimeoutError:
            return False
        if not self.closed:
            self._woken.clear()
        return True

    async def __aenter__(self) -> _Waiter:
        self._log._register(self._session_id, self)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._log._unregister(self._session_id, self)


class MongoEventLog:
    """The ``core_events`` log and its per-Session ``core_event_seq`` counter."""

    def __init__(self, mongo: MongoDAL) -> None:
        self._mongo = mongo
        self._waiters: dict[str, set[_Waiter]] = {}
        self._closed = False

    async def ensure_indexes(self) -> None:
        await create_index(
            self._mongo.collection(EVENTS_COLLECTION),
            EVENTS_COLLECTION,
            [("session_id", 1), ("seq", 1)],
            name="core_event_session_seq_unique",
            unique=True,
            critical=True,
        )
        # The counter's collection would otherwise be created by the first
        # commit's upsert, inside a transaction, which MongoDB before 4.4
        # refuses. Asking for its ``_id`` index creates it now. The shared
        # helper is not used: an ``_id`` index takes no ``unique`` option.
        try:
            await self._mongo.collection(SEQ_COLLECTION).create_index(
                [("_id", 1)], name="_id_"
            )
        except Exception as exc:
            logger.emit(
                E.INDEX_CREATION_FAILED,
                level=logging.ERROR,
                exc=exc,
                collection_name=SEQ_COLLECTION,
                index_name="_id_",
                critical=True,
            )
            raise RuntimeError(
                f"Critical index creation failed for {SEQ_COLLECTION}._id_"
            ) from exc

    async def commit[T](
        self, session_id: str, write: Callable[[Change], Awaitable[T]]
    ) -> T:
        """Run ``write`` and its Events in one transaction; return its result."""

        async def attempt(session: Any) -> T:
            change = Change(self._mongo, session, session_id)
            result = await write(change)
            await change._finish()
            return result

        async with self._mongo.start_session() as session:
            result = await session.with_transaction(attempt)
        self._wake(session_id)
        return result

    async def read(self, session_id: str, *, after: int, limit: int) -> list[Event]:
        """The Session's Events after seq ``after``, oldest first, at most ``limit``."""
        documents = await self._mongo.collection(EVENTS_COLLECTION).find(
            {"session_id": session_id, "seq": {"$gt": after}},
            sort=[("seq", 1)],
            limit=limit,
        )
        return [_event(document) for document in documents]

    async def last_seq(self, session_id: str) -> int:
        """The Session's latest seq; 0 before its first Event."""
        counter = await self._mongo.collection(SEQ_COLLECTION).find_one(
            {"_id": session_id}
        )
        return int((counter or {}).get("seq") or 0)

    def waiter(self, session_id: str) -> _Waiter:
        """Register before reading, then read again at each wake-up."""
        return _Waiter(self, session_id)

    async def close(self) -> None:
        """Free every waiting reader; later waiters start closed."""
        self._closed = True
        for waiters in self._waiters.values():
            for waiter in waiters:
                waiter._close()

    def _register(self, session_id: str, waiter: _Waiter) -> None:
        if self._closed:
            waiter._close()
            return
        self._waiters.setdefault(session_id, set()).add(waiter)

    def _unregister(self, session_id: str, waiter: _Waiter) -> None:
        waiters = self._waiters.get(session_id)
        if waiters is None:
            return
        waiters.discard(waiter)
        if not waiters:
            del self._waiters[session_id]

    def _wake(self, session_id: str) -> None:
        for waiter in self._waiters.get(session_id, ()):
            waiter._wake()


__all__ = [
    "EVENTS_COLLECTION",
    "SEQ_COLLECTION",
    "Change",
    "CoreCollection",
    "Event",
    "Lost",
    "MongoEventLog",
]
