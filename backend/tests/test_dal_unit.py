from types import SimpleNamespace
from typing import get_type_hints
from unittest.mock import AsyncMock, MagicMock

import pytest

from common.protocols import MongoChangeStream


class FakeMongoChangeStream:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration


@pytest.mark.asyncio
async def test_mongo_collection_adapter_maps_basic_operations():
    from dal.mongo.client import MongoCollectionAdapter

    collection = MagicMock()
    collection.find_one = AsyncMock(return_value={"_id": "1"})
    collection.insert_one = AsyncMock(return_value=SimpleNamespace(inserted_id="id1"))
    collection.insert_many = AsyncMock(
        return_value=SimpleNamespace(inserted_ids=["id1", "id2"])
    )
    collection.update_one = AsyncMock(
        return_value=SimpleNamespace(modified_count=0, upserted_id="up1")
    )
    collection.update_many = AsyncMock(return_value=SimpleNamespace(modified_count=2))
    collection.delete_one = AsyncMock(return_value=SimpleNamespace(deleted_count=1))
    collection.delete_many = AsyncMock(return_value=SimpleNamespace(deleted_count=3))
    collection.count_documents = AsyncMock(return_value=4)
    collection.create_index = AsyncMock(return_value="idx")
    collection.index_information = AsyncMock(return_value={"idx": {}})
    collection.drop_index = AsyncMock()
    watcher = FakeMongoChangeStream()
    collection.watch.return_value = watcher

    adapter = MongoCollectionAdapter(collection)

    assert await adapter.find_one({"a": 1}) == {"_id": "1"}
    assert await adapter.insert_one({"a": 1}) == "id1"
    assert await adapter.insert_many([{"a": 1}, {"a": 2}]) == ["id1", "id2"]
    assert await adapter.update_one({"a": 1}, {"$set": {"b": 2}}, upsert=True) is True
    assert await adapter.update_many({"a": 1}, {"$set": {"b": 2}}) == 2
    assert await adapter.delete_one({"a": 1}) is True
    assert await adapter.delete_many({"a": 1}) == 3
    assert await adapter.count({"a": 1}) == 4
    assert await adapter.create_index([("a", 1)], unique=True) == "idx"
    assert await adapter.index_information() == {"idx": {}}
    await adapter.drop_index("idx")
    async with adapter.watch() as stream:
        assert stream is watcher

    hints = get_type_hints(MongoCollectionAdapter.watch)
    assert hints["return"] is MongoChangeStream


@pytest.mark.asyncio
async def test_mongo_collection_adapter_replace_reports_matched_identical_document():
    from dal.mongo.client import MongoCollectionAdapter

    collection = MagicMock()
    collection.replace_one = AsyncMock(
        return_value=SimpleNamespace(
            matched_count=1,
            modified_count=0,
            upserted_id=None,
        )
    )
    adapter = MongoCollectionAdapter(collection)

    assert await adapter.replace_one({"_id": "same"}, {"_id": "same"}) is True


@pytest.mark.asyncio
async def test_mongo_collection_adapter_replace_reports_unmatched_document():
    from dal.mongo.client import MongoCollectionAdapter

    collection = MagicMock()
    collection.replace_one = AsyncMock(
        return_value=SimpleNamespace(
            matched_count=0,
            modified_count=0,
            upserted_id=None,
        )
    )
    adapter = MongoCollectionAdapter(collection)

    assert await adapter.replace_one({"_id": "missing"}, {"_id": "missing"}) is False


@pytest.mark.asyncio
async def test_mongo_collection_adapter_materializes_find_and_aggregate():
    from dal.mongo.client import MongoCollectionAdapter

    find_cursor = MagicMock()
    find_cursor.sort.return_value = find_cursor
    find_cursor.skip.return_value = find_cursor
    find_cursor.limit.return_value = find_cursor
    find_cursor.to_list = AsyncMock(return_value=[{"a": 1}])

    aggregate_cursor = MagicMock()
    aggregate_cursor.to_list = AsyncMock(return_value=[{"total": 2}])

    collection = MagicMock()
    collection.find.return_value = find_cursor
    collection.aggregate.return_value = aggregate_cursor

    adapter = MongoCollectionAdapter(collection)

    result = await adapter.find(
        {"a": 1},
        projection={"a": 1},
        sort=[("a", -1)],
        skip=5,
        limit=10,
    )
    aggregate = await adapter.aggregate([{"$match": {"a": 1}}])

    assert result == [{"a": 1}]
    assert aggregate == [{"total": 2}]
    collection.find.assert_called_once_with({"a": 1}, projection={"a": 1})
    find_cursor.sort.assert_called_once_with([("a", -1)])
    find_cursor.skip.assert_called_once_with(5)
    find_cursor.limit.assert_called_once_with(10)
    find_cursor.to_list.assert_awaited_once_with(length=10)
    aggregate_cursor.to_list.assert_awaited_once_with(length=None)


