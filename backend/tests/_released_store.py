"""Stores that a released backend wrote, for the tests of the copy at start.

``ReleasedStore`` is one file of ``tests/fixtures/released_sessions`` in memory:
its old collections, and what the release answered. A test may edit it, then
``load`` writes the collections into a fake or a real MongoDB. ``Watched`` stands
before that MongoDB: it lists what is read and written, and can fail at the
n-th operation.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import Any

from bson import ObjectId, json_util

FOLDER = Path(__file__).parent / "fixtures" / "released_sessions"
RELEASES = ["v0_2_19", "v0_4_10"]
CORE = [
    "core_sessions",
    "core_steps",
    "core_events",
    "core_event_seq",
    "core_agent_calls",
    "core_questions",
    "core_files",
]
MARKERS = "migration_markers"
# What only the releases used.
OLD = [
    "session_steps",
    "orchestrator_runs",
    "orchestrator_run_events",
    "orchestrator_recovery_leases",
    "orchestrator_agent_tool_bindings",
    "orchestrator_agent_calls",
    "orchestrator_a2a_observations",
    "orchestrator_a2a_observation_conflicts",
    "orchestrator_hitl_interactions",
    "hitl_interactions",
    "hitl_resume_commands",
    "sessions",
]
# What the Sessions' rooms shared with Room chat, by the field that names the room.
SHARED = {
    "room_user_messages": "room_id",
    "room_agent_messages": "room_id",
    "room_events": "room_id",
    "hitl_requests": "room_id",
    "orchestrator_room_epochs": "room_id",
    "runs": "room_id",
    "run_events": "room_id",
    "room_event_seq": "_id",
    "rooms": "room_id",
}

Doc = dict[str, Any]


@cache
def _file(release: str) -> Doc:
    return json_util.loads((FOLDER / f"{release}.json").read_text())


class ReleasedStore:
    def __init__(self, release: str = "v0_4_10") -> None:
        stored = deepcopy(_file(release))
        self.agent_id: str = stored["agent_id"]
        self.client_label: str = stored["client_label"]
        self.ids: dict[str, str] = stored["sessions"]
        self.answers: dict[str, Doc] = stored["answers"]
        self.rows: dict[str, list[Doc]] = stored["store"]

    # -- the documents of one Session -----------------------------------------

    def session(self, name: str) -> Doc:
        (row,) = [r for r in self.rows["sessions"] if r["session_id"] == self.ids[name]]
        return row

    def _of_room(self, collection: str, name: str) -> list[Doc]:
        room_id = self.session(name)["conversation_id"]
        return [r for r in self.rows[collection] if r["room_id"] == room_id]

    def room(self, name: str) -> Doc:
        (row,) = self._of_room("rooms", name)
        return row

    def message(self, name: str, index: int = 0) -> Doc:
        message_id = self.session(name)["requests"][index]["user_message_id"]
        (row,) = [
            r
            for r in self._of_room("room_user_messages", name)
            if r["message_id"] == message_id
        ]
        return row

    def run(self, name: str, index: int = 0) -> Doc:
        request_id = self.session(name)["requests"][index]["client_request_id"]
        (row,) = [
            r
            for r in self._of_room("orchestrator_runs", name)
            if r["client_request_id"] == request_id
        ]
        return row

    def remove(self, collection: str, row: Doc) -> None:
        self.rows[collection] = [r for r in self.rows[collection] if r is not row]

    # -- edits ----------------------------------------------------------------

    def keep(self, *names: str) -> ReleasedStore:
        """Only these Sessions, with their rows."""
        self.ids = {name: self.ids[name] for name in names}
        self.answers = {name: self.answers[name] for name in names}
        kept = [self.session(name) for name in names]
        rooms = {session["conversation_id"] for session in kept}
        for collection, rows in self.rows.items():
            self.rows[collection] = [
                row
                for row in rows
                if (
                    row in kept if collection == "sessions" else row["room_id"] in rooms
                )
            ]
        return self

    def grow(self, name: str, total: int) -> ReleasedStore:
        """Give the Session ``total`` requests: copies of its last one."""
        session = self.session(name)
        for index in range(len(session["requests"]), total):
            message, run = (
                deepcopy(self.message(name, -1)),
                deepcopy(self.run(name, -1)),
            )
            entry = {
                **session["requests"][-1],
                "client_request_id": f"{name}-{index + 1}",
                "user_message_id": uuid.uuid4().hex,
            }
            message |= {"_id": ObjectId(), "message_id": entry["user_message_id"]}
            run |= {
                "_id": ObjectId(),
                "run_id": uuid.uuid4().hex,
                "client_request_id": entry["client_request_id"],
            }
            session["requests"].append(entry)
            self.rows["room_user_messages"].append(message)
            self.rows["orchestrator_runs"].append(run)
        return self

    def add_session(self, name: str) -> str:
        """A new Session of one request, as the release would add it after the
        others; its id."""
        session, room, message, run = (
            deepcopy(self.session("spaces")),
            deepcopy(self.room("spaces")),
            deepcopy(self.message("spaces")),
            deepcopy(self.run("spaces")),
        )
        room_id, message_id = uuid.uuid4().hex, uuid.uuid4().hex
        session |= {
            "_id": ObjectId(),
            "session_id": f"{name}-session",
            "conversation_id": room_id,
            "creation_request_id": f"{name}-open",
        }
        session["requests"][0] |= {
            "client_request_id": f"{name}-open",
            "user_message_id": message_id,
        }
        room |= {"_id": ObjectId(), "room_id": room_id}
        message |= {"_id": ObjectId(), "room_id": room_id, "message_id": message_id}
        run |= {
            "_id": ObjectId(),
            "room_id": room_id,
            "run_id": uuid.uuid4().hex,
            "client_request_id": f"{name}-open",
        }
        self.ids[name] = session["session_id"]
        for collection, row in (
            ("sessions", session),
            ("rooms", room),
            ("room_user_messages", message),
            ("orchestrator_runs", run),
        ):
            self.rows[collection].append(row)
        return session["session_id"]

    def fill(self) -> ReleasedStore:
        """Rows for the collections that the fixtures do not have. One Session room
        has no ``room_id``, and one a ``room_id`` that is no text."""
        rooms = [row["room_id"] for row in self.rows["rooms"]]
        for name in OLD:
            self.rows.setdefault(name, [{"_id": f"{name}-1", "room_id": rooms[0]}])
        for name, field in SHARED.items():
            if name not in self.rows:
                self.rows[name] = [
                    {"_id": f"{name}-{room_id}", field: room_id} for room_id in rooms
                ]
        self.rows["rooms"] += [
            {"_id": "no-room-id", "owner_product": "session"},
            {"_id": "null-room-id", "owner_product": "session", "room_id": None},
        ]
        return self

    # -- the database ---------------------------------------------------------

    async def load(self, mongo: Any) -> ReleasedStore:
        """Write the rows the database does not have yet."""
        for collection, rows in self.rows.items():
            stored = {row["_id"] for row in await mongo.collection(collection).find({})}
            new = [deepcopy(row) for row in rows if row["_id"] not in stored]
            if new:
                await mongo.collection(collection).raw_collection.insert_many(new)
        return self


async def add_chat(mongo: Any) -> dict[str, list[Doc]]:
    """Write what must stay beside the Sessions, and return it as stored: two chat
    rooms, one of them from before ``owner_product``; what is left of a deleted one;
    a row that names no room; and collections that hold no Session data."""
    rows: dict[str, list[Doc]] = {
        name: [
            {"_id": f"{name}-{room}", field: room} for room in ("new", "old", "gone")
        ]
        + [{"_id": f"{name}-none"}]
        for name, field in SHARED.items()
        if name != "rooms"
    }
    rows["rooms"] = [
        {"_id": "chat-new", "room_id": "new", "owner_product": "chat"},
        {"_id": "chat-old", "room_id": "old"},
        {"_id": "chat-none", "owner_product": "chat"},
    ]
    for name in (
        "room_files",
        "room_quotes",
        "cancelled_messages",
        "orchestration_runs",
        "orchestration_run_events",
    ):
        rows[name] = [{"_id": f"{name}-new", "room_id": "new"}, {"_id": f"{name}-none"}]
    for name, documents in rows.items():
        await mongo.collection(name).raw_collection.insert_many(documents)
    return await dump(mongo, *rows)


async def dump(mongo: Any, *collections: str) -> dict[str, list[Doc]]:
    """Every row of these collections, as stored."""
    return {
        name: sorted(await mongo.collection(name).find({}), key=lambda r: str(r["_id"]))
        for name in collections
    }


async def copied(mongo: Any) -> dict[str, Any]:
    """What the copy wrote, without what differs from one start to the next: the
    ids MongoDB gives, and the times the copy sets."""
    rows = await dump(mongo, *CORE, MARKERS)
    for name in CORE:
        if name != "core_event_seq":
            for row in rows[name]:
                del row["_id"]
            rows[name].sort(key=lambda r: (r["session_id"], r.get("seq") or 0))
    for event in rows["core_events"]:
        del event["at"]
        if event["data"].get("reason") == "interrupted":
            del event["data"]["at"]
    for step in rows["core_steps"]:
        if (step["error"] or {}).get("code") == "interrupted":
            del step["finished_at"]
    return rows


async def clear(mongo: Any) -> None:
    """Remove what a copy wrote; the indexes stay."""
    for name in (*CORE, MARKERS):
        collection = mongo.collection(name)
        if hasattr(collection, "rows"):
            collection.rows = []
        else:
            await collection.delete_many({})


WRITES = {"insert_one", "insert_many", "find_one_and_update", "update_one"}
OPERATIONS = WRITES | {"find", "find_one", "count", "delete_many", "drop"}


class Watched:
    """A MongoDAL that lists its operations in ``calls``: collection, method and
    arguments, and ``commit`` before and ``committed`` after each transaction.
    ``fail_at`` makes the n-th of them raise ``error``: at ``committed`` the
    transaction is stored and its answer lost."""

    def __init__(self, mongo: Any) -> None:
        self.mongo = mongo
        self.calls: list[tuple[str, str, tuple, Doc]] = []
        self.fail_at: int | None = None
        self.error: Exception | None = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self.mongo, name)

    def begin(self, *, fail_at: int | None = None, error: Any = None) -> None:
        self.calls, self.fail_at, self.error = [], fail_at, error

    def note(self, collection: str, method: str, args: tuple, kwargs: Doc) -> None:
        self.calls.append((collection, method, args, kwargs))
        if self.fail_at == len(self.calls):
            assert self.error is not None
            raise self.error

    def collection(self, name: str) -> Any:
        return _WatchedCollection(self, name, self.mongo.collection(name))

    def start_session(self) -> Any:
        @asynccontextmanager
        async def context() -> AsyncIterator[Any]:
            async with self.mongo.start_session() as session:
                yield _WatchedSession(self, session)

        return context()


class _WatchedCollection:
    def __init__(self, watched: Watched, name: str, inner: Any) -> None:
        self._watched, self._name, self._inner = watched, name, inner

    @property
    def raw_collection(self) -> _WatchedCollection:
        return _WatchedCollection(self._watched, self._name, self._inner.raw_collection)

    def __getattr__(self, method: str) -> Any:
        inner = getattr(self._inner, method)
        if method not in OPERATIONS:
            return inner

        def call(*args: Any, **kwargs: Any) -> Any:
            self._watched.note(self._name, method, args, kwargs)
            return inner(*args, **kwargs)

        return call


class _WatchedSession:
    def __init__(self, watched: Watched, inner: Any) -> None:
        self._watched, self._inner = watched, inner

    async def with_transaction(self, callback: Callable[[Any], Any]) -> Any:
        self._watched.note("", "commit", (), {})
        result = await self._inner.with_transaction(callback)
        self._watched.note("", "committed", (), {})
        return result


def utc(value: Any) -> datetime:
    """A stored time, or one of an answer, with its zone."""
    if isinstance(value, str):
        return datetime.fromisoformat(value)
    return value if value.tzinfo else value.replace(tzinfo=UTC)
