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
        (("status", 1), ("turn_id", 1)): {},
        (("questions.interaction_id", 1), ("room_id", 1)): {},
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
    # The cancel request has its own writer (``request_cancel``).
    assert update["$set"] == running.model_dump(exclude={"cancel_requested"})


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


# -- B3: the turn's loop state, targets, settlement and reads ------------------------


def _loop_state(**updates):
    """A full run state whose datetimes carry microseconds, as
    ``_run_user_message`` stamps them, with a frozen catalog holding the
    ``$schema`` key (``catalog_assembler.py``)."""
    from chat.orchestrator.contracts.models import (
        FrozenToolCatalogEntry,
        FrozenToolCatalogSnapshot,
        ToolBindingRef,
        ToolDefinition,
    )
    from tests._chat_model_helpers import make_run

    run = make_run(profile_id="fast")
    micro = datetime(2030, 1, 1, 12, 0, 0, 123_456, tzinfo=UTC)
    user = run.transcript[0].model_copy(update={"created_at": micro})
    catalog = FrozenToolCatalogSnapshot(
        catalog_id="catalog-1",
        created_at=micro,
        entries=[
            FrozenToolCatalogEntry(
                definition=ToolDefinition(
                    name="agent_a",
                    label="Agent A",
                    description="Does A.",
                    input_schema={
                        "$schema": "https://json-schema.org/draft/2020-12/schema",
                        "type": "object",
                        "properties": {"task": {"type": "string"}},
                        "required": ["task"],
                        "additionalProperties": False,
                    },
                    execution_mode="parallel",
                    side_effect_level="external",
                ),
                binding=ToolBindingRef(binding_id="b-1", binding_digest="d-1"),
                input_modes=["text"],
                agent_display_name="Agent A",
            )
        ],
    )
    return run.model_copy(
        update={
            "transcript": [user],
            "tool_catalog": catalog,
            "created_at": micro,
            "updated_at": micro,
            **updates,
        }
    )


def test_a_turn_holds_its_loop_state_targets_and_settlement():
    from chat.orchestrator.turns import ToolTarget, TurnSettlement

    state = _loop_state()
    record = turn(
        loop_state=state,
        tool_targets=[
            ToolTarget(tool_name="agent_a", agent_id="a", skill_id=None, label="A")
        ],
        settlement=TurnSettlement(final_message_id="m-1"),
        calls=[
            TurnCall(
                call_id="inv_x_0",
                tool_name="agent_a",
                step_id="turn_x:0",
                model_call_id="call-1",
                assistant_message_id="assistant-1",
                receipt_at=datetime(2030, 1, 1, 12, 0, 0, 999_999),
            )
        ],
    )

    assert record.settlement == TurnSettlement(
        final_message_id="m-1",
        final_stored=False,
        answer_written=False,
        settled_written=False,
    )
    assert record.calls[0].receipt_at == datetime(
        2030, 1, 1, 12, 0, 0, 999_000, tzinfo=UTC
    )
    # Every nested datetime is UTC and cut to milliseconds.
    assert record.loop_state.created_at.microsecond == 123_000
    assert record.loop_state.transcript[0].created_at.microsecond == 123_000
    assert record.loop_state.tool_catalog.created_at.microsecond == 123_000
    with pytest.raises(ValueError):
        ToolTarget(tool_name="t", agent_id="a", label="A", extra=1)


def test_a_loop_state_instance_is_validated_again_by_the_turn():
    """``model_copy`` does not validate: the turn's write must refuse a state
    that breaks the run state's own rules (``models.py`` aggregate check)."""
    from pydantic import ValidationError

    broken = _loop_state().model_copy(
        update={"status": "completed", "active_attempt": 1}
    )

    with pytest.raises(ValidationError):
        turn(loop_state=broken)
    with pytest.raises(ValidationError):
        ChatTurn.model_validate({**turn().model_dump(), "loop_state": broken})


def test_a_model_instance_validates_to_the_normalized_copy():
    """``task.write`` passes a dict; a model instance is accepted too."""
    record = turn(loop_state=_loop_state())

    assert ChatTurn.model_validate(record) == record
    assert ChatTurn.model_validate(record.model_dump()) == record


