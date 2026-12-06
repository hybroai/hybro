"""The bundled orchestrator's stored records: the chat turn and the room's
Session link, their indexes, and the deterministic ids."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta, timezone

import pytest
from pymongo.errors import DuplicateKeyError

from chat.orchestrator.repository import (
    MongoChatTurnStore,
    MongoRoomSessionLinkStore,
)
from chat.orchestrator.turns import (
    OPEN_TURN_STATUSES,
    ChatTurn,
    RoomSessionLink,
    TurnCall,
    TurnRequestTaken,
    TurnRoomBusy,
    call_id,
    new_turn_id,
    step_id,
)
from common.run_status import TERMINAL_RUN_STATUSES
from tests.fakes.mongo_collection import FakeMongo

NOW = datetime(2030, 1, 1, 12, tzinfo=UTC)
# The tool call id pattern of a room frame (common/dto/turn_lifecycle.py).
TOOL_CALL_ID = re.compile(r"^inv_[A-Za-z0-9_-]{8,128}$")


def turn(**overrides) -> ChatTurn:
    values = {
        "turn_id": new_turn_id(),
        "room_id": "room-1",
        "room_epoch": 1,
        "client_request_id": "request-1",
        "mode": "supervisor",
        "profile": "ultimate",
        "status": "accepted",
        "state_version": 0,
        "created_at": NOW,
        "updated_at": NOW,
    }
    values.update(overrides)
    return ChatTurn.model_validate(values)


def link(**overrides) -> RoomSessionLink:
    values = {
        "room_id": "room-1",
        "session_id": "session-1",
        "session_count": 1,
        "state": "open",
        "opened_at": NOW,
        "state_version": 0,
    }
    values.update(overrides)
    return RoomSessionLink.model_validate(values)


# -- ids ----------------------------------------------------------------------------


def test_call_id_matches_the_tool_call_pattern_for_every_index():
    for _ in range(20):
        turn_id = new_turn_id()
        assert re.fullmatch(r"turn_[0-9a-f]{32}", turn_id)
        for index in range(1000):
            assert TOOL_CALL_ID.fullmatch(call_id(turn_id, index))


def test_step_id_is_deterministic_and_fits_a_client_request_id():
    turn_id = new_turn_id()
    assert step_id(turn_id, 3) == f"{turn_id}:3"
    assert step_id(turn_id, 3) == step_id(turn_id, 3)
    assert len(step_id(turn_id, 999_999)) <= 128


def test_open_statuses_are_ordered_and_disjoint_from_the_terminal_set():
    assert isinstance(OPEN_TURN_STATUSES, tuple)
    assert OPEN_TURN_STATUSES == (
        "accepted",
        "running",
        "waiting",
        "canceling",
        "settling",
    )
    assert TERMINAL_RUN_STATUSES.isdisjoint(OPEN_TURN_STATUSES)


# -- the models -----------------------------------------------------------------------


def test_models_forbid_extra_fields():
    with pytest.raises(ValueError):
        turn(unknown="x")
    with pytest.raises(ValueError):
        link(unknown="x")
    with pytest.raises(ValueError):
        TurnCall.model_validate(
            {"call_id": "inv_x0000000_0", "tool_name": "t", "step_id": "s", "x": 1}
        )


def test_datetimes_become_aware_utc_truncated_to_milliseconds():
    naive = turn(created_at=datetime(2030, 1, 1, 12, 0, 0, 616_500))
    assert naive.created_at == datetime(2030, 1, 1, 12, 0, 0, 616_000, tzinfo=UTC)
    shifted = turn(
        updated_at=datetime(
            2030, 1, 1, 14, 0, 0, 1_999, tzinfo=timezone(timedelta(hours=2))
        )
    )
    assert shifted.updated_at == datetime(2030, 1, 1, 12, 0, 0, 1_000, tzinfo=UTC)
    assert shifted.updated_at.utcoffset() == timedelta(0)
    assert link(opened_at=datetime(2030, 1, 1, 0, 0, 0, 999)).opened_at == datetime(
        2030, 1, 1, tzinfo=UTC
    )


def test_a_new_turn_has_no_message_session_or_memory_yet():
    record = turn()
    assert record.user_message_id is None
    assert record.session_id is None
    assert record.memory_user_text is None
    assert record.memory_answer_text is None
    assert record.calls == []
    assert record.reason is None


# -- the turn store -------------------------------------------------------------------


async def test_ensure_indexes_declares_the_turn_indexes():
    mongo = FakeMongo()
    await MongoChatTurnStore(mongo).ensure_indexes()

    indexes = {
        tuple(spec["key"]): {
            key: value for key, value in spec.items() if key not in {"key", "name"}
        }
        for name, spec in mongo.collection("chat_turns").indexes.items()
        if name != "_id_"
    }
    assert indexes == {
        (("turn_id", 1),): {"unique": True},
        (("room_id", 1), ("client_request_id", 1)): {"unique": True},
        (("room_id", 1),): {
            "unique": True,
            "partialFilterExpression": {"status": {"$in": list(OPEN_TURN_STATUSES)}},
        },
        (("room_id", 1), ("user_message_id", 1)): {},
        (("room_id", 1), ("created_at", 1)): {},
        (("status", 1), ("driver_id", 1)): {},
    }


async def _turn_store() -> tuple[FakeMongo, MongoChatTurnStore]:
    mongo = FakeMongo()
    store = MongoChatTurnStore(mongo)
    await store.ensure_indexes()
    return mongo, store


async def test_insert_and_read_back_a_turn():
    _, store = await _turn_store()
    record = turn(
        calls=[
            TurnCall(
                call_id="inv_abcdefgh_0",
                tool_name="agent_tool",
                arguments={"task": "find"},
                step_id="turn_x:0",
                agent_id="agent-1",
                skill_id="report",
                send_body={"agent_id": "agent-1", "text": "find"},
            )
        ]
    )

    assert await store.insert(record) == record
    assert await store.get(record.turn_id) == record
    assert await store.get_by_request("room-1", "request-1") == record
    assert await store.get("turn_missing") is None
    assert await store.get_by_request("room-1", "other") is None


async def test_a_second_open_turn_in_a_room_is_refused_with_the_open_turn():
    _, store = await _turn_store()
    first = await store.insert(turn())

    with pytest.raises(TurnRoomBusy) as refused:
        await store.insert(turn(client_request_id="request-2"))
    assert refused.value.turn == first


async def test_a_terminal_turn_frees_the_room():
    _, store = await _turn_store()
    for status in sorted(TERMINAL_RUN_STATUSES):
        await store.insert(
            turn(client_request_id=f"ended-{status}", status=status, reason="x")
        )

    second = turn(client_request_id="request-2")
    assert await store.insert(second) == second


async def test_the_same_request_id_is_refused_with_the_stored_turn():
    _, store = await _turn_store()
    ended = await store.insert(turn(status="completed"))

    with pytest.raises(TurnRequestTaken) as refused:
        await store.insert(turn())
    assert refused.value.turn == ended


async def test_inserting_the_same_turn_twice_returns_the_stored_turn():
    _, store = await _turn_store()
    record = turn()
    await store.insert(record)

    retried = record.model_copy(update={"reason": "different copy"})
    assert await store.insert(retried) == record


class _Conflicting:
    """A collection whose first inserts lose to a turn gone by the read."""

    def __init__(self, inner, conflicts: int):
        self._inner = inner
        self._conflicts = conflicts
        self.inserts = 0

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def insert_one(self, document):
        self.inserts += 1
        if self.inserts <= self._conflicts:
            raise DuplicateKeyError("lost to a turn that then ended")
        return await self._inner.insert_one(document)


class _ConflictMongo:
    def __init__(self, conflicts: int):
        self._collection = _Conflicting(FakeMongo().collection("chat_turns"), conflicts)

    def collection(self, name):
        assert name == "chat_turns"
        return self._collection


async def test_an_insert_whose_conflict_is_gone_at_the_read_retries_once():
    mongo = _ConflictMongo(conflicts=1)
    store = MongoChatTurnStore(mongo)
    record = turn()

    assert await store.insert(record) == record
    assert mongo.collection("chat_turns").inserts == 2
    assert await store.get(record.turn_id) == record


async def test_a_second_unexplained_conflict_is_raised():
    mongo = _ConflictMongo(conflicts=2)
    store = MongoChatTurnStore(mongo)

    with pytest.raises(DuplicateKeyError):
        await store.insert(turn())
    assert mongo.collection("chat_turns").inserts == 2


async def test_replace_is_conditional_on_the_state_version():
    _, store = await _turn_store()
    record = await store.insert(turn())
    running = record.model_copy(update={"status": "running", "state_version": 1})

    assert await store.replace(running, 0) is True
    assert await store.get(record.turn_id) == running
    stale = record.model_copy(update={"status": "waiting", "state_version": 1})
    assert await store.replace(stale, 0) is False
    assert await store.get(record.turn_id) == running


async def test_replace_sends_one_set_of_the_whole_document_and_no_inc():
    mongo, store = await _turn_store()
    record = await store.insert(turn())
    calls = []
    collection = mongo.collection("chat_turns")
    original = collection.update_one

    async def recording(query, update, **kwargs):
        calls.append((query, update))
        return await original(query, update, **kwargs)

    collection.update_one = recording
    running = record.model_copy(update={"status": "running", "state_version": 1})
    await store.replace(running, 0)

    ((query, update),) = calls
    assert query == {"turn_id": record.turn_id, "state_version": 0}
    assert set(update) == {"$set"}
    assert update["$set"] == running.model_dump()


async def test_a_stored_bson_turn_reads_back_equal_to_a_fresh_one():
    """BSON keeps milliseconds and Motor returns naive datetimes."""
    mongo, store = await _turn_store()
    fresh = turn(
        created_at=datetime(2030, 1, 1, 12, 0, 0, 616_500, tzinfo=UTC),
        updated_at=datetime(2030, 1, 1, 12, 0, 1, 616_500, tzinfo=UTC),
    )
    document = fresh.model_dump()
    document["created_at"] = datetime(2030, 1, 1, 12, 0, 0, 616_000)
    document["updated_at"] = datetime(2030, 1, 1, 12, 0, 1, 616_000)
    await mongo.collection("chat_turns").insert_one(document)

    assert await store.get(fresh.turn_id) == fresh


# -- the link store ------------------------------------------------------------------


async def test_link_indexes_and_insert_if_absent():
    mongo = FakeMongo()
    store = MongoRoomSessionLinkStore(mongo)
    await store.ensure_indexes()

    indexes = [
        (spec["key"], spec.get("unique"))
        for name, spec in mongo.collection("chat_room_sessions").indexes.items()
        if name != "_id_"
    ]
    assert indexes == [([("room_id", 1)], True)]

    first = link()
    assert await store.insert_if_absent(first) == first
    second = link(session_id="session-2")
    assert await store.insert_if_absent(second) == first
    assert await store.get("room-1") == first
    assert await store.get("room-2") is None


async def test_link_replace_is_conditional_on_the_state_version():
    mongo = FakeMongo()
    store = MongoRoomSessionLinkStore(mongo)
    await store.ensure_indexes()
    stored = await store.insert_if_absent(link())

    closed = stored.model_copy(update={"state": "closed", "state_version": 1})
    assert await store.replace(closed, 0) is True
    assert await store.get("room-1") == closed
    assert (
        await store.replace(stored.model_copy(update={"state_version": 1}), 0) is False
    )
    assert await store.get("room-1") == closed
