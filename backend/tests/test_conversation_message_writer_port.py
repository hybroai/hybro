"""C5 step 2: HITL writes to agent messages go through a conversation port."""

from __future__ import annotations

import inspect
from pathlib import Path

from tests.test_module_protocol_inventory import EXPECTED_METHODS

BACKEND = Path(__file__).resolve().parents[1]
WRITER_METHODS = {
    "persist_final_agent_message",
    "persist_hitl_interaction_metadata",
    "persist_hitl_request_id_on_message",
    "persist_hitl_user_answer",
    "persist_pending_hitl_on_agent_message",
    "update_agent_message_task_state",
}


def test_conversation_protocols_publish_the_writer_and_resolver_ports():
    from conversation import protocols

    assert EXPECTED_METHODS["conversation.protocols"] == {
        "ClientRequestIdResolver": {
            "resolve_client_request_id_for_agent_message",
            "resolve_client_request_id_for_message_id",
        },
        "ConversationMessageWriter": WRITER_METHODS,
    }
    assert set(protocols.__all__) == {
        "ClientRequestIdResolver",
        "ConversationMessageWriter",
        "FinalMessageWriteOutcome",
    }


def test_conversation_stores_implement_the_ports():
    from conversation.protocols import (
        ClientRequestIdResolver,
        ConversationMessageWriter,
    )
    from conversation.repository import ClientRequestIdStore, ConversationMessageStore

    message_store = ConversationMessageStore(
        room_agent_messages=object(),
        room_user_messages=object(),
        message_repository=object(),
    )

    assert isinstance(message_store, ConversationMessageWriter)
    assert isinstance(
        ClientRequestIdStore(message_store=message_store), ClientRequestIdResolver
    )


def test_sse_resolver_is_typed_against_the_port():
    from conversation.client_request_ids import SSEClientRequestIdResolver

    annotation = (
        inspect.signature(SSEClientRequestIdResolver).parameters["resolver"].annotation
    )
    assert "ClientRequestIdResolver" in str(annotation)


def test_container_injects_the_message_store_as_the_writer():
    source = (BACKEND / "container.py").read_text()

    assert "message_writer=message_store" in source