async def test_a_full_loop_state_round_trips_equal_through_the_store():
    mongo, store = await _turn_store()
    record = await store.insert(turn(loop_state=_loop_state()))

    stored = await store.get(record.turn_id)

    assert stored == record
    assert (
        stored.loop_state.tool_catalog.entries[0]
        .definition.input_schema["$schema"]
        .startswith("https://")
    )


async def test_delete_removes_only_an_unchanged_turn_without_a_message():
    mongo, store = await _turn_store()
    record = await store.insert(turn())
    with_message = await store.insert(turn(room_id="room-2", user_message_id="user-2"))

    assert await store.delete(record.turn_id, 1) is False
    assert await store.delete(with_message.turn_id, 0) is False
    assert await store.delete(record.turn_id, 0) is True
    assert await store.get(record.turn_id) is None
    assert await store.get(with_message.turn_id) == with_message
    assert await store.delete(record.turn_id, 0) is False


async def test_history_returns_the_epochs_turns_with_memory_oldest_first():
    mongo, store = await _turn_store()
    for index in range(55):
        await store.insert(
            turn(
                client_request_id=f"request-{index}",
                status="completed",
                user_message_id=f"user-{index}",
                memory_user_text=f"question {index}",
                memory_answer_text=None if index % 2 else f"answer {index}",
                created_at=NOW + timedelta(seconds=index),
                updated_at=NOW + timedelta(seconds=index),
            )
        )
    # No memory, another epoch, another room, and one after ``before``.
    await store.insert(
        turn(client_request_id="no-memory", status="failed", created_at=NOW)
    )
    await store.insert(
        turn(
            client_request_id="old-epoch",
            status="completed",
            room_epoch=2,
            memory_user_text="other epoch",
            created_at=NOW,
        )
    )
    await store.insert(
        turn(
            room_id="room-2",
            status="completed",
            memory_user_text="other room",
            created_at=NOW,
        )
    )

    history = await store.history(
        "room-1",
        room_epoch=1,
        before=NOW + timedelta(seconds=54),
        limit=50,
    )

    assert [item.memory_user_text for item in history] == [
        f"question {index}" for index in range(4, 54)
    ]
    assert history[0].memory_answer_text == "answer 4"
    assert history[1].memory_answer_text is None
    assert {item.room_epoch for item in history} == {1}
    assert history[0].user_message_id == "user-4"


async def test_transcripts_return_typed_messages_of_at_most_ten_turns():
    from chat.orchestrator.contracts.models import UserMessage

    mongo, store = await _turn_store()
    ids = []
    for index in range(12):
        record = await store.insert(
            turn(
                client_request_id=f"request-{index}",
                status="completed",
                loop_state=_loop_state(),
            )
        )
        ids.append(record.turn_id)
    no_state = await store.insert(turn(client_request_id="none", status="failed"))

    found = await store.transcripts(ids[:9] + [no_state.turn_id])

    assert set(found) == set(ids[:9])
    for messages in found.values():
        assert len(messages) == 1
        assert isinstance(messages[0], UserMessage)
        assert messages[0].created_at.tzinfo is not None
    with pytest.raises(ValueError):
        await store.transcripts(ids)


# -- B4: recovery's reads and writes ------------------------------------------------


async def _store() -> MongoChatTurnStore:
    store = MongoChatTurnStore(FakeMongo())
    await store.ensure_indexes()
    return store


def test_left_open_at_is_optional_and_normalized():
    assert turn().left_open_at is None
    marked = turn(left_open_at=datetime(2030, 1, 1, 12, 0, 0, 123_456))
    assert marked.left_open_at == datetime(2030, 1, 1, 12, 0, 0, 123_000, tzinfo=UTC)


async def test_the_open_turn_page_is_ordered_by_turn_id_and_pages_to_the_end():
    store = await _store()
    ids = sorted(new_turn_id() for _ in range(5))
    for index, turn_id in enumerate(ids):
        await store.insert(
            turn(
                turn_id=turn_id,
                room_id=f"room-{index}",
                client_request_id=f"r-{index}",
                status="completed" if index == 2 else "running",
            )
        )

    first = await store.open_page(None, limit=2)
    second = await store.open_page(first[-1]["turn_id"], limit=2)
    third = await store.open_page(second[-1]["turn_id"], limit=2)

    assert [doc["turn_id"] for doc in first + second] == [
        ids[0],
        ids[1],
        ids[3],
        ids[4],
    ]
    assert third == []
    assert all("_id" not in doc for doc in first + second)