@pytest.mark.asyncio
async def test_mongo_collection_adapter_find_without_limit_returns_every_document():
    """No implicit cap: a list that grows past 1000 must not be cut off."""
    from dal.mongo.client import MongoCollectionAdapter

    find_cursor = MagicMock()
    find_cursor.to_list = AsyncMock(return_value=[])
    collection = MagicMock()
    collection.find.return_value = find_cursor

    await MongoCollectionAdapter(collection).find({"a": 1})

    find_cursor.limit.assert_not_called()
    find_cursor.to_list.assert_awaited_once_with(length=None)


@pytest.mark.asyncio
async def test_ensure_runtime_indexes_uses_mongo_dal_specs():
    from container import ensure_runtime_indexes

    collections: dict[str, MagicMock] = {}

    def _collection(name: str):
        if name not in collections:
            collection = MagicMock()
            collection.create_index = AsyncMock(return_value=f"{name}_idx")
            collection.index_information = AsyncMock(return_value={})
            collection.drop_index = AsyncMock()
            collection.aggregate = AsyncMock(return_value=[])
            collection.find_one = AsyncMock(return_value=None)
            collection.update_one = AsyncMock(return_value=True)
            collections[name] = collection
        return collections[name]

    mongo = MagicMock()
    mongo.collection.side_effect = _collection
    collections["agents"] = _collection("agents")
    collections["agents"].index_information.return_value = {
        "unique_normalized_url": {
            "partialFilterExpression": {"normalized_url": {"$exists": True}}
        }
    }

    await ensure_runtime_indexes(mongo=mongo)

    assert set(collections) >= {
        "agent_capability_issues",
        "agent_groups",
        "agents",
        "migration_markers",
        "room_agent_messages",
        "room_user_messages",
        "room_quotes",
    }
    assert not {"runs", "run_events"} & set(collections)
    assert not {"orchestration_runs", "orchestration_run_events"} & set(collections)
    collections["agents"].drop_index.assert_awaited_once_with("unique_normalized_url")
    assert _has_create_index(
        collections["agents"],
        [("normalized_url", 1)],
        unique=True,
        name="unique_normalized_url",
        partialFilterExpression={"normalized_url": {"$type": "string"}},
    )
    assert _has_create_index(
        collections["agents"],
        [
            ("agent_card.name", "text"),
            ("agent_card.skills.name", "text"),
            ("agent_card.skills.tags", "text"),
            ("agent_card.description", "text"),
            ("agent_card.skills.description", "text"),
        ],
        unique=False,
        name="agent_lexical_text",
        weights={
            "agent_card.name": 10,
            "agent_card.skills.name": 8,
            "agent_card.skills.tags": 6,
            "agent_card.description": 3,
            "agent_card.skills.description": 3,
        },
    )
    assert _has_create_index(
        collections["agent_groups"],
        [("group_id", 1)],
        unique=True,
        name="agent_group_id_unique",
    )
    assert not {"conversation_content", "room_memories"} & set(collections)
    assert "cancelled_messages" not in collections
    task_index_names = {
        call.kwargs.get("name")
        for call in collections["room_agent_messages"].create_index.call_args_list
    }
    assert not task_index_names & {
        "has_task_tracking_sparse",
        "task_updated_state_sparse",
        "task_created_state_sparse",
        "user_task_state_sparse",
        "room_task_created_sparse",
    }
    assert _has_create_index(
        collections["room_agent_messages"],
        [("message_id", 1)],
        unique=True,
        name="room_agent_message_id_unique",
    )
    assert _has_create_index(
        collections["room_user_messages"],
        [("message_id", 1)],
        unique=True,
        name="room_user_message_id_unique",
    )
    assert _has_create_index(
        collections["room_user_messages"],
        [("room_id", 1), ("client_request_id", 1)],
        unique=True,
        name="room_user_client_request_id_unique",
        partialFilterExpression={
            "room_id": {"$type": "string"},
            "client_request_id": {"$type": "string"},
        },
    )
    assert collections["room_user_messages"].aggregate.await_count == 7
    assert collections["room_agent_messages"].aggregate.await_count == 2
    assert _has_create_index(
        collections["room_user_messages"],
        [("room_id", 1), ("timeline_sort_us", -1), ("message_id", -1)],
        unique=False,
        name="room_user_timeline_desc",
    )
    assert _has_create_index(
        collections["room_agent_messages"],
        [("room_id", 1), ("timeline_sort_us", -1), ("message_id", -1)],
        unique=False,
        name="room_agent_timeline_desc",
    )
    marker_update = collections["migration_markers"].update_one.await_args
    assert marker_update.args[0] == {"_id": "room_timeline_sort_keys_v1"}
    assert marker_update.kwargs == {"upsert": True}
    assert all(
        call.args[0][-1] == {"$limit": 5}
        for call in collections["room_user_messages"].aggregate.await_args_list
    )
    invalid_client_pipeline = (
        collections["room_user_messages"].aggregate.await_args_list[3].args[0]
    )
    assert "$strLenCP" in repr(invalid_client_pipeline)
    assert "128" in repr(invalid_client_pipeline)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "critical_index_name",
    [
        "room_user_message_id_unique",
        "room_user_client_request_id_unique",
        "room_agent_message_id_unique",
        "room_user_timeline_desc",
        "room_agent_timeline_desc",
    ],
)
async def test_ensure_runtime_indexes_raises_for_critical_unique_index_failures(
    critical_index_name: str,
):
    from container import ensure_runtime_indexes

    collections: dict[str, MagicMock] = {}

    def _collection(name: str):
        if name not in collections:
            collection = MagicMock()

            async def create_index(_keys, **kwargs):
                if kwargs.get("name") == critical_index_name:
                    raise ValueError("index failure")
                return f"{name}_idx"

            collection.create_index = AsyncMock(side_effect=create_index)
            collection.index_information = AsyncMock(return_value={})
            collection.drop_index = AsyncMock()
            collection.aggregate = AsyncMock(return_value=[])
            collection.find_one = AsyncMock(return_value=None)
            collection.update_one = AsyncMock(return_value=True)
            collections[name] = collection
        return collections[name]

    mongo = MagicMock()
    mongo.collection.side_effect = _collection

    with pytest.raises(RuntimeError, match="Critical index creation failed"):
        await ensure_runtime_indexes(mongo=mongo)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failed_check_index", "expected_error"),
    [
        (0, "duplicate non-empty message_id"),
        (1, "missing, null, non-string, or empty message_id"),
        (2, "duplicate \\(room_id, normalized client_request_id\\)"),
        (3, "invalid or non-normalized client_request_id"),
        (4, "missing, null, non-string, or empty room_id"),
    ],
)
async def test_user_message_index_readiness_blocks_historical_conflicts(
    failed_check_index: int,
    expected_error: str,
):
    from conversation.repository.indexes import (
        ensure_user_message_indexes as _ensure_user_message_indexes,
    )

    collection = MagicMock()
    responses = [[], [], [], [], []]
    responses[failed_check_index] = [
        {
            "message_id": "message-duplicate",
            "room_id": "room-1",
            "client_request_id": "request-1",
            "occurrences": 2,
        }
    ]
    collection.aggregate = AsyncMock(side_effect=responses)
    collection.create_index = AsyncMock()
    mongo = MagicMock()
    mongo.collection.return_value = collection

    with pytest.raises(RuntimeError, match=expected_error):
        await _ensure_user_message_indexes(mongo)

    collection.create_index.assert_not_awaited()
    assert collection.aggregate.await_count == 5


