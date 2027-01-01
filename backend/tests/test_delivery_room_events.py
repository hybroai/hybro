"""Room event log: sequencing, idempotency, range reads, refused writes."""

from __future__ import annotations

import asyncio
import gc
import threading
import weakref
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from motor.motor_asyncio import AsyncIOMotorClientSession
from pymongo.client_session import ClientSession
from pymongo.errors import (
    AutoReconnect,
    DuplicateKeyError,
    OperationFailure,
    WriteError,
    WTimeoutError,
)

from delivery.room_events import MongoRoomEventStore, RoomEventAppend
from delivery.snapshot import SnapshotService
from tests._core_mongo import MONGO_KINDS, core_mongo
from tests.fakes.mongo_collection import FakeMongo, transient_error
from tests.fakes.room_events import InMemoryRoomEventStore

NOW = datetime(2026, 5, 17, 12, 0, tzinfo=UTC)


def _payload(marker: str) -> dict:
    return {"marker": marker}


@pytest.mark.asyncio
async def test_append_allocates_contiguous_per_room_sequences():
    store = InMemoryRoomEventStore()
    first = await store.append(
        conversation_id="room-1",
        kind="task_update",
        payload_public=_payload("a"),
        event_id="evt-a",
    )
    second = await store.append(
        conversation_id="room-1",
        kind="task_update",
        payload_public=_payload("b"),
        event_id="evt-b",
    )
    other_room = await store.append(
        conversation_id="room-2",
        kind="task_update",
        payload_public=_payload("c"),
        event_id="evt-c",
    )

    assert (first.room_seq, first.room_event_id) == (1, "evt-a")
    assert (second.room_seq, second.room_event_id) == (2, "evt-b")
    assert (other_room.room_seq, other_room.room_event_id) == (1, "evt-c")
    assert await store.latest_seq("room-1") == 2
    assert await store.latest_seq("room-2") == 1


@pytest.mark.asyncio
async def test_duplicate_idempotency_key_reuses_persisted_sequence():
    store = InMemoryRoomEventStore()
    first = await store.append(
        conversation_id="room-1",
        kind="processing_status",
        payload_public=_payload("a"),
        event_id="logical-1",
        idempotency_key="terminal:room-1:msg-1:completed",
    )
    # A delivery retry re-appends with the same deterministic key.
    retry = await store.append(
        conversation_id="room-1",
        kind="processing_status",
        payload_public=_payload("a"),
        event_id="logical-1",
        idempotency_key="terminal:room-1:msg-1:completed",
    )

    assert first == retry
    assert await store.latest_seq("room-1") == 1
    records = await store.read_range("room-1")
    assert len(records) == 1


@pytest.mark.asyncio
async def test_read_range_orders_by_seq_and_respects_after_and_limit():
    store = InMemoryRoomEventStore()
    for marker in ("a", "b", "c", "d"):
        await store.append(
            conversation_id="room-1",
            kind="run_event",
            payload_public=_payload(marker),
            event_id=f"evt-{marker}",
        )

    records = await store.read_range("room-1", after=1, limit=2)
    assert [record["room_seq"] for record in records] == [2, 3]
    assert [record["event_id"] for record in records] == ["evt-b", "evt-c"]
    records = await store.read_range("room-1")
    assert [record["room_seq"] for record in records] == [1, 2, 3, 4]


@pytest.mark.asyncio
async def test_append_records_parent_and_run_links():
    store = InMemoryRoomEventStore()
    appended = await store.append(
        conversation_id="room-1",
        kind="run_event",
        payload_public=_payload("decision"),
        event_id="public:run-1:orchestrator_decision:1",
        run_id="run-1",
    )
    child = await store.append(
        conversation_id="room-1",
        kind="task_submitted",
        payload_public=_payload("dispatch"),
        event_id="task-1",
        parent_event_id=appended.room_event_id,
        run_id="run-1",
    )

    records = await store.read_range("room-1")
    assert records[1]["parent_event_id"] == appended.room_event_id
    assert records[0]["run_id"] == "run-1"
    assert child.room_seq == 2


@pytest.mark.asyncio
async def test_skipped_tombstones_are_hidden_from_replay_but_foldable():
    store = InMemoryRoomEventStore()
    await store.append(
        conversation_id="room-1",
        kind="run_event",
        payload_public=_payload("a"),
        event_id="evt-a",
    )
    await store.append(
        conversation_id="room-1",
        kind="run_event",
        payload_public=_payload("b"),
        event_id="evt-b",
    )
    await store.append(
        conversation_id="room-1",
        kind="skipped",
        payload_public={},
        event_id=None,
        idempotency_key="skip:room-1:2",
    )

    replayed = await store.read_range("room-1", include_skipped=False)
    assert [record["room_seq"] for record in replayed] == [1, 2]

    folded = await store.read_range("room-1", include_skipped=True)
    assert [record["room_seq"] for record in folded] == [1, 2, 3]
    assert folded[2]["kind"] == "skipped"


