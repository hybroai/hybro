"""MongoSessionRepository against a mocked collection adapter."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from session.models import SessionRecord, SessionStepRecord
from session.repository.mongo import (
    _OBSOLETE_INDEXES,
    SESSION_INDEXES,
    SESSION_STEP_INDEXES,
    MongoSessionRepository,
)
from tests.fakes.mongo_collection import FakeMongo

NOW = datetime(2026, 10, 14, tzinfo=UTC)


def _record(**overrides) -> SessionRecord:
    values = {
        "session_id": "sess-1",
        "owner_user_id": "owner-1",
        "client_label": "Buyer agent",
        "client_id": "client_ci",
        "creation_request_id": "cr-1",
        "opened_at": NOW,
        "last_activity_at": NOW,
    }
    values.update(overrides)
    return SessionRecord(**values)


def _mock_collection() -> MagicMock:
    collection = MagicMock()
    collection.insert_one = AsyncMock(return_value="id")
    collection.find_one = AsyncMock(return_value=None)
    collection.find_one_and_update = AsyncMock(return_value=None)
    collection.find = AsyncMock(return_value=[])
    collection.create_index = AsyncMock(return_value="idx")
    collection.index_information = AsyncMock(return_value={"_id_": {}})
    collection.drop_index = AsyncMock(return_value=None)
    return collection


def _repository() -> tuple[MongoSessionRepository, MagicMock]:
    """The repository with the sessions collection mocked; steps apart."""
    collection = _mock_collection()
    steps = _mock_collection()
    mongo = SimpleNamespace(
        collection=lambda name: collection if name == "sessions" else steps
    )
    return MongoSessionRepository(mongo), collection


@pytest.mark.asyncio
async def test_ensure_indexes_creates_partial_unique_creation_index():
    repository, collection = _repository()

    await repository.ensure_indexes()

    calls = {
        call.kwargs["name"]: (call.args[0], call.kwargs)
        for call in collection.create_index.await_args_list
    }
    assert calls["session_id_unique"] == (
        [("session_id", 1)],
        {"name": "session_id_unique", "unique": True},
    )
    # One session per owner, client and creation request.
    keys, options = calls["session_client_creation_request"]
    assert keys == [
        ("owner_user_id", 1),
        ("client_id", 1),
        ("creation_request_id", 1),
    ]
    assert options["unique"] is True
    # A session stored before the rename has no client_id and stays outside.
    assert options["partialFilterExpression"] == {
        "creation_request_id": {"$type": "string"},
        "client_id": {"$type": "string"},
    }
    assert calls["session_owner_status_activity"][0] == [
        ("owner_user_id", 1),
        ("status", 1),
        ("last_activity_at", -1),
    ]
    # The sweep reads the closes still pending, oldest first.
    keys, options = calls["session_close_pending"]
    assert keys == [("close_pending_at", 1)]
    assert options["partialFilterExpression"] == {"close_pending_at": {"$type": "date"}}
    assert len(SESSION_INDEXES) == 6
    collection.drop_index.assert_not_awaited()


@pytest.mark.asyncio
async def test_ensure_indexes_drops_the_per_owner_creation_index_first():
    repository, collection = _repository()
    collection.index_information.return_value = {
        "_id_": {},
        "session_creation_request": {"unique": True},
    }
    order: list[str] = []
    collection.drop_index.side_effect = lambda name: order.append(f"drop {name}")
    collection.create_index.side_effect = lambda keys, **kw: order.append(kw["name"])

    await repository.ensure_indexes()

    # While the old index stands, client B reusing A's request id would collide.
    assert order[0] == "drop session_creation_request"
    assert "session_client_creation_request" in order


def test_the_index_from_before_the_client_rename_is_obsolete():
    assert "session_source_creation_request" in _OBSOLETE_INDEXES
    assert "session_creation_request" in _OBSOLETE_INDEXES
    assert "session_source_creation_request" not in {
        index["name"] for index in SESSION_INDEXES
    }


@pytest.mark.asyncio
async def test_ensure_indexes_drops_the_index_keyed_on_source_id_first():
    repository, collection = _repository()
    collection.index_information.return_value = {
        "_id_": {},
        "session_source_creation_request": {"unique": True},
    }
    order: list[str] = []
    collection.drop_index.side_effect = lambda name: order.append(f"drop {name}")
    collection.create_index.side_effect = lambda keys, **kw: order.append(kw["name"])

    await repository.ensure_indexes()

    assert order[0] == "drop session_source_creation_request"
    assert order[1:] == [index["name"] for index in SESSION_INDEXES]


def test_a_session_stored_before_the_rename_reads_without_a_client():
    doc = _record().model_dump()
    del doc["client_id"]
    doc["source_id"] = "client_ci"

    record = SessionRecord.model_validate(doc)

    assert record.client_id is None


@pytest.mark.asyncio
async def test_reserve_inserts_a_new_record():
    repository, collection = _repository()
    record = _record()

    stored = await repository.reserve(record)

    assert stored == record
    inserted = collection.insert_one.await_args.args[0]
    assert inserted["session_id"] == "sess-1"
    assert inserted["conversation_id"] is None
    assert inserted["status"] == "open"


@pytest.mark.asyncio
async def test_reserve_returns_existing_record_on_duplicate_creation_request():
    repository, collection = _repository()
    existing = _record(session_id="sess-existing", conversation_id="conv-1")
    collection.insert_one.side_effect = DuplicateKeyError("dup")
    collection.find_one.return_value = existing.model_dump()

    stored = await repository.reserve(_record(session_id="sess-new"))

    assert stored.session_id == "sess-existing"
    assert collection.find_one.await_args.args[0] == {
        "owner_user_id": "owner-1",
        "client_id": "client_ci",
        "creation_request_id": "cr-1",
    }


@pytest.mark.asyncio
async def test_reserve_reraises_duplicate_without_a_matching_record():
    repository, collection = _repository()
    collection.insert_one.side_effect = DuplicateKeyError("dup")

    with pytest.raises(DuplicateKeyError):
        await repository.reserve(_record())


@pytest.mark.asyncio
async def test_set_conversation_writes_only_when_unset():
    repository, collection = _repository()
    collection.find_one_and_update.return_value = _record(
        conversation_id="conv-1"
    ).model_dump()

    stored = await repository.set_conversation_if_unset("sess-1", "conv-1")

    assert stored.conversation_id == "conv-1"
    query, update = collection.find_one_and_update.await_args.args
    assert query == {
        "session_id": "sess-1",
        "conversation_id": None,
        "deleting_at": None,
    }
    assert update == {"$set": {"conversation_id": "conv-1"}}
    assert (
        collection.find_one_and_update.await_args.kwargs["return_document"]
        is ReturnDocument.AFTER
    )


@pytest.mark.asyncio
async def test_set_conversation_loser_reads_the_winner():
    repository, collection = _repository()
    collection.find_one_and_update.return_value = None
    collection.find_one.return_value = _record(
        conversation_id="conv-winner"
    ).model_dump()

    stored = await repository.set_conversation_if_unset("sess-1", "conv-loser")

    assert stored.conversation_id == "conv-winner"


@pytest.mark.asyncio
async def test_mark_closed_updates_fields():
    repository, collection = _repository()
    collection.find_one_and_update.return_value = _record().model_dump()

    await repository.mark_closed("sess-1", NOW)

    query, update = collection.find_one_and_update.await_args.args
    # Only an open session is closed, so a second close reads None.
    assert query == {"session_id": "sess-1", "status": "open"}
    assert update == {
        "$set": {
            "status": "closed",
            "closed_at": NOW,
            "last_activity_at": NOW,
            "close_pending_at": NOW,
        },
        "$inc": {"close_epoch": 1},
    }


@pytest.mark.asyncio
async def test_mark_closed_of_a_closed_session_is_none_and_keeps_its_time():
    repository, _mongo = await _fake_repository()
    first = await repository.mark_closed("sess-1", NOW)

    second = await repository.mark_closed("sess-1", NOW + timedelta(minutes=1))

    assert first is not None and first.close_pending_at == NOW
    assert second is None
    stored = await repository.get("sess-1")
    assert stored is not None and stored.closed_at == NOW


@pytest.mark.asyncio
async def test_clear_close_pending_clears_the_marker_only():
    repository, _mongo = await _fake_repository()
    closed = await repository.mark_closed("sess-1", NOW)
    assert closed is not None and closed.close_epoch == 1
    # A mark written since, even at the same time, has a new epoch and stays.
    await repository.mark_close_pending("sess-1", NOW)
    await repository.clear_close_pending("sess-1", expected=1)
    kept = await repository.get("sess-1")
    assert kept is not None
    assert kept.close_pending_at == NOW
    assert kept.close_epoch == 2

    await repository.clear_close_pending("sess-1", expected=2)

    stored = await repository.get("sess-1")
    assert stored is not None
    assert stored.close_pending_at is None
    assert stored.status == "closed"
    assert stored.closed_at == NOW


@pytest.mark.asyncio
async def test_closes_pending_query_implies_the_partial_index_filter():
    repository, collection = _repository()

    await repository.closes_pending(before=NOW, limit=5)

    query = collection.find.await_args.args[0]
    assert query == {
        "status": "closed",
        "close_pending_at": {"$type": "date", "$lte": NOW},
    }
    assert collection.find.await_args.kwargs["limit"] == 5


@pytest.mark.asyncio
async def test_mark_close_pending_sets_the_marker_of_a_closed_session_only():
    repository, _mongo = await _fake_repository()
    later = NOW + timedelta(minutes=2)

    await repository.mark_close_pending("sess-1", later)
    stored = await repository.get("sess-1")
    assert stored is not None and stored.close_pending_at is None

    await repository.mark_closed("sess-1", NOW)
    await repository.clear_close_pending("sess-1", expected=1)
    await repository.mark_close_pending("sess-1", later)
    stored = await repository.get("sess-1")
    assert stored is not None and stored.close_pending_at == later


@pytest.mark.asyncio
async def test_closes_pending_reads_old_pending_closes_oldest_first_and_bounded():
    mongo = FakeMongo()
    repository = MongoSessionRepository(mongo)
    await repository.ensure_indexes()
    for index, minutes in enumerate([3, 1, 2, 10]):
        await repository.reserve(
            _record(session_id=f"sess-{index}", creation_request_id=f"cr-{index}")
        )
        await repository.mark_closed(f"sess-{index}", NOW + timedelta(minutes=minutes))
    await repository.reserve(_record(session_id="sess-open", creation_request_id="o"))
    await repository.reserve(_record(session_id="sess-done", creation_request_id="d"))
    await repository.mark_closed("sess-done", NOW)
    await repository.clear_close_pending("sess-done", expected=1)

    pending = await repository.closes_pending(
        before=NOW + timedelta(minutes=5), limit=2
    )

    assert [r.session_id for r in pending] == ["sess-1", "sess-2"]
    everything = await repository.closes_pending(
        before=NOW + timedelta(minutes=5), limit=50
    )
    assert [r.session_id for r in everything] == ["sess-1", "sess-2", "sess-0"]


# -- Steps --------------------------------------------------------------------


def _step(**overrides) -> SessionStepRecord:
    values = {
        "session_id": "sess-1",
        "step_id": "cr-1",
        "user_message_id": "msg-1",
        "agent_id": "agent-1",
        "client_id": "client_ci",
        "sent_at": NOW,
        "event_seq": 7,
    }
    values.update(overrides)
    return SessionStepRecord(**values)


async def _fake_repository() -> tuple[MongoSessionRepository, FakeMongo]:
    mongo = FakeMongo()
    repository = MongoSessionRepository(mongo)
    await repository.ensure_indexes()
    await repository.reserve(_record())
    return repository, mongo


@pytest.mark.asyncio
async def test_ensure_indexes_creates_the_step_indexes():
    mongo = FakeMongo()

    await MongoSessionRepository(mongo).ensure_indexes()

    indexes = mongo.collection("session_steps").indexes
    assert indexes["session_step_unique"]["key"] == [("session_id", 1), ("step_id", 1)]
    assert indexes["session_step_unique"]["unique"] is True
    assert indexes["session_step_order"]["key"] == [
        ("session_id", 1),
        ("sent_at", 1),
        ("_id", 1),
    ]
    assert "unique" not in indexes["session_step_order"]
    assert [index["name"] for index in SESSION_STEP_INDEXES] == [
        "session_step_unique",
        "session_step_order",
        "session_step_open_hold",
        "session_step_open_hold_message",
        "session_step_hold_pending",
    ]


@pytest.mark.asyncio
async def test_record_step_inserts_the_step_and_moves_the_activity_forward():
    repository, mongo = await _fake_repository()
    later = NOW + timedelta(seconds=5)

    written = await repository.record_step(_step(sent_at=later))

    assert written.created is True
    assert written.step == _step(sent_at=later)
    assert written.session is not None
    assert written.session.last_activity_at == later
    [row] = mongo.collection("session_steps").rows
    assert {key: value for key, value in row.items() if key != "_id"} == (
        _step(sent_at=later).model_dump(exclude={"hold"})
    )


@pytest.mark.asyncio
async def test_record_step_never_moves_the_activity_back():
    repository, _mongo = await _fake_repository()
    await repository.mark_closed("sess-1", NOW + timedelta(minutes=1))

    written = await repository.record_step(_step(sent_at=NOW))

    assert written.session is not None
    assert written.session.last_activity_at == NOW + timedelta(minutes=1)


@pytest.mark.asyncio
async def test_record_step_of_a_recorded_step_keeps_the_first_write():
    repository, mongo = await _fake_repository()
    await repository.record_step(_step())

    written = await repository.record_step(
        _step(user_message_id="msg-other", event_seq=0, sent_at=NOW + timedelta(1))
    )

    # A concurrent send of the same request recorded it first.
    assert written.created is False
    assert written.step == _step()
    assert written.session is not None
    assert written.session.last_activity_at == NOW
    assert len(mongo.collection("session_steps").rows) == 1


@pytest.mark.asyncio
async def test_record_step_that_loses_the_unique_index_reads_the_winner():
    repository, mongo = await _fake_repository()
    steps = mongo.collection("session_steps")
    real_update = steps.update_one

    async def racing_update(query, update, **kwargs):
        # A concurrent upsert of the same step lands first.
        await real_update(query, update, **kwargs)
        raise DuplicateKeyError("dup")

    steps.update_one = racing_update  # type: ignore[method-assign]

    written = await repository.record_step(_step())

    assert written.created is False
    assert written.step == _step()


@pytest.mark.asyncio
async def test_steps_read_oldest_first_and_one_by_id():
    repository, _mongo = await _fake_repository()
    await repository.record_step(_step(step_id="cr-2", sent_at=NOW + timedelta(1)))
    await repository.record_step(_step(step_id="cr-1", sent_at=NOW))
    await repository.record_step(
        _step(session_id="sess-other", step_id="cr-3", sent_at=NOW)
    )

    steps = await repository.steps("sess-1")
    latest = await repository.latest_step("sess-1")

    assert [step.step_id for step in steps] == ["cr-1", "cr-2"]
    assert latest is not None and latest.step_id == "cr-2"
    assert (await repository.step("sess-1", "cr-2")) == steps[1]
    assert await repository.step("sess-1", "cr-3") is None
    assert await repository.latest_step("sess-none") is None


@pytest.mark.asyncio
async def test_steps_with_the_same_send_time_read_in_insert_order():
    repository, _mongo = await _fake_repository()
    await repository.record_step(_step(step_id="cr-b"))
    await repository.record_step(_step(step_id="cr-a"))

    steps = await repository.steps("sess-1")
    latest = await repository.latest_step("sess-1")

    assert [step.step_id for step in steps] == ["cr-b", "cr-a"]
    assert latest is not None and latest.step_id == "cr-a"


@pytest.mark.asyncio
async def test_steps_read_back_from_mongo_are_utc_aware():
    repository, mongo = await _fake_repository()
    await repository.record_step(_step())
    mongo.collection("session_steps").rows[0]["sent_at"] = datetime(2026, 10, 14)

    [step] = await repository.steps("sess-1")

    assert step.sent_at.tzinfo is UTC


@pytest.mark.asyncio
async def test_a_new_record_stores_no_request_list():
    repository, mongo = await _fake_repository()

    [row] = mongo.collection("sessions").rows

    for field in (
        "requests",
        "last_client_request_id",
        "last_user_message_id",
        "last_accepted_agent_id",
        "last_send_event_seq",
    ):
        assert field not in row


@pytest.mark.asyncio
async def test_list_for_owner_sorts_by_activity():
    repository, collection = _repository()
    collection.find.return_value = [_record().model_dump()]

    records = await repository.list_for_owner("owner-1", 50)

    assert [r.session_id for r in records] == ["sess-1"]
    assert collection.find.await_args.args[0] == {
        "owner_user_id": "owner-1",
        "deleting_at": None,
    }
    assert collection.find.await_args.kwargs["sort"] == [("last_activity_at", -1)]
    assert collection.find.await_args.kwargs["limit"] == 50


@pytest.mark.asyncio
async def test_list_open_conversations_reads_every_open_session():
    repository, collection = _repository()
    collection.find.return_value = [
        {"session_id": "sess-1", "conversation_id": "conv-1"},
        {"session_id": "sess-2", "conversation_id": "conv-2"},
    ]

    rooms = await repository.list_open_conversations("owner-1")

    assert rooms == {"conv-1": "sess-1", "conv-2": "sess-2"}
    assert collection.find.await_args.args[0] == {
        "owner_user_id": "owner-1",
        "status": "open",
        "conversation_id": {"$type": "string"},
    }
    # Not capped: a waiting session must never fall off this read.
    assert "limit" not in collection.find.await_args.kwargs


@pytest.mark.asyncio
async def test_records_read_back_from_mongo_are_utc_aware():
    # Mongo returns naive datetimes; serialized without a zone, browsers read
    # them as local time.
    repository, collection = _repository()
    naive = datetime(2026, 10, 15, 5, 3, 19)
    collection.find.return_value = [
        {
            **_record().model_dump(),
            "opened_at": naive,
            "last_activity_at": naive,
            "closed_at": naive,
        }
    ]

    [record] = await repository.list_for_owner("owner-1", 50)

    assert record.opened_at == naive.replace(tzinfo=UTC)
    assert record.last_activity_at.tzinfo is UTC
    assert record.closed_at is not None and record.closed_at.tzinfo is UTC
    assert record.model_dump(mode="json")["opened_at"] == "2026-10-15T05:03:19Z"


@pytest.mark.asyncio
async def test_a_second_write_of_a_step_repairs_an_activity_the_first_missed():
    repository, mongo = await _fake_repository()
    sessions = mongo.collection("sessions")
    real = sessions.find_one_and_update
    later = NOW + timedelta(seconds=5)

    async def fail(*args, **kwargs):
        raise RuntimeError("connection lost")

    sessions.find_one_and_update = fail  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        await repository.record_step(_step(sent_at=later))
    sessions.find_one_and_update = real  # type: ignore[method-assign]

    retry = await repository.record_step(_step(sent_at=NOW + timedelta(seconds=9)))

    assert retry.created is False
    assert retry.step.sent_at == later
    assert retry.session is not None
    assert retry.session.last_activity_at == later


@pytest.mark.asyncio
async def test_steps_read_every_step_in_bounded_pages(monkeypatch):
    repository, mongo = await _fake_repository()
    monkeypatch.setattr("session.repository.mongo._STEP_PAGE", 2)
    for index, offset in enumerate([0, 0, 0, 1, 2]):
        await repository.record_step(
            _step(step_id=f"cr-{index}", sent_at=NOW + timedelta(seconds=offset))
        )
    collection = mongo.collection("session_steps")
    real_find = collection.find
    limits: list[int | None] = []

    async def find(query, **kwargs):
        limits.append(kwargs.get("limit"))
        return await real_find(query, **kwargs)

    collection.find = find  # type: ignore[method-assign]

    steps = await repository.steps("sess-1")

    assert [step.step_id for step in steps] == [f"cr-{n}" for n in range(5)]
    assert limits == [2, 2, 2]


@pytest.mark.asyncio
async def test_active_steps_read_run_triggers_and_steps_within_the_grace(monkeypatch):
    repository, mongo = await _fake_repository()
    monkeypatch.setattr("session.repository.mongo._STEP_PAGE", 2)
    for index, offset in enumerate([0, 10, 20, 30, 40]):
        await repository.record_step(
            _step(
                step_id=f"cr-{index}",
                user_message_id=f"msg-{index}",
                sent_at=NOW + timedelta(seconds=offset),
            )
        )
    await repository.record_step(
        _step(session_id="sess-other", step_id="cr-x", user_message_id="msg-0")
    )
    collection = mongo.collection("session_steps")
    real_find = collection.find
    limits: list[int | None] = []

    async def find(query, **kwargs):
        limits.append(kwargs.get("limit"))
        return await real_find(query, **kwargs)

    collection.find = find  # type: ignore[method-assign]

    active = await repository.active_steps(
        "sess-1",
        user_message_ids=["msg-0", "msg-2"],
        sent_since=NOW + timedelta(seconds=30),
    )

    assert [step.step_id for step in active] == ["cr-0", "cr-2", "cr-3", "cr-4"]
    assert limits == [2, 2, 2]


@pytest.mark.asyncio
async def test_mark_step_canceled_sets_the_time_once():
    repository, _mongo = await _fake_repository()
    await repository.record_step(_step())
    later = NOW + timedelta(seconds=9)

    first = await repository.mark_step_canceled("sess-1", "cr-1", NOW)
    second = await repository.mark_step_canceled("sess-1", "cr-1", later)

    assert first is not None and first.client_canceled_at == NOW
    assert second is not None and second.client_canceled_at == NOW
    stored = await repository.step("sess-1", "cr-1")
    assert stored is not None and stored.client_canceled_at == NOW


@pytest.mark.asyncio
async def test_mark_step_canceled_of_an_unknown_step_is_none():
    repository, mongo = await _fake_repository()
    await repository.record_step(_step())

    assert await repository.mark_step_canceled("sess-1", "cr-9", NOW) is None
    assert await repository.mark_step_canceled("sess-2", "cr-1", NOW) is None
    assert len(mongo.collection("session_steps").rows) == 1


@pytest.mark.asyncio
async def test_a_canceled_step_reads_back_utc_aware():
    repository, mongo = await _fake_repository()
    await repository.record_step(_step())
    await repository.mark_step_canceled("sess-1", "cr-1", NOW)
    mongo.collection("session_steps").rows[0]["client_canceled_at"] = datetime(
        2026, 10, 14
    )

    stored = await repository.step("sess-1", "cr-1")

    assert stored is not None and stored.client_canceled_at is not None
    assert stored.client_canceled_at.tzinfo is UTC


@pytest.mark.asyncio
async def test_set_title_names_only_a_session_without_one():
    repository, _mongo = await _fake_repository()

    named = await repository.set_title_if_unset("sess-1", "Trip")
    kept = await repository.set_title_if_unset("sess-1", "Other")

    assert named is not None and named.title == "Trip"
    assert kept is not None and kept.title == "Trip"
    assert await repository.set_title_if_unset("sess-gone", "Trip") is None


@pytest.mark.asyncio
async def test_a_record_from_before_the_open_was_opened_by_a_send():
    repository, mongo = await _fake_repository()
    [row] = mongo.collection("sessions").rows
    row.pop("opened_without_step")

    record = await repository.get("sess-1")

    assert record is not None and record.opened_without_step is False


# -- Delete -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ensure_indexes_creates_the_delete_pending_index():
    repository, collection = _repository()

    await repository.ensure_indexes()

    calls = {
        call.kwargs["name"]: (call.args[0], call.kwargs)
        for call in collection.create_index.await_args_list
    }
    keys, options = calls["session_delete_pending"]
    assert keys == [("deleting_at", 1)]
    assert options["partialFilterExpression"] == {"deleting_at": {"$type": "date"}}


@pytest.mark.asyncio
async def test_mark_deleting_keeps_the_first_time():
    repository, _mongo = await _fake_repository()
    later = NOW + timedelta(minutes=2)

    first = await repository.mark_deleting("sess-1", NOW)
    second = await repository.mark_deleting("sess-1", later)

    assert first is not None and first.deleting_at == NOW
    assert second is not None and second.deleting_at == NOW
    assert await repository.mark_deleting("sess-gone", NOW) is None


@pytest.mark.asyncio
async def test_mark_delete_pending_moves_only_a_deleting_session():
    repository, _mongo = await _fake_repository()
    later = NOW + timedelta(minutes=2)

    await repository.mark_delete_pending("sess-1", later)
    stored = await repository.get("sess-1")
    assert stored is not None and stored.deleting_at is None

    await repository.mark_deleting("sess-1", NOW)
    await repository.mark_delete_pending("sess-1", later)
    stored = await repository.get("sess-1")
    assert stored is not None and stored.deleting_at == later


@pytest.mark.asyncio
async def test_deletes_pending_reads_old_deletes_oldest_first_and_bounded():
    mongo = FakeMongo()
    repository = MongoSessionRepository(mongo)
    await repository.ensure_indexes()
    for index, minutes in enumerate([3, 1, 2, 10]):
        await repository.reserve(
            _record(session_id=f"sess-{index}", creation_request_id=f"cr-{index}")
        )
        await repository.mark_deleting(
            f"sess-{index}", NOW + timedelta(minutes=minutes)
        )
    await repository.reserve(_record(session_id="sess-kept", creation_request_id="k"))

    pending = await repository.deletes_pending(
        before=NOW + timedelta(minutes=5), limit=2
    )

    assert [r.session_id for r in pending] == ["sess-1", "sess-2"]


@pytest.mark.asyncio
async def test_deletes_pending_query_implies_the_partial_index_filter():
    repository, collection = _repository()

    await repository.deletes_pending(before=NOW, limit=5)

    assert collection.find.await_args.args[0] == {
        "deleting_at": {"$type": "date", "$lte": NOW}
    }
    assert collection.find.await_args.kwargs["limit"] == 5


@pytest.mark.asyncio
async def test_delete_removes_the_steps_and_the_record_only():
    repository, mongo = await _fake_repository()
    await repository.reserve(_record(session_id="sess-2", creation_request_id="cr-2"))
    await repository.record_step(_step())
    await repository.record_step(_step(session_id="sess-2"))

    await repository.delete("sess-1")

    assert await repository.get("sess-1") is None
    assert await repository.steps("sess-1") == []
    assert await repository.get("sess-2") is not None
    assert len(await repository.steps("sess-2")) == 1


@pytest.mark.asyncio
async def test_a_step_recorded_for_a_deleted_session_returns_no_session():
    repository, _mongo = await _fake_repository()
    await repository.delete("sess-1")

    written = await repository.record_step(_step())

    assert written.session is None


@pytest.mark.asyncio
async def test_a_deleting_session_gets_no_container_and_is_not_listed():
    repository, mongo = await _fake_repository()
    await repository.mark_deleting("sess-1", NOW)

    current = await repository.set_conversation_if_unset("sess-1", "conv-1")
    listed = await repository.list_for_owner("owner-1")

    assert current is not None and current.conversation_id is None
    assert listed == []


def test_a_session_stored_without_agent_questions_reads_owner():
    doc = _record().model_dump()
    del doc["agent_questions"]

    record = SessionRecord.model_validate(doc)

    assert record.agent_questions == "owner"


@pytest.mark.asyncio
async def test_reserve_stores_the_agent_questions_value():
    repository, collection = _repository()

    await repository.reserve(_record(agent_questions="client"))

    inserted = collection.insert_one.await_args.args[0]
    assert inserted["agent_questions"] == "client"


# -- The owner's list by client ----------------------------------------------------


def test_the_fake_in_with_none_matches_a_missing_field_as_mongo_does():
    from tests.fakes.mongo_collection import matches

    assert matches({}, {"client_id": {"$in": ["no_token", None]}})
    assert matches({"client_id": None}, {"client_id": {"$in": [None]}})
    assert not matches({}, {"client_id": {"$in": ["no_token"]}})
    assert not matches({"client_id": "client_a"}, {"client_id": {"$in": [None]}})


async def _listed_repository() -> MongoSessionRepository:
    """Sessions of two clients, one of no client, and one stored before
    clients with no ``client_id`` key; newest last."""
    mongo = FakeMongo()
    repository = MongoSessionRepository(mongo)
    await repository.ensure_indexes()
    for index, client_id in enumerate(
        ["client_a", "client_b", "client_a", "no_token", None]
    ):
        await repository.reserve(
            _record(
                session_id=f"sess-{index}",
                client_id=client_id,
                creation_request_id=f"cr-{index}",
                conversation_id=f"conv-{index}",
                last_activity_at=NOW + timedelta(minutes=index),
            )
        )
    mongo.collection("sessions").rows.append(
        {
            **_record(
                session_id="sess-old",
                creation_request_id=None,
                conversation_id="conv-old",
                last_activity_at=NOW + timedelta(minutes=10),
            ).model_dump(exclude={"client_id"}),
            "_id": 999,
        }
    )
    return repository


@pytest.mark.asyncio
async def test_list_for_owner_filters_by_client_newest_first():
    repository = await _listed_repository()

    listed = await repository.list_for_owner("owner-1", client_ids=["client_a"])

    assert [record.session_id for record in listed] == ["sess-2", "sess-0"]


@pytest.mark.asyncio
async def test_list_for_owner_of_no_token_lists_the_sessions_without_a_client():
    repository = await _listed_repository()

    listed = await repository.list_for_owner(
        "owner-1", 2, client_ids=["no_token", "client_b"]
    )
    everything = await repository.list_for_owner(
        "owner-1", client_ids=["no_token", "client_b"]
    )

    # A stored null and a missing key both count as "No token"; the limit holds.
    assert [record.session_id for record in listed] == ["sess-old", "sess-4"]
    assert [record.session_id for record in everything] == [
        "sess-old",
        "sess-4",
        "sess-3",
        "sess-1",
    ]


@pytest.mark.asyncio
async def test_list_for_owner_of_an_unknown_client_lists_none():
    repository = await _listed_repository()

    assert await repository.list_for_owner("owner-1", client_ids=["client_x"]) == []


@pytest.mark.asyncio
async def test_list_for_owner_query_names_the_clients_and_none_for_no_token():
    repository, collection = _repository()

    await repository.list_for_owner("owner-1", 101, client_ids=["no_token", "c_1"])

    assert collection.find.await_args.args[0] == {
        "owner_user_id": "owner-1",
        "deleting_at": None,
        "client_id": {"$in": ["no_token", "c_1", None]},
    }
    assert collection.find.await_args.kwargs["sort"] == [("last_activity_at", -1)]
    assert collection.find.await_args.kwargs["limit"] == 101


@pytest.mark.asyncio
async def test_list_open_conversations_filters_by_client():
    repository = await _listed_repository()

    assert await repository.list_open_conversations(
        "owner-1", client_ids=["client_a"]
    ) == {"conv-0": "sess-0", "conv-2": "sess-2"}
    assert await repository.list_open_conversations(
        "owner-1", client_ids=["no_token"]
    ) == {"conv-3": "sess-3", "conv-4": "sess-4", "conv-old": "sess-old"}
    assert len(await repository.list_open_conversations("owner-1")) == 6


@pytest.mark.asyncio
async def test_ensure_indexes_creates_the_owner_client_activity_index():
    mongo = FakeMongo()

    await MongoSessionRepository(mongo).ensure_indexes()

    index = mongo.collection("sessions").indexes["session_owner_client_activity"]
    assert index["key"] == [
        ("owner_user_id", 1),
        ("client_id", 1),
        ("last_activity_at", -1),
    ]
    assert "unique" not in index
    assert "partialFilterExpression" not in index


# -- The owner's step view: the newest, from a step, the count -----------------


async def _steps_repository(count: int, offsets: list[int] | None = None):
    repository, mongo = await _fake_repository()
    for index in range(count):
        offset = offsets[index] if offsets is not None else index
        await repository.record_step(
            _step(step_id=f"cr-{index}", sent_at=NOW + timedelta(seconds=offset))
        )
    # Another session's steps never count.
    await mongo.collection("session_steps").insert_one(
        _step(session_id="sess-other", step_id="cr-0").model_dump()
    )
    return repository, mongo


@pytest.mark.asyncio
async def test_newest_steps_read_the_newest_oldest_first():
    # cr-1 to cr-3 share one send time: _id keeps their insert order.
    repository, mongo = await _steps_repository(5, [0, 1, 1, 1, 2])

    newest = await repository.newest_steps("sess-1", 3)
    everything = await repository.newest_steps("sess-1", 50)

    assert [step.step_id for step in newest] == ["cr-2", "cr-3", "cr-4"]
    assert [step.step_id for step in everything] == [f"cr-{n}" for n in range(5)]
    assert newest[0] == await repository.step("sess-1", "cr-2")


@pytest.mark.asyncio
async def test_newest_steps_read_one_indexed_page_backwards():
    repository, collection = _repository()
    steps = _mock_collection()
    repository._steps = steps  # type: ignore[attr-defined]
    steps.find.return_value = [
        {**_step(step_id="cr-2").model_dump(), "_id": 2},
        {**_step(step_id="cr-1").model_dump(), "_id": 1},
    ]

    newest = await repository.newest_steps("sess-1", 2)

    assert [step.step_id for step in newest] == ["cr-1", "cr-2"]
    assert steps.find.await_args.args[0] == {"session_id": "sess-1"}
    assert steps.find.await_args.kwargs["sort"] == [("sent_at", -1), ("_id", -1)]
    assert steps.find.await_args.kwargs["limit"] == 2


@pytest.mark.asyncio
async def test_steps_since_read_the_anchor_and_every_later_step_in_pages(
    monkeypatch,
):
    monkeypatch.setattr("session.repository.mongo._STEP_PAGE", 2)
    # cr-1 to cr-3 share one send time; the anchor is in the middle of them.
    repository, mongo = await _steps_repository(7, [0, 1, 1, 1, 2, 3, 4])
    collection = mongo.collection("session_steps")
    real_find = collection.find
    limits: list[int | None] = []

    async def find(query, **kwargs):
        limits.append(kwargs.get("limit"))
        return await real_find(query, **kwargs)

    collection.find = find  # type: ignore[method-assign]

    since = await repository.steps_since("sess-1", "cr-2")

    assert since is not None
    assert [step.step_id for step in since] == ["cr-2", "cr-3", "cr-4", "cr-5", "cr-6"]
    # One anchor read, then bounded pages to the end.
    assert limits == [1, 2, 2, 2]


@pytest.mark.asyncio
async def test_steps_since_an_unknown_step_is_none():
    repository, _mongo = await _steps_repository(2)

    assert await repository.steps_since("sess-1", "cr-missing") is None
    # A step of another session is no anchor here.
    assert await repository.steps_since("sess-2", "cr-0") is None


@pytest.mark.asyncio
async def test_count_steps_counts_the_sessions_steps():
    repository, _mongo = await _steps_repository(3)

    assert await repository.count_steps("sess-1") == 3
    assert await repository.count_steps("sess-none") == 0