@pytest.mark.asyncio
async def test_user_message_index_readiness_passes_then_creates_both_indexes():
    from conversation.repository.indexes import (
        ensure_user_message_indexes as _ensure_user_message_indexes,
    )

    collection = MagicMock()
    collection.aggregate = AsyncMock(return_value=[])
    collection.create_index = AsyncMock(return_value="index")
    mongo = MagicMock()
    mongo.collection.return_value = collection

    await _ensure_user_message_indexes(mongo)

    assert collection.aggregate.await_count == 5
    assert _has_create_index(
        collection,
        [("message_id", 1)],
        unique=True,
        name="room_user_message_id_unique",
    )
    assert _has_create_index(
        collection,
        [("room_id", 1), ("client_request_id", 1)],
        unique=True,
        name="room_user_client_request_id_unique",
        partialFilterExpression={
            "room_id": {"$type": "string"},
            "client_request_id": {"$type": "string"},
        },
    )


@pytest.mark.asyncio
async def test_room_timeline_readiness_blocks_invalid_rows_before_indexes():
    from conversation.repository.indexes import (
        ensure_room_timeline_indexes as _ensure_room_timeline_indexes,
    )

    user_collection = MagicMock()
    user_collection.aggregate = AsyncMock(
        side_effect=[[], [{"message_id": "missing-timeline"}]]
    )
    user_collection.find_one = AsyncMock(return_value={"_id": "user-row"})
    user_collection.create_index = AsyncMock()
    agent_collection = MagicMock()
    agent_collection.aggregate = AsyncMock(return_value=[])
    agent_collection.find_one = AsyncMock(return_value=None)
    agent_collection.create_index = AsyncMock()
    mongo = MagicMock()
    mongo.collection.side_effect = lambda name: {
        "room_user_messages": user_collection,
        "room_agent_messages": agent_collection,
    }[name]

    with pytest.raises(RuntimeError, match="migrate_room_timeline_sort_keys"):
        await _ensure_room_timeline_indexes(mongo)

    pipeline = user_collection.aggregate.await_args.args[0]
    assert pipeline[-2] == {"$project": {"_id": 0, "message_id": 1}}
    assert pipeline[-1] == {"$limit": 5}
    user_collection.create_index.assert_not_awaited()
    agent_collection.create_index.assert_not_awaited()