async def test_ensure_indexes_adds_the_status_turn_index():
    mongo = FakeMongo()
    store = MongoChatTurnStore(mongo)
    await store.ensure_indexes()
    info = await mongo.collection("chat_turns").index_information()
    assert info["chat_turn_status_turn"]["key"] == [("status", 1), ("turn_id", 1)]


async def test_claim_writes_the_driver_on_the_stored_version_only():
    store = await _store()
    stored = await store.insert(turn(status="running", driver_id="driver_old"))

    claimed = await store.claim(stored, "driver_new", NOW + timedelta(seconds=5))
    assert claimed is not None
    assert claimed.driver_id == "driver_new"
    assert claimed.state_version == stored.state_version + 1
    assert claimed.updated_at == NOW + timedelta(seconds=5)
    assert await store.get(stored.turn_id) == claimed
    # A second claim from the old copy loses.
    assert await store.claim(stored, "driver_other", NOW) is None


async def test_delete_room_removes_every_turn_of_the_room_only():
    store = await _store()
    await store.insert(turn(room_id="room-1", status="completed"))
    await store.insert(turn(room_id="room-1", client_request_id="r-2"))
    kept = await store.insert(turn(room_id="room-2"))

    assert await store.delete_room("room-1") == 2
    assert [t.turn_id for t in await _all(store)] == [kept.turn_id]


async def _all(store: MongoChatTurnStore) -> list[ChatTurn]:
    return [ChatTurn.model_validate(doc) for doc in await store.open_page(None, 100)]


async def test_the_raw_frameless_end_sets_failed_interrupted_on_an_open_turn():
    mongo = FakeMongo()
    store = MongoChatTurnStore(mongo)
    await store.ensure_indexes()
    collection = mongo.collection("chat_turns")
    # A document that no longer validates as a ChatTurn.
    await collection.insert_one(
        {"turn_id": "turn_bad", "room_id": "room-9", "status": "running", "x": 1}
    )
    await store.insert(turn(turn_id="turn_done", status="completed"))

    assert await store.end_frameless_raw("turn_bad", NOW) is True
    assert await store.end_frameless_raw("turn_bad", NOW) is False
    assert await store.end_frameless_raw("turn_done", NOW) is False
    raw = await collection.find_one({"turn_id": "turn_bad"})
    assert (raw["status"], raw["reason"]) == ("failed", "interrupted")


async def test_link_delete_removes_the_rooms_link():
    links = MongoRoomSessionLinkStore(FakeMongo())
    await links.ensure_indexes()
    await links.insert_if_absent(link())

    assert await links.delete("room-1") is True
    assert await links.get("room-1") is None
    assert await links.delete("room-1") is False


# -- the cancel request ------------------------------------------------------------


async def test_request_cancel_sets_the_first_cause_on_an_open_turn_only():
    """S1: the field is set on an open turn, the first cause is kept, a
    ``settling`` or ended turn refuses it, and the version is not moved."""

    store = await _store()
    record = await store.insert(turn(status="waiting"))

    assert await store.request_cancel(record.turn_id, "room_closed") is True
    assert await store.request_cancel(record.turn_id, "user_requested") is False
    stored = await store.get(record.turn_id)
    assert stored.cancel_requested == "room_closed"
    assert stored.state_version == record.state_version
    assert stored.updated_at == record.updated_at

    for status in ("settling", "completed", "canceled", "failed"):
        other = await store.insert(turn(status=status, room_id=f"room-{status}"))
        assert await store.request_cancel(other.turn_id, "user_requested") is False
        assert (await store.get(other.turn_id)).cancel_requested is None
    assert await store.request_cancel("turn_missing", "user_requested") is False


