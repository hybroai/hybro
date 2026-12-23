from __future__ import annotations

from datetime import UTC, datetime

from common.dto import UserMessageInput
from conversation.membership import normalize_room_agent_set
from conversation.translators import (
    create_room_doc,
    message_info_from_doc,
    room_info_from_doc,
    saved_user_message_from_doc,
    user_message_doc_from_input,
)


def test_room_translator_maps_legacy_fields_and_defaults_provenance():
    created = datetime(2026, 5, 11, tzinfo=UTC)
    info = room_info_from_doc(
        {
            "room_id": "r1",
            "room_name": "Room",
            "room_owner_id": "u1",
            "room_owner_name": "Owner",
            "room_created_at": created,
            "room_agent_set": {"a1": "Agent One"},
        }
    )

    assert info.conversation_id == "r1"
    assert info.owner_id == "u1"
    assert info.owner_name == "Owner"
    assert info.created_at == created
    assert list(info.agent_ids) == ["a1"]
    assert dict(info.agent_set) == {"a1": "Agent One"}
    assert info.membership_origin == "manual"
    assert info.membership_origin_status == "manual"


def test_create_room_doc_preserves_room_fields_without_legacy_model_imports():
    now = datetime(2026, 5, 11, tzinfo=UTC)

    doc = create_room_doc(
        conversation_id="r1",
        owner_id="u1",
        owner_name="Owner",
        room_name="Room",
        agent_set={"a1": "Agent One"},
        created_at=now,
        membership_origin="saved_group",
        membership_origin_status="seeded_never_edited",
        source_group_id="g1",
        source_group_name="Group",
    )

    assert doc == {
        "room_id": "r1",
        "room_name": "Room",
        "room_owner_id": "u1",
        "room_owner_name": "Owner",
        "room_agent_set": {"a1": "Agent One"},
        "room_created_at": now,
        "last_activity_at": now,
        "is_pinned": False,
        "pin_order": None,
        "membership_origin": "saved_group",
        "membership_origin_status": "seeded_never_edited",
        "source_group_id": "g1",
        "source_group_name": "Group",
        "lifecycle_state": "active",
        "write_leases": [],
        "owner_product": "chat",
    }


def test_message_translators_map_user_agent_and_saved_user_shapes():
    now = datetime(2026, 5, 11, tzinfo=UTC)
    user = message_info_from_doc(
        {
            "room_id": "r1",
            "message_id": "u1",
            "message_type": "user",
            "user_id": "u1",
            "user_name": "User",
            "message_content": {"message_text": "hello"},
            "message_created_at": now,
            "client_request_id": "client-1",
        }
    )
    agent = message_info_from_doc(
        {
            "room_id": "r1",
            "message_id": "a1",
            "message_type": "agent",
            "agent_id": "agent-1",
            "related_message_id": "u1",
            "message_content": {"message_text": "hi"},
            "message_created_at": now,
        }
    )
    saved = saved_user_message_from_doc(
        {
            "room_id": "r1",
            "message_id": "u1",
            "user_id": "user-1",
            "user_name": "User",
            "message_content": {"message_text": "hello"},
            "scope_resolution_error": {"code": "empty_scope"},
        }
    )

    assert user.content == {"message_text": "hello"}
    assert user.sender_id == "u1"
    assert user.metadata["client_request_id"] == "client-1"
    assert agent.agent_id == "agent-1"
    assert agent.parent_message_id == "u1"
    assert saved.dispatch_root_message_id == saved.message_id
    assert saved.message["message_content"] == {"message_text": "hello"}
    assert saved.scope_resolution_error == {"code": "empty_scope"}


def test_user_message_doc_from_input_preserves_metadata():
    now = datetime(2026, 5, 11, tzinfo=UTC)

    doc = user_message_doc_from_input(
        conversation_id="r1",
        message_id="m1",
        message=UserMessageInput(
            conversation_id="r1",
            message_text="hello",
            sender_id="u1",
            sender_name="User",
            client_request_id="client-1",
            metadata={"scope_resolution_error": {"code": "empty_scope"}},
        ),
        created_at=now,
    )

    assert doc["message_id"] == "m1"
    assert doc["room_id"] == "r1"
    assert doc["message_type"] == "user"
    assert doc["user_id"] == "u1"
    assert doc["message_content"]["message_text"] == "hello"
    assert doc["client_request_id"] == "client-1"
    assert doc["scope_resolution_error"] == {"code": "empty_scope"}


def test_normalize_legacy_inverted_room_agent_set():
    inverted = {"Agent One": "550e8400-e29b-41d4-a716-446655440000"}

    assert normalize_room_agent_set(inverted) == {
        "550e8400-e29b-41d4-a716-446655440000": "Agent One"
    }