@pytest.mark.asyncio
async def test_room_timeline_readiness_requires_final_audit_marker_for_existing_rows():
    from conversation.repository.indexes import (
        ensure_room_timeline_indexes as _ensure_room_timeline_indexes,
    )

    user_collection = MagicMock()
    user_collection.aggregate = AsyncMock(return_value=[])
    user_collection.find_one = AsyncMock(return_value={"_id": "user-row"})
    user_collection.create_index = AsyncMock()
    agent_collection = MagicMock()
    agent_collection.aggregate = AsyncMock(return_value=[])
    agent_collection.find_one = AsyncMock(return_value=None)
    agent_collection.create_index = AsyncMock()
    markers = MagicMock()
    markers.find_one = AsyncMock(return_value=None)
    mongo = MagicMock()
    mongo.collection.side_effect = lambda name: {
        "room_user_messages": user_collection,
        "room_agent_messages": agent_collection,
        "migration_markers": markers,
    }[name]

    with pytest.raises(RuntimeError, match="final migration audit"):
        await _ensure_room_timeline_indexes(mongo)

    markers.find_one.assert_awaited_once_with({"_id": "room_timeline_sort_keys_v1"})
    user_collection.create_index.assert_not_awaited()
    agent_collection.create_index.assert_not_awaited()


@pytest.mark.asyncio
async def test_room_timeline_readiness_rejects_legacy_marker_id_only_row():
    from conversation.repository.indexes import (
        ensure_room_timeline_indexes as _ensure_room_timeline_indexes,
    )

    user_collection = MagicMock()
    user_collection.aggregate = AsyncMock(return_value=[])
    user_collection.find_one = AsyncMock(return_value={"_id": "user-row"})
    user_collection.create_index = AsyncMock()
    agent_collection = MagicMock()
    agent_collection.aggregate = AsyncMock(return_value=[])
    agent_collection.find_one = AsyncMock(return_value=None)
    agent_collection.create_index = AsyncMock()
    markers = MagicMock()
    markers.find_one = AsyncMock(
        return_value={
            "marker_id": "room_timeline_sort_keys_v1",
            "version": 1,
            "status": "complete",
            "collections": {
                "room_user_messages": {"scanned": 1, "correct": 1},
                "room_agent_messages": {"scanned": 0, "correct": 0},
            },
        }
    )
    mongo = MagicMock()
    mongo.collection.side_effect = lambda name: {
        "room_user_messages": user_collection,
        "room_agent_messages": agent_collection,
        "migration_markers": markers,
    }[name]

    with pytest.raises(RuntimeError, match="final migration audit"):
        await _ensure_room_timeline_indexes(mongo)

    markers.find_one.assert_awaited_once_with({"_id": "room_timeline_sort_keys_v1"})
    user_collection.create_index.assert_not_awaited()
    agent_collection.create_index.assert_not_awaited()