async def test_a_stale_copys_replace_and_claim_keep_the_stored_request():
    """S2: a copy read before the request still writes, and the request
    stays."""

    store = await _store()
    record = await store.insert(turn(status="running"))
    assert await store.request_cancel(record.turn_id, "user_requested")

    written = record.model_copy(update={"reason": "x", "state_version": 1})
    assert await store.replace(written, 0) is True
    stored = await store.get(record.turn_id)
    assert stored.cancel_requested == "user_requested"
    claimed = await store.claim(
        stored.model_copy(update={"cancel_requested": None}), "driver_b", NOW
    )
    assert claimed is not None
    stored = await store.get(record.turn_id)
    assert stored.driver_id == "driver_b"
    assert stored.cancel_requested == "user_requested"


async def test_cancel_requested_reads_the_cause_or_none():
    """S3."""

    store = await _store()
    record = await store.insert(turn())

    assert await store.cancel_requested(record.turn_id) is None
    await store.request_cancel(record.turn_id, "user_requested")
    assert await store.cancel_requested(record.turn_id) == "user_requested"
    assert await store.cancel_requested("turn_missing") is None


def test_cancel_requested_is_optional():
    assert turn().cancel_requested is None
    assert turn(cancel_requested="room_closed").cancel_requested == "room_closed"


# -- B6: files --------------------------------------------------------------------

CHAT_FILE = "0" * 31 + "a"
OTHER_FILE = "0" * 31 + "b"


async def _link_store() -> tuple[FakeMongo, MongoRoomSessionLinkStore]:
    mongo = FakeMongo()
    store = MongoRoomSessionLinkStore(mongo)
    await store.ensure_indexes()
    return mongo, store


async def test_a_turn_and_a_link_written_before_files_load_with_defaults():
    mongo, store = await _turn_store()
    stored = turn(
        status="waiting",
        tool_targets=[{"tool_name": "t", "agent_id": "a", "label": "A"}],
        calls=[{"call_id": "inv_x", "tool_name": "t", "step_id": "s:0"}],
    ).model_dump()
    for key in ("files", "person_text"):
        stored.pop(key)
    for key in ("file_refs", "reply_files", "files_recopied"):
        stored["calls"][0].pop(key)
    stored["tool_targets"][0].pop("agent_name")
    await mongo.collection("chat_turns").insert_one(stored)

    loaded = await store.get(stored["turn_id"])

    assert loaded is not None
    assert (loaded.files, loaded.person_text) == ([], "")
    assert loaded.calls[0].file_refs == []
    assert loaded.calls[0].reply_files == []
    assert loaded.calls[0].files_recopied is False
    assert loaded.tool_targets[0].agent_name is None

    mongo, links = await _link_store()
    old = link().model_dump()
    old.pop("files")
    await mongo.collection("chat_room_sessions").insert_one(old)
    assert (await links.get("room-1")).files == {}


async def test_set_file_sets_one_entry_and_bumps_the_version():
    _mongo, store = await _link_store()
    await store.insert_if_absent(link(files={OTHER_FILE: "copy-0"}))

    assert await store.set_file("room-1", "session-1", CHAT_FILE, "copy-1") is True

    stored = await store.get("room-1")
    assert stored.files == {OTHER_FILE: "copy-0", CHAT_FILE: "copy-1"}
    assert stored.state_version == 1
    # Overwriting an entry is a set too.
    assert await store.set_file("room-1", "session-1", CHAT_FILE, "copy-2") is True
    stored = await store.get("room-1")
    assert stored.files[CHAT_FILE] == "copy-2"
    assert stored.state_version == 2


@pytest.mark.parametrize(
    "stored",
    [
        {"state": "closed"},
        {"state": "deleting"},
        {"session_id": "session-2"},
    ],
)
async def test_set_file_matches_nothing_on_a_closed_moved_or_deleting_link(stored):
    _mongo, store = await _link_store()
    await store.insert_if_absent(link(**stored))

    assert await store.set_file("room-1", "session-1", CHAT_FILE, "copy-1") is False
    unchanged = await store.get("room-1")
    assert unchanged.files == {}
    assert unchanged.state_version == 0


async def test_a_stale_replace_after_set_file_loses_its_check():
    _mongo, store = await _link_store()
    read = await store.insert_if_absent(link())
    assert await store.set_file("room-1", "session-1", CHAT_FILE, "copy-1")

    closed = read.model_copy(update={"state": "closed", "state_version": 1})
    assert await store.replace(closed, read.state_version) is False
    assert (await store.get("room-1")).files == {CHAT_FILE: "copy-1"}


