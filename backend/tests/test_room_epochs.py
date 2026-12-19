"""The room epoch store in ``conversation`` and the in-memory one tests use."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest
from pymongo.errors import AutoReconnect, DuplicateKeyError, OperationFailure

from common.observability import events as E
from common.utils import mongo_indexes
from conversation.client_request_ids import SSEClientRequestIdResolver
from conversation.repository.room_epochs import (
    ROOM_EPOCHS_COLLECTION,
    MongoRoomEpochStore,
    RecoverableAdapterError,
    RoomEpoch,
    bind_room_epoch_store,
    ensure_room_epoch_indexes,
    require_room_epoch_store,
    reset_room_epoch_store,
)
from tests._in_memory_mongo import InMemoryCollection
from tests._kept_helpers import NOW, InMemoryRoomEpochStore


def _mongo_store() -> tuple[MongoRoomEpochStore, InMemoryCollection]:
    raw = InMemoryCollection(ROOM_EPOCHS_COLLECTION)
    return MongoRoomEpochStore(raw), raw


@pytest.fixture(params=["mongo", "memory"])
def store(request):
    if request.param == "mongo":
        return _mongo_store()[0]
    return InMemoryRoomEpochStore()


async def test_an_epoch_rises_and_a_creation_replays(store):
    outcome, first = await store.activate("room-1", "create-1", activated_at=NOW)
    assert outcome == "accepted" and first.epoch == 1
    assert (await store.activate("room-1", "create-1", activated_at=NOW))[0] == (
        "replayed"
    )
    assert (await store.activate("room-1", "other", activated_at=NOW))[0] == (
        "conflict"
    )
    assert (await store.deactivate("room-1", 1, "delete-1", deactivated_at=NOW))[
        0
    ] == "accepted"
    assert (await store.activate("room-1", "create-1", activated_at=NOW))[0] == (
        "conflict"
    )
    outcome, second = await store.activate("room-1", "create-2", activated_at=NOW)
    assert outcome == "accepted"
    assert (second.epoch, second.high_water_mark) == (2, 2)


async def test_reads_and_checks_follow_the_active_row(store):
    assert await store.read("room-1") is None
    assert await store.read_active("room-1") is None
    await store.activate("room-1", "create-1", activated_at=NOW)
    assert (await store.read_active("room-1")).epoch == 1
    assert await store.verify_active("room-1", 1)

    await store.deactivate("room-1", 1, "delete-1", deactivated_at=NOW)

    assert await store.read_active("room-1") is None
    assert (await store.read("room-1")).deletion_id == "delete-1"
    assert not await store.verify_active("room-1", 1)
    assert await store.verify_cleanup_epoch("room-1", 1, "delete-1")
    assert not await store.verify_cleanup_epoch("room-1", 1, "other")


async def test_a_deactivation_replays_and_refuses_another_epoch(store):
    await store.activate("room-1", "create-1", activated_at=NOW)
    assert (await store.deactivate("room-1", 2, "delete-1", deactivated_at=NOW))[
        0
    ] == "conflict"
    await store.deactivate("room-1", 1, "delete-1", deactivated_at=NOW)

    assert (await store.deactivate("room-1", 1, "delete-1", deactivated_at=NOW))[
        0
    ] == "replayed"
    assert (await store.deactivate("room-1", 1, "other", deactivated_at=NOW))[
        0
    ] == "conflict"


async def test_the_row_keeps_its_stored_shape():
    store, raw = _mongo_store()
    await store.activate("room-1", "create-1", activated_at=NOW)

    (document,) = raw.documents
    assert {key: value for key, value in document.items() if key != "_id"} == {
        "schema_version": 1,
        "room_id": "room-1",
        "epoch": 1,
        "high_water_mark": 1,
        "active": True,
        "creation_id": "create-1",
        "deletion_id": None,
        "updated_at": NOW,
    }


async def test_a_naive_stored_date_reads_as_utc():
    store, raw = _mongo_store()
    await store.activate("room-1", "create-1", activated_at=NOW)
    raw.documents[0]["updated_at"] = NOW.replace(tzinfo=None)

    assert (await store.read("room-1")).updated_at == NOW


class _DuplicateAfterUpsert(InMemoryCollection):
    """A racing creation wins the upsert; ours sees a duplicate key."""

    async def replace_one(self, query, replacement, *, upsert=False, **kwargs):
        if upsert:
            await super().replace_one(query, replacement, upsert=True)
            raise DuplicateKeyError("raced")
        return await super().replace_one(query, replacement, upsert=upsert)


async def test_a_lost_upsert_race_of_the_same_creation_replays():
    store = MongoRoomEpochStore(_DuplicateAfterUpsert(ROOM_EPOCHS_COLLECTION))

    outcome, epoch = await store.activate("room-1", "create-1", activated_at=NOW)

    assert outcome == "replayed"
    assert epoch.active and epoch.creation_id == "create-1"


class _Failing(InMemoryCollection):
    def __init__(self, error: Exception) -> None:
        super().__init__(ROOM_EPOCHS_COLLECTION)
        self.error = error

    async def find_one(self, query, *args, **kwargs):
        raise self.error


async def test_a_transient_mongo_error_is_recoverable():
    store = MongoRoomEpochStore(_Failing(AutoReconnect("down")))

    with pytest.raises(RecoverableAdapterError):
        await store.read("room-1")


async def test_another_mongo_error_is_raised_as_is():
    store = MongoRoomEpochStore(_Failing(OperationFailure("bad")))

    with pytest.raises(OperationFailure):
        await store.read("room-1")


async def test_the_index_step_creates_the_unique_room_index():
    raw = InMemoryCollection(ROOM_EPOCHS_COLLECTION)
    created: list[dict] = []

    async def create_index(keys, **kwargs):
        created.append({"keys": list(keys), **kwargs})
        return await InMemoryCollection.create_index(raw, keys, **kwargs)

    raw.create_index = create_index
    mongo = SimpleNamespace(collection=lambda name: {ROOM_EPOCHS_COLLECTION: raw}[name])

    await ensure_room_epoch_indexes(mongo)

    assert created == [
        {"keys": [("room_id", 1)], "unique": True, "name": "room_epoch_room_unique"},
        {
            "keys": [("room_id", 1), ("high_water_mark", -1)],
            "unique": False,
            "name": "room_epoch_high_water",
        },
    ]
    store = MongoRoomEpochStore(raw)
    await store.activate("room-1", "create-1", activated_at=NOW)
    with pytest.raises(DuplicateKeyError):
        await raw.insert_one({"room_id": "room-1"})


def test_the_bound_store_is_bound_reset_and_required():
    reset_room_epoch_store()
    with pytest.raises(RuntimeError, match="has not been bound"):
        require_room_epoch_store()
    first, second = _mongo_store()[0], _mongo_store()[0]

    bind_room_epoch_store(first)
    assert require_room_epoch_store() is first
    bind_room_epoch_store(second)
    assert require_room_epoch_store() is second
    reset_room_epoch_store()
    with pytest.raises(RuntimeError):
        require_room_epoch_store()


def test_a_stored_row_with_conversation_id_loads():
    epoch = RoomEpoch.model_validate(
        {
            "conversation_id": "room-1",
            "epoch": 1,
            "high_water_mark": 1,
            "active": True,
            "creation_id": "c",
            "updated_at": NOW,
        }
    )

    assert epoch.model_dump()["room_id"] == "room-1"


class _Messages:
    def __init__(self) -> None:
        self.asked: list[str] = []

    async def resolve_client_request_id_for_message_id(self, message_id: str):
        self.asked.append(message_id)
        return f"request-of-{message_id}"


async def test_the_resolver_prefers_the_given_request_id():
    messages = _Messages()
    resolver = SSEClientRequestIdResolver(messages)

    assert await resolver.resolve_client_request_id("m-1", "given") == "given"
    assert await resolver.resolve_client_request_id(None, None) is None
    assert await resolver.resolve_client_request_id("m-1", None) == "request-of-m-1"
    assert messages.asked == ["m-1"]


# -- Lost replies and races (ported from the old store's operational tests) ----


class _Operational:
    """A collection whose next ``replace_one`` can raise, after or before
    it writes."""

    def __init__(self, *, replace_error=None, write_before_error=False):
        self.values: list[dict] = []
        self.replace_error = replace_error
        self.write_before_error = write_before_error

    async def find_one(self, query):
        return next(
            (deepcopy(value) for value in self.values if _matches(value, query)), None
        )

    async def replace_one(self, query, document, *, upsert=False):
        matched = next(
            (i for i, value in enumerate(self.values) if _matches(value, query)), None
        )
        writes = self.replace_error is None or self.write_before_error
        if matched is not None and writes:
            self.values[matched] = deepcopy(document)
        elif matched is None and upsert and writes:
            self.values.append(deepcopy(document))
        if self.replace_error is not None:
            error, self.replace_error = self.replace_error, None
            raise error
        return SimpleNamespace(
            modified_count=int(matched is not None),
            upserted_id=1 if matched is None and upsert else None,
        )


def _matches(document, query):
    return all(document.get(key) == expected for key, expected in query.items())


class _ReadBarrier(_Operational):
    """Holds the first two reads that ``hold`` picks until both arrived."""

    def __init__(self, hold):
        super().__init__()
        self.hold = hold
        self.enabled = True
        self.reads = 0
        self.both_reading = asyncio.Event()
        self.release_reads = asyncio.Event()

    async def find_one(self, query):
        result = await super().find_one(query)
        if self.enabled and self.hold(query):
            self.reads += 1
            if self.reads == 2:
                self.both_reading.set()
            if self.reads <= 2:
                await self.release_reads.wait()
        return result


async def test_concurrent_same_activations_are_accepted_plus_replayed():
    collection = _ReadBarrier(lambda query: query == {"room_id": "room-1"})
    collection.enabled = False
    store = MongoRoomEpochStore(collection)
    _, first = await store.activate("room-1", "creation-0", activated_at=NOW)
    await store.deactivate("room-1", first.epoch, "deletion-0", deactivated_at=NOW)
    collection.enabled = True

    tasks = [
        asyncio.create_task(
            store.activate("room-1", "creation-1", activated_at=NOW + timedelta(s))
        )
        for s in (0, 1)
    ]
    await collection.both_reading.wait()
    collection.release_reads.set()
    outcomes = await asyncio.gather(*tasks)

    assert sorted(outcome for outcome, _ in outcomes) == ["accepted", "replayed"]
    # The identity is the creation, not the time.
    assert outcomes[0][1].updated_at == outcomes[1][1].updated_at


async def test_concurrent_same_deactivations_are_accepted_plus_replayed():
    collection = _ReadBarrier(
        lambda query: query.get("active") is True and query.get("room_id") == "room-1"
    )
    collection.enabled = False
    store = MongoRoomEpochStore(collection)
    _, active = await store.activate("room-1", "create-1", activated_at=NOW)
    collection.enabled = True

    tasks = [
        asyncio.create_task(
            store.deactivate(
                "room-1", active.epoch, "delete-1", deactivated_at=NOW + timedelta(s)
            )
        )
        for s in (0, 1)
    ]
    await collection.both_reading.wait()
    collection.release_reads.set()
    outcomes = await asyncio.gather(*tasks)

    assert sorted(outcome for outcome, _ in outcomes) == ["accepted", "replayed"]
    # The replay reports the stored winner, not its own time.
    assert outcomes[0][1].updated_at == outcomes[1][1].updated_at


async def test_an_activation_whose_reply_was_lost_replays_or_raises():
    landed = MongoRoomEpochStore(
        _Operational(replace_error=AutoReconnect("lost"), write_before_error=True)
    )
    outcome, active = await landed.activate("room-1", "creation-1", activated_at=NOW)
    assert outcome == "replayed" and active.creation_id == "creation-1"

    missing = MongoRoomEpochStore(_Operational(replace_error=AutoReconnect("lost")))
    with pytest.raises(RecoverableAdapterError):
        await missing.activate("room-1", "creation-1", activated_at=NOW)


async def test_a_deactivation_whose_reply_was_lost_replays_or_raises():
    collection = _Operational()
    store = MongoRoomEpochStore(collection)
    _, active = await store.activate("room-1", "create-1", activated_at=NOW)
    collection.replace_error = AutoReconnect("lost")
    collection.write_before_error = True
    outcome, tombstone = await store.deactivate(
        "room-1", active.epoch, "delete-1", deactivated_at=NOW
    )
    assert outcome == "replayed"
    assert tombstone.active is False and tombstone.deletion_id == "delete-1"

    collection = _Operational()
    store = MongoRoomEpochStore(collection)
    _, active = await store.activate("room-1", "create-1", activated_at=NOW)
    collection.replace_error = AutoReconnect("lost")
    with pytest.raises(RecoverableAdapterError):
        await store.deactivate("room-1", active.epoch, "delete-1", deactivated_at=NOW)


class _OtherCreationWins(InMemoryCollection):
    """Another creation upserts first; ours sees a duplicate key."""

    async def replace_one(self, query, replacement, *, upsert=False, **kwargs):
        if upsert:
            await super().replace_one(
                query, {**replacement, "creation_id": "other"}, upsert=True
            )
            raise DuplicateKeyError("raced")
        return await super().replace_one(query, replacement, upsert=upsert)


async def test_a_lost_upsert_race_of_another_creation_conflicts():
    store = MongoRoomEpochStore(_OtherCreationWins(ROOM_EPOCHS_COLLECTION))

    outcome, winner = await store.activate("room-1", "create-1", activated_at=NOW)

    assert outcome == "conflict"
    assert winner.creation_id == "other"


@pytest.mark.parametrize("label", ["RetryableWriteError", "TransientTransactionError"])
async def test_a_labelled_mongo_error_is_recoverable(label):
    error = OperationFailure("labelled")
    error._add_error_label(label)
    store = MongoRoomEpochStore(_Failing(error))

    with pytest.raises(RecoverableAdapterError):
        await store.read("room-1")


async def test_a_failed_unique_index_stops_the_start():
    async def create_index(keys, **kwargs):
        raise OperationFailure("cannot build")

    raw = SimpleNamespace(create_index=create_index)
    mongo = SimpleNamespace(collection=lambda name: raw)

    with pytest.raises(RuntimeError):
        await ensure_room_epoch_indexes(mongo)


async def test_a_failed_second_index_is_only_logged(monkeypatch):
    built: list[str] = []
    logged: list[tuple] = []
    monkeypatch.setattr(
        mongo_indexes.logger,
        "emit",
        lambda event, **fields: logged.append((event, fields)),
    )

    async def create_index(keys, **kwargs):
        if kwargs["name"] == "room_epoch_high_water":
            raise OperationFailure("cannot build")
        built.append(kwargs["name"])

    raw = SimpleNamespace(create_index=create_index)
    mongo = SimpleNamespace(collection=lambda name: raw)

    await ensure_room_epoch_indexes(mongo)

    assert built == ["room_epoch_room_unique"]
    assert [
        (event, fields["index_name"], fields["critical"]) for event, fields in logged
    ] == [(E.INDEX_CREATION_FAILED, "room_epoch_high_water", False)]