@pytest.mark.asyncio
async def test_room_timeline_readiness_accepts_valid_final_audit_marker():
    from conversation.repository.indexes import (
        ensure_room_timeline_indexes as _ensure_room_timeline_indexes,
    )

    user_collection = MagicMock()
    user_collection.aggregate = AsyncMock(return_value=[])
    user_collection.find_one = AsyncMock(return_value={"_id": "user-row"})
    user_collection.create_index = AsyncMock(return_value="user-index")
    agent_collection = MagicMock()
    agent_collection.aggregate = AsyncMock(return_value=[])
    agent_collection.find_one = AsyncMock(return_value={"_id": "agent-row"})
    agent_collection.create_index = AsyncMock(return_value="agent-index")
    markers = MagicMock()
    markers.find_one = AsyncMock(
        return_value={
            "_id": "room_timeline_sort_keys_v1",
            "marker_id": "room_timeline_sort_keys_v1",
            "version": 1,
            "status": "complete",
            "collections": {
                "room_user_messages": {"scanned": 2, "correct": 2},
                "room_agent_messages": {"scanned": 1, "correct": 1},
            },
        }
    )
    mongo = MagicMock()
    mongo.collection.side_effect = lambda name: {
        "room_user_messages": user_collection,
        "room_agent_messages": agent_collection,
        "migration_markers": markers,
    }[name]

    await _ensure_room_timeline_indexes(mongo)

    assert _has_create_index(
        user_collection,
        [("room_id", 1), ("timeline_sort_us", -1), ("message_id", -1)],
        unique=False,
        name="room_user_timeline_desc",
    )
    assert _has_create_index(
        agent_collection,
        [("room_id", 1), ("timeline_sort_us", -1), ("message_id", -1)],
        unique=False,
        name="room_agent_timeline_desc",
    )


@pytest.mark.asyncio
async def test_room_timeline_readiness_requires_manual_identity_repair():
    from conversation.repository.indexes import (
        ensure_room_timeline_indexes as _ensure_room_timeline_indexes,
    )

    user_collection = MagicMock()
    user_collection.aggregate = AsyncMock(side_effect=[[{"message_id": None}], []])
    user_collection.find_one = AsyncMock(return_value={"_id": "user-row"})
    user_collection.create_index = AsyncMock()
    agent_collection = MagicMock()
    agent_collection.aggregate = AsyncMock(return_value=[])
    agent_collection.find_one = AsyncMock(return_value=None)
    agent_collection.create_index = AsyncMock()
    mongo = MagicMock()
    mongo.collection.side_effect = lambda name: {
        "room_user_messages": user_collection,
        "room_agent_messages": agent_collection,
    }[name]

    with pytest.raises(RuntimeError, match="manually repair"):
        await _ensure_room_timeline_indexes(mongo)

    user_collection.create_index.assert_not_awaited()
    agent_collection.create_index.assert_not_awaited()


def _has_create_index(collection: MagicMock, keys, **kwargs) -> bool:
    return any(
        call.args == (keys,) and call.kwargs == kwargs
        for call in collection.create_index.call_args_list
    )


@pytest.mark.asyncio
async def test_agent_text_index_is_ensured_when_normalized_url_index_is_current():
    from agent.repository import AgentMongoRepository

    collection = MagicMock()
    collection.index_information = AsyncMock(
        return_value={
            "unique_normalized_url": {
                "partialFilterExpression": {"normalized_url": {"$type": "string"}}
            }
        }
    )
    collection.create_index = AsyncMock()
    collection.drop_index = AsyncMock()
    mongo = MagicMock()
    mongo.collection.return_value = collection

    assert await AgentMongoRepository(mongo).ensure_indexes() is True
    collection.drop_index.assert_not_awaited()
    assert any(
        call.kwargs.get("name") == "agent_lexical_text"
        for call in collection.create_index.call_args_list
    )


@pytest.mark.asyncio
async def test_text_index_with_scalar_prefix_is_rebuilt_even_when_weights_match():
    from common.utils.mongo_indexes import ensure_text_index as _ensure_text_index

    collection = MagicMock()
    collection.index_information = AsyncMock(
        return_value={
            "turn_notes_text": {
                "key": [
                    ("room_id", 1),
                    ("_fts", "text"),
                    ("_ftsx", 1),
                ],
                "weights": {"content": 1},
            }
        }
    )
    collection.drop_index = AsyncMock()
    collection.create_index = AsyncMock()

    assert await _ensure_text_index(
        collection,
        name="turn_notes_text",
        weights={"content": 1},
    )

    collection.drop_index.assert_awaited_once_with("turn_notes_text")
    collection.create_index.assert_awaited_once_with(
        [("content", "text")],
        name="turn_notes_text",
        unique=False,
        weights={"content": 1},
    )