@pytest.mark.parametrize(
    "key", ["", "A" * 32, "0" * 31, "0" * 33, "files.x", "$set", "0" * 30 + ".a"]
)
async def test_set_file_refuses_a_key_that_is_not_a_chat_file_id(key):
    mongo, store = await _link_store()
    await store.insert_if_absent(link())

    with pytest.raises(ValueError):
        await store.set_file("room-1", "session-1", key, "copy-1")

    [row] = mongo.collection("chat_room_sessions").rows
    assert row["files"] == {} and row["state_version"] == 0


def test_a_link_refuses_a_file_map_key_that_is_not_a_chat_file_id():
    with pytest.raises(ValueError):
        link(files={"files.x": "copy-1"})


async def test_files_and_person_text_round_trip():
    _mongo, store = await _turn_store()
    stored = await store.insert(
        turn(
            person_text="the person's words",
            files=[
                {
                    "ref_id": CHAT_FILE,
                    "kind": "attachment",
                    "file_id": CHAT_FILE,
                    "name": "notes.txt",
                    "mime_type": "text/plain",
                    "size_bytes": 5,
                    "content_digest": "d" * 64,
                    "source_message_id": "user-1",
                }
            ],
            calls=[
                {
                    "call_id": "inv_x",
                    "tool_name": "t",
                    "step_id": "s:0",
                    "file_refs": [CHAT_FILE],
                    "reply_files": [
                        {
                            "file_id": "r1",
                            "name": "out.csv",
                            "mime_type": "text/csv",
                            "size_bytes": 8,
                        }
                    ],
                    "files_recopied": True,
                }
            ],
        )
    )

    assert await store.get(stored.turn_id) == stored


async def test_history_projects_files_calls_and_targets_without_the_transcript():
    mongo, store = await _turn_store()
    reply = {
        "file_id": "r1",
        "name": "out.csv",
        "mime_type": "text/csv",
        "size_bytes": 8,
    }
    await store.insert(
        turn(
            status="completed",
            user_message_id="user-1",
            memory_user_text="question",
            session_id="session-1",
            files=[
                {
                    "ref_id": CHAT_FILE,
                    "kind": "attachment",
                    "file_id": CHAT_FILE,
                    "name": "notes.txt",
                    "mime_type": "text/plain",
                    "size_bytes": 5,
                }
            ],
            tool_targets=[
                {
                    "tool_name": "t",
                    "agent_id": "a",
                    "skill_id": "s",
                    "label": "A - S",
                    "agent_name": "A",
                }
            ],
            calls=[
                {
                    "call_id": "inv_x",
                    "tool_name": "t",
                    "step_id": "s:0",
                    "arguments": {"task": "private task"},
                    "send_body": {"text": "private task"},
                    "reply_files": [reply],
                }
            ],
            loop_state=_loop_state(),
        )
    )

    [memory] = await store.history(
        "room-1", room_epoch=1, before=NOW + timedelta(seconds=1), limit=50
    )

    assert memory.session_id == "session-1"
    assert [item.file_id for item in memory.files] == [CHAT_FILE]
    assert [(call.tool_name, call.reply_files) for call in memory.calls] == [
        ("t", [reply])
    ]
    assert [
        (target.tool_name, target.agent_name, target.label)
        for target in memory.tool_targets
    ] == [("t", "A", "A - S")]
    # The read never carries a transcript, a task or a send body.
    [row] = await mongo.collection("chat_turns").find(
        {}, projection=_MEMORY_PROJECTION_FOR_TEST
    )
    assert "loop_state" not in row
    assert all(set(call) <= {"tool_name", "reply_files"} for call in row["calls"])


def _memory_projection():
    from chat.orchestrator.repository.mongo import _MEMORY_PROJECTION

    return _MEMORY_PROJECTION


_MEMORY_PROJECTION_FOR_TEST = _memory_projection()
# -- B5: cards and decisions -----------------------------------------------------------