@pytest.fixture(params=MONGO_KINDS)
async def mongo(request):
    async with core_mongo(request.param) as mongo:
        await MongoRoomEventStore(mongo=mongo).ensure_indexes()
        yield mongo


@pytest.fixture
def store(mongo):
    return MongoRoomEventStore(mongo=mongo)


def _event(marker: str, room: str = "room-1") -> dict:
    return {
        "conversation_id": room,
        "kind": "agent_response",
        "payload_public": {
            "message_id": marker,
            "content": marker,
            "client_request_id": f"request-{marker}",
        },
        "idempotency_key": marker,
    }


async def _rows(store, room: str = "room-1") -> list[tuple[int, str]]:
    records = await store.read_range(room, include_skipped=True)
    return [(record["room_seq"], record["room_event_id"]) for record in records]


@asynccontextmanager
async def _inserts_refused(mongo):
    """Until the end the database refuses every new room event, and nothing else."""
    refused = "Document failed validation"
    if isinstance(mongo, FakeMongo):
        events = mongo.collection("room_events")

        def refuse(_document):
            raise WriteError(refused, code=121)

        events._insert = refuse
        yield
        del events._insert
        return
    database = mongo.collection("room_events").raw_collection.database
    await database.command("collMod", "room_events", validator={"never": "matches"})
    yield
    await database.command("collMod", "room_events", validator={})


async def test_mongo_appends_take_numbers_in_a_row(store):
    first = await store.append(**_event("a"))
    second = await store.append(**_event("b"))

    assert (first.room_seq, second.room_seq) == (1, 2)
    assert await store.latest_seq("room-1") == 2
    records = await store.read_range("room-1")
    assert [record["room_seq"] for record in records] == [1, 2]
    assert [record["payload_public"]["client_request_id"] for record in records] == [
        "request-a",
        "request-b",
    ]


async def test_a_refused_insert_leaves_the_counter_and_the_chat_loads(mongo, store):
    await store.append(**_event("a"))
    async with _inserts_refused(mongo):
        with pytest.raises(WriteError):
            await store.append(**_event("refused"))
        assert await store.latest_seq("room-1") == 1

    assert (await store.append(**_event("b"))).room_seq == 2

    assert await _rows(store) == [(1, "a"), (2, "b")]
    snapshot = await SnapshotService(store=store).snapshot("room-1", force=True)
    assert snapshot["room_seq"] == 2
    assert [message["message_id"] for message in snapshot["messages"]] == ["a", "b"]


async def test_writers_of_one_room_at_once_take_numbers_in_a_row(store):
    """The room's first write among them: it also creates the counter."""
    markers = [f"m{index}" for index in range(8)]

    appended = await asyncio.gather(
        *(store.append(**_event(marker)) for marker in markers)
    )

    assert sorted(append.room_seq for append in appended) == list(range(1, 9))
    assert await _rows(store) == sorted(
        (append.room_seq, append.room_event_id) for append in appended
    )
    assert await store.latest_seq("room-1") == 8


@pytest.mark.integration
async def test_a_writer_that_meets_an_open_write_reruns_whole():
    """The second writer conflicts for certain, and its first attempt is undone."""
    async with core_mongo("replica_set") as mongo:
        store = MongoRoomEventStore(mongo=mongo)
        await store.ensure_indexes()
        await store.append(**_event("a"))
        sequences = mongo.collection("room_event_seq").raw_collection
        rows = mongo.collection("room_events").raw_collection
        async with mongo.start_session() as session:
            async with session.start_transaction():
                await sequences.update_one(
                    {"_id": "room-1"}, {"$inc": {"seq": 1}}, session=session
                )
                await rows.insert_one(
                    {"_id": "b", "room_id": "room-1", "room_seq": 2}, session=session
                )
                waiting = asyncio.create_task(store.append(**_event("c")))
                await asyncio.sleep(0.3)
                assert not waiting.done()

        assert (await asyncio.wait_for(waiting, 10)).room_seq == 3
        assert await _rows(store) == [(1, "a"), (2, "b"), (3, "c")]


