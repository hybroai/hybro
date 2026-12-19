"""C5 step 3: the final-message projection writes through the conversation port."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pymongo.errors import DuplicateKeyError

from tests.test_module_protocol_inventory import EXPECTED_METHODS


class _Messages:
    def __init__(self, documents=None, *, race_document=None) -> None:
        self.documents = {doc["message_id"]: doc for doc in documents or []}
        self.race_document = race_document

    async def find_one(self, query):
        return self.documents.get(query["message_id"])

    async def insert_one(self, document):
        if self.race_document is not None:
            self.documents[document["message_id"]] = self.race_document
            raise DuplicateKeyError("message_id")
        self.documents[document["message_id"]] = document


def _store(collection):
    from conversation.repository import ConversationMessageStore

    return ConversationMessageStore(
        room_agent_messages=collection,
        room_user_messages=object(),
        message_repository=object(),
    )


def _document(conversation_id: str = "room-1") -> dict:
    return {
        "room_id": conversation_id,
        "message_id": "final-1",
        "message_type": "agent",
        "agent_id": "system_hybro",
        "message_content": {"message_text": "done"},
        "message_created_at": datetime(2026, 10, 21, tzinfo=UTC),
        "related_message_id": "user-1",
    }


def test_writer_port_declares_the_final_message_write():
    assert (
        "persist_final_agent_message"
        in (EXPECTED_METHODS["conversation.protocols"]["ConversationMessageWriter"])
    )


@pytest.mark.asyncio
async def test_final_message_write_inserts_a_normalized_document():
    from conversation import normalize_timeline_document

    collection = _Messages()

    assert await _store(collection).persist_final_agent_message(_document()) == (
        "accepted"
    )
    assert collection.documents["final-1"] == normalize_timeline_document(_document())


@pytest.mark.asyncio
async def test_final_message_write_replays_in_the_same_room():
    collection = _Messages([_document()])

    assert await _store(collection).persist_final_agent_message(_document()) == (
        "replayed"
    )


@pytest.mark.asyncio
async def test_final_message_write_conflicts_across_rooms():
    collection = _Messages([_document("other-room")])

    assert await _store(collection).persist_final_agent_message(_document()) == (
        "conflict"
    )


@pytest.mark.asyncio
async def test_final_message_write_resolves_a_duplicate_key_race():
    same_room = _Messages(race_document=_document())
    other_room = _Messages(race_document=_document("other-room"))

    assert await _store(same_room).persist_final_agent_message(_document()) == (
        "replayed"
    )
    assert await _store(other_room).persist_final_agent_message(_document()) == (
        "conflict"
    )