from chat.orchestrator.repository import MongoQuestionDecisionStore  # noqa: E402
from chat.orchestrator.turns import (  # noqa: E402
    QuestionDecision,
    QuestionRequest,
    TurnQuestion,
)


def card(**overrides) -> TurnQuestion:
    values = {
        "interaction_id": "inter-1",
        "source": "step",
        "kind": "rule_ask",
        "step_id": "turn_x:0",
        "call_id": "inv_x_0",
        "status": "shown",
        "interaction_version": 1,
        "requests": [
            QuestionRequest(
                request_id="request-1",
                prompt="Allow the call?",
                prompt_type="approval",
                choices=["Approve", "Reject"],
                choice_values=["Approve", "Reject"],
            )
        ],
        "created_at": NOW,
        "shown_at": NOW,
    }
    values.update(overrides)
    return TurnQuestion.model_validate(values)


def test_a_turn_holds_its_cards_and_a_call_its_join_fields():
    record = turn(
        questions=[card()],
        calls=[
            TurnCall(
                call_id="inv_x_1",
                tool_name="agent_a",
                step_id="turn_x:0",
                join_of="inv_x_0",
                reply_id="inv_x_1:reply",
                cancel_pending=True,
            )
        ],
    )
    (question,) = record.questions
    assert question.open and question.requests[0].choice_values == ["Approve", "Reject"]
    (call,) = record.calls
    assert (call.join_of, call.reply_id, call.cancel_pending, call.send_body) == (
        "inv_x_0",
        "inv_x_1:reply",
        True,
        None,
    )
    assert turn().questions == []
    assert TurnCall(call_id="c", tool_name="t", step_id="s").join_of is None
    with pytest.raises(ValueError):
        card(status="pending")
    assert card(status="answered").open is False


async def test_a_turn_with_cards_round_trips_through_the_store():
    store = await _store()
    stored = await store.insert(
        turn(questions=[card(), card(interaction_id="inter-2", status="queued")])
    )
    assert await store.get(stored.turn_id) == stored


async def test_with_question_finds_the_rooms_turns_holding_the_card():
    store = await _store()
    held = await store.insert(turn(status="completed", questions=[card()]))
    await store.insert(
        turn(
            room_id="room-2",
            questions=[card()],
        )
    )
    await store.insert(turn(client_request_id="request-2"))

    found = await store.with_question("room-1", "inter-1")
    assert [t.turn_id for t in found] == [held.turn_id]
    assert await store.with_question("room-1", "inter-9") == []
    anywhere = await store.with_question_anywhere("inter-1")
    assert {t.room_id for t in anywhere} == {"room-1", "room-2"}


def decision(**overrides) -> QuestionDecision:
    values = {
        "interaction_id": "inter-1",
        "room_id": "room-1",
        "turn_id": "turn_x",
        "kind": "answer",
        "answers": {"request-1": "Rome"},
        "digest": "d1",
        "created_at": NOW,
    }
    values.update(overrides)
    return QuestionDecision.model_validate(values)


async def test_decision_indexes_and_the_first_insert_wins():
    mongo = FakeMongo()
    decisions = MongoQuestionDecisionStore(mongo)
    await decisions.ensure_indexes()
    indexes = {
        name: (spec["key"], spec.get("unique", False))
        for name, spec in mongo.collection("chat_question_decisions").indexes.items()
        if name != "_id_"
    }
    assert indexes == {
        "chat_question_decision_unique": ([("interaction_id", 1)], True),
        "chat_question_decision_room": ([("room_id", 1)], False),
    }

    first = await decisions.insert(decision())
    second = await decisions.insert(decision(kind="cancel", answers=None))
    assert first == second == decision()
    assert await decisions.get("inter-1") == decision()
    assert await decisions.get("inter-2") is None


async def test_decisions_delete_room_removes_only_that_rooms():
    mongo = FakeMongo()
    decisions = MongoQuestionDecisionStore(mongo)
    await decisions.ensure_indexes()
    await decisions.insert(decision())
    await decisions.insert(decision(interaction_id="inter-2"))
    kept = await decisions.insert(decision(interaction_id="inter-3", room_id="room-2"))

    assert await decisions.delete_room("room-1") == 2
    assert await decisions.get("inter-3") == kept
    assert await decisions.get("inter-1") is None
