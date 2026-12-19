"""``conversation_id`` stays a code and wire name; Mongo keeps ``room_id``.

Writes through the main repositories and model dumps must store ``room_id`` and
never a ``conversation_id`` key, and existing ``room_id`` documents must load.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from agent.capability_issue import AgentCapabilityIssueService
from agent.repository.capability_issue_mongo import (
    AgentCapabilityIssueMongoRepository,
)
from common.dto import UserMessageInput
from conversation.repository import (
    ConversationMessageStore,
    MessageMongoRepository,
    RoomMongoRepository,
)
from conversation.repository.quote_mongo import RoomQuoteMongoRepository
from conversation.repository.room_epochs import MongoRoomEpochStore
from conversation.translators import create_room_doc, user_message_doc_from_input
from models.agent import AgentCapabilityIssue
from models.hitl import HITLRequest
from models.quote import QuotedSnippet
from models.room import MessageContent, Room, RoomAgentMessage, RoomUserMessage
from tests.test_room_repository import FakeCollection, FakeMongo

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _keys(value: Any) -> set[str]:
    if isinstance(value, dict):
        keys = {str(key) for key in value}
        for item in value.values():
            keys |= _keys(item)
        return keys
    if isinstance(value, list | tuple):
        return set().union(*(_keys(item) for item in value)) if value else set()
    if hasattr(value, "model_dump"):
        return _keys(value.model_dump(mode="python"))
    return set()


def _assert_stored(documents: list[dict[str, Any]]) -> None:
    assert documents
    for document in documents:
        assert "conversation_id" not in _keys(document)
        assert document["room_id"] == "room-1"


def _stores(mongo: FakeMongo) -> ConversationMessageStore:
    return ConversationMessageStore(
        room_agent_messages=mongo.collection("room_agent_messages"),
        room_user_messages=mongo.collection("room_user_messages"),
        message_repository=MessageMongoRepository(mongo),
    )


@pytest.mark.asyncio
async def test_conversation_writes_store_room_id_key() -> None:
    mongo = FakeMongo()
    stores = _stores(mongo)

    await RoomMongoRepository(mongo).create(
        create_room_doc(
            conversation_id="room-1",
            owner_id="user-1",
            owner_name="User",
            room_name="Room",
            agent_set={},
            created_at=NOW,
            membership_origin="manual",
            membership_origin_status="manual",
        )
    )
    await MessageMongoRepository(mongo).save_user_message(
        user_message_doc_from_input(
            conversation_id="room-1",
            message_id="user-1",
            message=UserMessageInput(
                conversation_id="room-1", message_text="hello", sender_id="user-1"
            ),
            created_at=NOW,
        )
    )
    assert await stores.update_room_user_message_by_message_id(
        "user-1",
        RoomUserMessage(
            conversation_id="room-1",
            message_id="user-1",
            message_type="user",
            message_content=MessageContent(message_text="edited"),
        ),
    )
    agent_message = RoomAgentMessage(
        conversation_id="room-1",
        message_id="agent-1",
        message_type="agent",
        agent_id="agent-a",
        message_created_at=NOW,
        message_content=MessageContent(message_text="hi"),
    )
    assert await stores.add_room_agent_message(agent_message)
    await RoomQuoteMongoRepository(mongo).insert(
        QuotedSnippet(
            conversation_id="room-1",
            created_by_user_id="user-1",
            text="quoted",
            source_message_id="agent-1",
            source_kind="agent",
        )
    )
    await AgentCapabilityIssueService(
        repository=AgentCapabilityIssueMongoRepository(mongo), threshold=3
    ).record_issue("agent-a", "boom", "query", conversation_id="room-1")

    for name in (
        "rooms",
        "room_user_messages",
        "room_agent_messages",
        "room_quotes",
        "agent_capability_issues",
    ):
        _assert_stored(mongo.collections[name].docs)
    for _query, update, _kwargs in mongo.collections[
        "room_user_messages"
    ].update_one_calls:
        assert "conversation_id" not in _keys(update)


@pytest.mark.asyncio
async def test_room_epoch_writes_store_room_id_key() -> None:
    epochs = FakeCollection()

    await MongoRoomEpochStore(epochs).activate("room-1", "creation-1", activated_at=NOW)

    _assert_stored(epochs.docs)


def test_persisted_model_dumps_use_room_id_and_load_legacy_documents() -> None:
    request = HITLRequest(
        schema_version=3,
        interaction_id="interaction-1",
        question_index=0,
        question_count=1,
        conversation_id="room-1",
        user_message_id="user-1",
        application_route="supervisor_run",
        public_source="supervisor",
        evidence_origin="supervisor",
        prompt="Which one?",
    )
    dumped = request.model_dump(mode="python")
    assert "conversation_id" not in dumped
    assert HITLRequest.model_validate(dumped) == request


def test_wire_and_stored_models_load_room_id_documents() -> None:
    stored_room = {
        "room_id": "room-1",
        "room_name": "Room",
        "room_owner_id": "user-1",
        "room_owner_name": "User",
    }
    room = Room.model_validate(stored_room)
    assert room.conversation_id == "room-1"
    assert room.model_dump()["conversation_id"] == "room-1"
    assert "room_id" not in room.model_dump(mode="json")

    message = RoomUserMessage.model_validate(
        {
            "room_id": "room-1",
            "message_id": "user-1",
            "message_type": "user",
            "message_content": {"message_text": "hello"},
        }
    )
    assert message.conversation_id == "room-1"
    issue = AgentCapabilityIssue.model_validate(
        {
            "issue_id": "issue-1",
            "agent_id": "agent-a",
            "error_message": "boom",
            "query_text": "query",
            "room_id": "room-1",
            "created_at": NOW,
        }
    )
    assert issue.conversation_id == "room-1"