async def test_a_temporary_error_reruns_the_write(mongo, store, monkeypatch):
    """The rerun reads the counter again and returns its own number."""
    collection = type(mongo.collection("room_events").raw_collection)
    insert = collection.insert_one
    attempts = []

    async def first_conflicts(self, document, **kwargs):
        attempts.append(document["room_seq"])
        if len(attempts) == 1:
            raise transient_error()
        return await insert(self, document, **kwargs)

    monkeypatch.setattr(collection, "insert_one", first_conflicts)

    assert (await store.append(**_event("a"))).room_seq == 1
    assert attempts == [1, 1]
    assert await _rows(store) == [(1, "a")]


async def test_a_write_that_keeps_failing_ends_with_the_error(monkeypatch):
    monkeypatch.setattr("delivery.room_events._RETRY_SECONDS", 0.05)
    mongo = FakeMongo()
    mongo.fail_next_commits = 1_000_000
    store = MongoRoomEventStore(mongo=mongo)

    with pytest.raises(OperationFailure):
        await store.append(**_event("a"))

    assert await store.latest_seq("room-1") == 0


@pytest.mark.integration
async def test_a_write_the_server_ended_before_its_commit_is_rerun(monkeypatch):
    """As when a write outlives ``transactionLifetimeLimitSeconds``."""
    commit = AsyncIOMotorClientSession.commit_transaction
    commits = []

    async def first_ended_by_the_server(session):
        commits.append(session)
        if len(commits) == 1:
            await session.client.admin.command(
                {"killSessions": [{"id": session.session_id["id"]}]}
            )
        await commit(session)

    async with core_mongo("replica_set") as mongo:
        store = MongoRoomEventStore(mongo=mongo)
        await store.ensure_indexes()
        monkeypatch.setattr(
            AsyncIOMotorClientSession, "commit_transaction", first_ended_by_the_server
        )

        assert (await store.append(**_event("a"))).room_seq == 1
        assert len(commits) == 2
        assert await _rows(store) == [(1, "a")]
        assert await store.latest_seq("room-1") == 1


@pytest.mark.integration
@pytest.mark.parametrize("command", ["findAndModify", "insert", "commitTransaction"])
async def test_a_cancel_leaves_no_half_write(monkeypatch, command):
    """The driver's thread sends a command although its caller was canceled; one
    that it sends after the abort would be a write of its own."""
    loop = asyncio.get_running_loop()
    reached, release = asyncio.Event(), threading.Event()
    send = ClientSession._apply_to
    abort = AsyncIOMotorClientSession.abort_transaction

    def held(session, document, *args, **kwargs):
        if command in document:
            loop.call_soon_threadsafe(reached.set)
            release.wait(10)
        return send(session, document, *args, **kwargs)

    async def aborted_first(session):
        await abort(session)
        release.set()
        await asyncio.sleep(0.2)

    async with core_mongo("replica_set") as mongo:
        store = MongoRoomEventStore(mongo=mongo)
        await store.ensure_indexes()
        monkeypatch.setattr(ClientSession, "_apply_to", held)
        monkeypatch.setattr(
            AsyncIOMotorClientSession, "abort_transaction", aborted_first
        )

        write = asyncio.create_task(store.append(**_event("a")))
        await asyncio.wait_for(reached.wait(), 10)
        write.cancel()
        await asyncio.sleep(0.2)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await write

        assert await _rows(store) == [(1, "a")]
        assert (await store.append(**_event("b"))).room_seq == 2


async def test_a_cancel_does_not_wait_for_a_write_that_hangs(monkeypatch):
    monkeypatch.setattr("delivery.room_events._CANCEL_SECONDS", 0.05)
    store = MongoRoomEventStore(mongo=FakeMongo())
    monkeypatch.setattr(store, "_write", lambda *_args: asyncio.sleep(5))

    write = asyncio.create_task(store.append(**_event("a")))
    await asyncio.sleep(0)
    write.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(write, 1)


def _unstored(caplog) -> list[tuple[str, str, str, str]]:
    return [
        (r.stage, r.event_type, r.conversation_id, r.error_type)
        for r in caplog.records
        if r.getMessage() == "delivery_failed"
    ]