@pytest.mark.asyncio
async def test_agent_search_index_failure_is_reported():
    failed_name = "agent_lexical_text"
    from container import ensure_runtime_indexes

    collections: dict[str, MagicMock] = {}

    def _collection(name):
        if name not in collections:
            collection = MagicMock()
            collection.index_information = AsyncMock(return_value={})
            collection.drop_index = AsyncMock()

            async def create_index(_keys, **kwargs):
                if kwargs.get("name") == failed_name:
                    raise RuntimeError("index unavailable")
                return kwargs.get("name")

            collection.create_index = AsyncMock(side_effect=create_index)
            collection.aggregate = AsyncMock(return_value=[])
            collection.find_one = AsyncMock(return_value=None)
            collection.update_one = AsyncMock(return_value=True)
            collections[name] = collection
        return collections[name]

    mongo = MagicMock()
    mongo.collection.side_effect = _collection

    assert await ensure_runtime_indexes(mongo=mongo) == {
        "agent_search_index_ready": False,
        "diagnostics_store_ready": False,
    }


@pytest.mark.asyncio
async def test_mongo_collection_adapter_preserves_zero_limit():
    from dal.mongo.client import MongoCollectionAdapter

    find_cursor = MagicMock()
    find_cursor.limit.return_value = find_cursor
    find_cursor.to_list = AsyncMock(return_value=[])

    collection = MagicMock()
    collection.find.return_value = find_cursor

    adapter = MongoCollectionAdapter(collection)

    assert await adapter.find({}, limit=0) == []
    find_cursor.limit.assert_called_once_with(0)
    find_cursor.to_list.assert_awaited_once_with(length=0)


@pytest.mark.asyncio
async def test_mongo_collection_adapter_delegates_bulk_write():
    from dal.mongo.client import MongoCollectionAdapter

    collection = MagicMock()
    collection.bulk_write = AsyncMock(return_value="bulk-result")

    adapter = MongoCollectionAdapter(collection)

    result = await adapter.bulk_write(["op"], ordered=False)

    assert result == "bulk-result"
    collection.bulk_write.assert_awaited_once_with(["op"], ordered=False)


@pytest.mark.asyncio
async def test_mongo_collection_adapter_delegates_distinct():
    from dal.mongo.client import MongoCollectionAdapter

    collection = MagicMock()
    collection.distinct = AsyncMock(return_value=["room-1"])

    adapter = MongoCollectionAdapter(collection)

    result = await adapter.distinct("room_id", {"state": "running"})

    assert result == ["room-1"]
    collection.distinct.assert_awaited_once_with("room_id", {"state": "running"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hello", "expected"),
    [
        ({"setName": "rs0"}, True),
        ({"msg": "isdbgrid"}, True),
        ({"isWritablePrimary": True}, False),
    ],
)
async def test_mongo_dal_reports_transaction_support(hello, expected):
    from dal.mongo import MongoDALImpl

    client = MagicMock()
    client.admin.command = AsyncMock(return_value=hello)
    dal = MongoDALImpl(client=client)

    assert await dal.supports_transactions() is expected
    client.admin.command.assert_awaited_once_with("hello")


@pytest.mark.asyncio
async def test_a_server_without_hello_is_asked_is_master():
    """MongoDB before 4.2.10 has no ``hello``."""
    from pymongo.errors import OperationFailure

    from dal.mongo import MongoDALImpl

    client = MagicMock()
    client.admin.command = AsyncMock(
        side_effect=[
            OperationFailure("no such command: 'hello'", code=59),
            {"setName": "rs0"},
        ]
    )

    assert await MongoDALImpl(client=client).supports_transactions() is True
    assert [c.args for c in client.admin.command.await_args_list] == [
        ("hello",),
        ("isMaster",),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [13, 18, None])
async def test_a_probe_that_fails_says_why(code):
    """Not False: the start would then blame the replica set."""
    from pymongo.errors import OperationFailure, ServerSelectionTimeoutError

    from dal.mongo import MongoDALImpl

    error = (
        ServerSelectionTimeoutError("down")
        if code is None
        else OperationFailure("not authorized", code=code)
    )
    client = MagicMock()
    client.admin.command = AsyncMock(side_effect=error)

    with pytest.raises(type(error)):
        await MongoDALImpl(client=client).supports_transactions()
    client.admin.command.assert_awaited_once_with("hello")
    assert await MongoDALImpl().supports_transactions() is False
