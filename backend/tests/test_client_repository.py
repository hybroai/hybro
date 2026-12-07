"""MongoClientRepository against a mocked collection adapter."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from pymongo import ReturnDocument

from client.models import ClientRecord, TokenRequirement
from client.repository import CLIENT_INDEXES, MongoClientRepository

NOW = datetime(2026, 11, 20, tzinfo=UTC)


def _record(**overrides) -> ClientRecord:
    values = {
        "client_id": "client_1",
        "name": "CI bot",
        "token_hash": "a" * 64,
        "token_last4": "wxyz",
        "created_at": NOW,
        "updated_at": NOW,
    }
    values.update(overrides)
    return ClientRecord(**values)


def _repository() -> tuple[MongoClientRepository, MagicMock]:
    collection = MagicMock()
    collection.insert_one = AsyncMock(return_value="id")
    collection.find_one = AsyncMock(return_value=None)
    collection.find_one_and_update = AsyncMock(return_value=None)
    collection.find = AsyncMock(return_value=[])
    collection.update_one = AsyncMock(return_value=True)
    collection.create_index = AsyncMock(return_value="idx")
    names: list[str] = []
    mongo = SimpleNamespace(collection=lambda name: names.append(name) or collection)
    repository = MongoClientRepository(mongo)
    assert names == ["clients", "client_settings"]
    return repository, collection


async def test_indexes_make_ids_and_token_hashes_unique():
    repository, collection = _repository()

    await repository.ensure_indexes()

    calls = {
        call.kwargs["name"]: (call.args[0], call.kwargs)
        for call in collection.create_index.await_args_list
    }
    assert calls["client_id_unique"][0] == [("client_id", 1)]
    assert calls["client_id_unique"][1]["unique"] is True
    keys, options = calls["client_token_hash_unique"]
    assert keys == [("token_hash", 1)]
    assert options["unique"] is True
    assert options["partialFilterExpression"] == {"token_hash": {"$type": "string"}}
    assert len(CLIENT_INDEXES) == 2


async def test_insert_get_and_lookup_by_hash():
    repository, collection = _repository()
    record = _record()

    await repository.insert(record)
    collection.find_one.return_value = record.model_dump()
    by_hash = await repository.get_by_token_hash("a" * 64)
    by_id = await repository.get("client_1")

    assert collection.insert_one.await_args.args[0]["client_id"] == "client_1"
    assert by_hash == by_id == record
    queries = [call.args[0] for call in collection.find_one.await_args_list]
    assert queries == [{"token_hash": "a" * 64}, {"client_id": "client_1"}]


async def test_update_live_only_skips_a_revoked_client():
    repository, collection = _repository()

    assert await repository.update("client_1", {"name": "x"}, live_only=True) is None

    query, update = collection.find_one_and_update.await_args.args
    assert query == {"client_id": "client_1", "revoked_at": None}
    assert update == {"$set": {"name": "x"}}
    assert (
        collection.find_one_and_update.await_args.kwargs["return_document"]
        == ReturnDocument.AFTER
    )


async def test_list_by_ids_queries_only_those_ids():
    repository, collection = _repository()
    collection.find.return_value = [_record().model_dump()]

    found = await repository.list_by_ids(["client_1", "client_2"])

    assert [r.client_id for r in found] == ["client_1"]
    assert collection.find.await_args.args[0] == {
        "client_id": {"$in": ["client_1", "client_2"]}
    }


async def test_touch_sets_last_use():
    repository, collection = _repository()
    await repository.touch("client_1", NOW, "mcp")
    collection.update_one.assert_awaited_once_with(
        {"client_id": "client_1"},
        {"$set": {"last_used_at": NOW, "last_used_via": "mcp"}},
    )


async def test_seed_requirement_inserts_only_when_absent():
    repository, collection = _repository()
    stored = {"required": False, "started_off": True, "updated_at": NOW}
    collection.find_one_and_update = AsyncMock(return_value=stored)
    seed = TokenRequirement(required=True, started_off=False, updated_at=NOW)

    result = await repository.seed_requirement(seed)

    query, update = collection.find_one_and_update.await_args.args
    assert query == {"_id": "token_requirement"}
    # An existing document wins: the seed is only $setOnInsert.
    assert update == {"$setOnInsert": seed.model_dump()}
    assert collection.find_one_and_update.await_args.kwargs["upsert"] is True
    assert result == TokenRequirement(**stored)


async def test_get_and_set_requirement():
    repository, collection = _repository()
    assert await repository.get_requirement() is None
    assert collection.find_one.await_args.args[0] == {"_id": "token_requirement"}

    stored = {"required": True, "started_off": True, "updated_at": NOW}
    collection.find_one_and_update = AsyncMock(return_value=stored)
    result = await repository.set_requirement(True, NOW)

    query, update = collection.find_one_and_update.await_args.args
    assert query == {"_id": "token_requirement"}
    assert update == {"$set": {"required": True, "updated_at": NOW}}
    assert "upsert" not in collection.find_one_and_update.await_args.kwargs
    assert result == TokenRequirement(**stored)


async def test_the_managed_by_field_is_stored_and_read_back():
    repository, collection = _repository()
    managed = _record(client_id="hybro_orchestrator", managed_by="hybro")

    await repository.insert(managed)
    collection.find_one.return_value = managed.model_dump()
    found = await repository.get("hybro_orchestrator")

    assert collection.insert_one.await_args.args[0]["managed_by"] == "hybro"
    assert found is not None and found.managed_by == "hybro"
    # A record stored before the field existed reads as not managed.
    old = _record().model_dump()
    old.pop("managed_by", None)
    collection.find_one.return_value = old
    found = await repository.get("client_1")
    assert found is not None and found.managed_by is None


async def test_insert_if_absent_maps_a_duplicate_key_to_false():
    from pymongo.errors import DuplicateKeyError

    repository, collection = _repository()
    record = _record(client_id="hybro_orchestrator", managed_by="hybro")

    assert await repository.insert_if_absent(record) is True
    assert collection.insert_one.await_args.args[0]["client_id"] == (
        "hybro_orchestrator"
    )
    collection.insert_one.side_effect = DuplicateKeyError("dup")
    assert await repository.insert_if_absent(record) is False