async def test_a_canceled_write_is_not_rerun(monkeypatch, caplog, mongo, store):
    """Its room may be deleted by then, and nobody waits for the event."""
    collection = type(mongo.collection("room_events").raw_collection)
    insert = collection.insert_one
    reached, release = asyncio.Event(), asyncio.Event()
    attempts = []

    async def first_conflicts(self, document, **kwargs):
        attempts.append(document["room_seq"])
        if len(attempts) == 1:
            reached.set()
            await release.wait()
            raise transient_error()
        return await insert(self, document, **kwargs)

    monkeypatch.setattr(collection, "insert_one", first_conflicts)

    write = asyncio.create_task(store.append(**_event("a")))
    await asyncio.wait_for(reached.wait(), 10)
    write.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await write
    await asyncio.sleep(0)

    assert attempts == [1]
    assert await _rows(store) == []
    assert await store.latest_seq("room-1") == 0
    expected = ("persist", "agent_response", "room-1", "OperationFailure")
    assert _unstored(caplog) == [expected]


@pytest.mark.integration
@pytest.mark.parametrize("stored", [True, False])
async def test_a_canceled_write_whose_commit_answer_is_lost(monkeypatch, stored):
    """Without a rerun the number and its event are still stored together, or
    neither is."""
    lost = AutoReconnect("connection closed")
    lost._add_error_label("UnknownTransactionCommitResult")
    commit = AsyncIOMotorClientSession.commit_transaction
    abort = AsyncIOMotorClientSession.abort_transaction
    reached, release = asyncio.Event(), asyncio.Event()
    commits = []

    async def first_answer_lost(session):
        commits.append(session)
        if len(commits) > 1:
            return await commit(session)
        reached.set()
        await release.wait()
        await (commit if stored else abort)(session)
        raise lost

    async with core_mongo("replica_set") as mongo:
        store = MongoRoomEventStore(mongo=mongo)
        await store.ensure_indexes()
        monkeypatch.setattr(
            AsyncIOMotorClientSession, "commit_transaction", first_answer_lost
        )

        write = asyncio.create_task(store.append(**_event("a")))
        await asyncio.wait_for(reached.wait(), 10)
        write.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await write

        assert len(commits) == 1
        rows = [(1, "a")] if stored else []
        assert await _rows(store) == rows
        assert await store.latest_seq("room-1") == len(rows)
        assert (await store.append(**_event("b"))).room_seq == len(rows) + 1


async def test_a_write_that_outlives_its_canceled_caller(monkeypatch, caplog):
    """The loop keeps only a weak reference to a task."""
    monkeypatch.setattr("delivery.room_events._CANCEL_SECONDS", 0.01)
    store = MongoRoomEventStore(mongo=FakeMongo())
    answers = []

    async def hangs(*_args):
        answer = asyncio.get_running_loop().create_future()
        answers.append(weakref.ref(answer))
        await answer

    monkeypatch.setattr(store, "_write", hangs)

    write = asyncio.create_task(store.append(**_event("a")))
    await asyncio.sleep(0.01)
    write.cancel()
    with pytest.raises(asyncio.CancelledError):
        await write
    del write
    await asyncio.sleep(0.01)
    gc.collect()

    answer = answers[0]()
    assert answer is not None, "the write was dropped before it ended"
    answer.set_exception(WriteError("PRIVATE_WRITE_SENTINEL", code=121))
    del answer
    await asyncio.sleep(0.01)
    gc.collect()

    expected = ("persist", "agent_response", "room-1", "WriteError")
    assert _unstored(caplog) == [expected]
    assert "never retrieved" not in caplog.text
    assert "PRIVATE_WRITE_SENTINEL" not in caplog.text


async def test_a_repeated_write_returns_the_first_one(store):
    first = await store.append(**_event("a"))
    await store.append(**_event("b"))

    assert await store.append(**_event("a")) == first
    assert await store.latest_seq("room-1") == 2


async def test_one_event_written_twice_at_once_is_stored_once(store):
    first, second = await asyncio.gather(
        store.append(**_event("a")), store.append(**_event("a"))
    )

    assert first == second == RoomEventAppend(room_seq=1, room_event_id="a")
    assert await _rows(store) == [(1, "a")]
    assert await store.latest_seq("room-1") == 1


async def test_an_id_that_another_room_holds_is_an_error(store):
    await store.append(**_event("a", room="room-2"))

    with pytest.raises(DuplicateKeyError):
        await store.append(**_event("a"))

    assert await store.latest_seq("room-1") == 0


