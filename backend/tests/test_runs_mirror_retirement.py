"""C2 step 8a: the public runs/run_events mirror is retired."""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from common.config.loader import REMOVED_FIELDS, Settings


def test_processing_status_emit_has_no_lifecycle_write_path():
    import chat.orchestrator.contracts.status_events as events

    parameters = inspect.signature(events.emit_room_processing_status).parameters
    for name in ("run_lifecycle", "run_event_enabled", "record_lifecycle"):
        assert name not in parameters, name
    for name in (
        "run_event_notification_from_payload",
        "_legacy_run_event_wire_type",
        "_build_terminal_projection",
        "_write_terminal_lifecycle",
    ):
        assert not hasattr(events, name), name


@pytest.mark.asyncio
async def test_room_processing_status_emits_the_public_event():
    from chat.orchestrator.contracts.status_events import (
        emit_room_processing_status,
    )

    publisher = SimpleNamespace(emit=AsyncMock())
    resolver = SimpleNamespace(
        resolve_client_request_id=AsyncMock(return_value="client-1")
    )

    await emit_room_processing_status(
        conversation_id="room-1",
        status="processing",
        message_id="message-1",
        event_publisher=publisher,
        client_request_id_resolver=resolver,
        details="Working",
    )

    event = publisher.emit.await_args.args[0]
    assert event.conversation_id == "room-1"
    assert event.message_id == "message-1"
    assert event.status == "processing"
    assert event.client_request_id == "client-1"
    assert event.details == {"message": "Working"}


def test_delivery_publisher_has_no_projection_settlement_seam():
    import delivery.event_publisher as event_publisher

    assert not hasattr(event_publisher, "ProjectionSettlementReader")


def test_task_lifecycle_store_keeps_only_client_request_id_correlation():
    from conversation.repository import ClientRequestIdStore

    public = {
        name
        for name, member in inspect.getmembers(ClientRequestIdStore)
        if callable(member) and not name.startswith("__")
    }

    assert public == {
        "resolve_client_request_id_for_agent_message",
        "resolve_client_request_id_for_message_id",
    }
    assert "runs" not in inspect.signature(ClientRequestIdStore).parameters


def test_processing_message_id_field_is_gone():
    from common.dto.room import RoomInfo
    from models.room import Room

    for model in (Room, RoomInfo):
        assert "processing_message_id" not in model.model_fields, model


def test_run_event_sse_setting_is_retired():
    assert "feature_run_event_sse" in REMOVED_FIELDS
    assert "feature_run_event_sse" not in Settings.model_fields