@pytest.mark.integration
@pytest.mark.parametrize(
    "lost",
    [
        WTimeoutError("waiting for replication timed out", code=64),
        AutoReconnect("connection closed"),
    ],
    ids=["write_concern_timeout", "connection_lost"],
)
async def test_an_event_whose_commit_answer_is_lost_is_stored_once(monkeypatch, lost):
    """The commit took effect, but the driver only says that it cannot tell."""
    lost._add_error_label("UnknownTransactionCommitResult")
    commit = AsyncIOMotorClientSession.commit_transaction
    commits = []

    async def first_answer_lost(session):
        await commit(session)
        commits.append(session)
        if len(commits) == 1:
            raise lost

    async with core_mongo("replica_set") as mongo:
        store = MongoRoomEventStore(mongo=mongo)
        await store.ensure_indexes()
        monkeypatch.setattr(
            AsyncIOMotorClientSession, "commit_transaction", first_answer_lost
        )

        assert (await store.append(**_event("a"))).room_seq == 1
        assert (await store.append(**_event("b"))).room_seq == 2
        assert await _rows(store) == [(1, "a"), (2, "b")]


async def test_a_log_with_skipped_rows_still_loads(mongo, store):
    """Older releases filled a number that no event took with such a row."""
    await store.append(**_event("a"))
    await mongo.collection("room_events").insert_one(
        {
            "_id": "skip:room-1:2",
            "room_id": "room-1",
            "room_seq": 2,
            "kind": "skipped",
            "event_id": None,
            "parent_event_id": None,
            "run_id": None,
            "ts": None,
            "payload_public": {},
            "persist_state": "settled",
        }
    )
    await mongo.collection("room_event_seq").update_one(
        {"_id": "room-1"}, {"$set": {"seq": 2, "healed_through": 2}}
    )

    assert (await store.append(**_event("b"))).room_seq == 3

    replayed = await store.read_range("room-1")
    assert [record["room_seq"] for record in replayed] == [1, 3]
    snapshot = await SnapshotService(store=store).snapshot("room-1", force=True)
    assert snapshot["room_seq"] == 3
    assert [message["message_id"] for message in snapshot["messages"]] == ["a", "b"]


async def test_the_counter_collection_exists_before_the_first_append(mongo, store):
    """MongoDB before 4.4 cannot create a collection inside a transaction."""
    if isinstance(mongo, FakeMongo):
        assert "_id_" in await mongo.collection("room_event_seq").index_information()
        return
    database = mongo.collection("room_event_seq").raw_collection.database
    assert "room_event_seq" in await database.list_collection_names()
    # A second start asks again without error.
    await store.ensure_indexes()


@pytest.mark.asyncio
async def test_room_event_startup_fails_closed_when_unique_index_creation_fails(
    monkeypatch,
):
    from container import _create_ready_room_event_store

    async def fail_indexes(_self):
        raise DuplicateKeyError("duplicate room sequence rows")

    monkeypatch.setattr(MongoRoomEventStore, "ensure_indexes", fail_indexes)

    with pytest.raises(DuplicateKeyError, match="duplicate room sequence rows"):
        await _create_ready_room_event_store(mongo=FakeMongo())


@pytest.mark.asyncio
async def test_room_sequence_index_is_unique_and_migration_safe():
    mongo = FakeMongo()
    await MongoRoomEventStore(mongo=mongo).ensure_indexes()

    indexes = await mongo.collection("room_events").index_information()
    assert indexes["room_id_seq_unique"] == {
        "key": [("room_id", 1), ("room_seq", 1)],
        "name": "room_id_seq_unique",
        "unique": True,
    }


class _DeletingCollection:
    def __init__(self, deleted: int) -> None:
        self.raw_collection = self
        self.deletes: list[tuple[str, dict]] = []
        self._deleted = deleted

    async def delete_many(self, query):
        self.deletes.append(("many", query))
        return self._deleted

    async def delete_one(self, query):
        self.deletes.append(("one", query))
        return True


@pytest.mark.asyncio
async def test_mongo_store_deletes_a_rooms_events_and_its_sequence():
    events = _DeletingCollection(4)
    seq = _DeletingCollection(1)
    mongo = SimpleNamespace(
        collection=lambda name: events if name == "room_events" else seq
    )
    store = MongoRoomEventStore(mongo=mongo)

    assert await store.delete_room("room-1") == 4

    assert events.deletes == [("many", {"room_id": "room-1"})]
    assert seq.deletes == [("one", {"_id": "room-1"})]


@pytest.mark.asyncio
async def test_in_memory_store_deletes_only_that_rooms_events():
    store = InMemoryRoomEventStore()
    for room in ("room-1", "room-1", "room-2"):
        await store.append(
            conversation_id=room, kind="run_event", payload_public=_payload(room)
        )

    assert await store.delete_room("room-1") == 2

    assert await store.read_range("room-1") == []
    assert await store.latest_seq("room-1") == 0
    assert len(await store.read_range("room-2")) == 1
