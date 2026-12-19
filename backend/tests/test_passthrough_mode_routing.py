"""Passthrough request mode on the room path and its settings.

The request mode is persisted on the user message, refused by the chat route,
and the passthrough settings keep their bounds.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from api_gateway.routes.room_routes import send_message
from common.config.loader import Settings
from conversation.dto import UserMessageInsertResult
from conversation.message_sending import RoomMessageSender
from conversation.preflight import MessagePreflight
from conversation.runtime import ConversationRuntime
from models.request import RoomCenterUserMessageRequest
from models.room import MessageContent, Room, RoomUserMessage
from tests.conftest import FakeChatOrchestrator


def _user_message(extend_info: dict) -> RoomUserMessage:
    return RoomUserMessage(
        conversation_id="room-1",
        message_id="msg-1",
        user_id="owner-1",
        message_content=MessageContent(message_text="plan a trip"),
        extend_info=extend_info,
    )


# -- Persisted mode on the user message -------------------------------------


def _runtime_for_persist(monkeypatch) -> tuple[ConversationRuntime, list[dict]]:
    svc = object.__new__(ConversationRuntime)
    svc._store = MagicMock()
    svc._store.get_room_by_room_id = AsyncMock(
        return_value=Room(
            conversation_id="room-1",
            room_name="Room",
            room_owner_id="owner-1",
            room_owner_name="Owner",
            room_agent_set={},
            extend_info={},
        )
    )
    svc._bound = False
    svc._facade = None
    facade = AsyncMock()
    facade.get_user_message_by_idempotency_key.return_value = None
    svc.bind_facade(facade)
    monkeypatch.setattr(
        RoomMessageSender,
        "_resolve_and_apply_attachments",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        RoomMessageSender, "_materialize_room_quote", AsyncMock(return_value=None)
    )
    persisted: list[dict] = []

    async def persist(user_message, **_kwargs):
        persisted.append(dict(user_message.extend_info))
        user_message.message_id = "server-message"
        return UserMessageInsertResult(
            message_id="server-message", created=True, document={}
        )

    monkeypatch.setattr(
        RoomMessageSender, "_persist_user_message", AsyncMock(side_effect=persist)
    )
    return svc, persisted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requested", "stored"),
    [
        ("passthrough", "passthrough"),
        ("direct", "direct"),
        ("supervisor", "supervisor"),
        ("autonomous", "direct"),
    ],
)
async def test_persist_message_stores_request_mode(requested, stored, monkeypatch):
    svc, persisted = _runtime_for_persist(monkeypatch)
    request = RoomCenterUserMessageRequest(
        conversation_id="room-1",
        user_id="owner-1",
        client_request_id="cr-1",
        message=RoomUserMessage(
            conversation_id="room-1",
            message_id="",
            user_id="owner-1",
            message_content=MessageContent(message_text="plan a trip"),
        ),
        extend_info={
            "execution_mode": requested,
            "agent_scope": {"source": "all_agents"},
        },
    )

    response, _context = await svc.persist_message_to_room(
        request,
        target_group="all_agents",
        idempotency_fingerprint="fp-1",
        idempotency_fingerprint_version=1,
    )

    assert response.success is True
    assert persisted[0]["execution_mode"] == stored


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requested", "stored"),
    [
        ("passthrough", "passthrough"),
        ("direct", "direct"),
        ("supervisor", "supervisor"),
        (None, "direct"),
    ],
)
async def test_orchestration_envelope_persists_request_mode(requested, stored):
    store = MagicMock()
    store.update_room_user_message_by_message_id = AsyncMock(return_value=True)
    extend_info = {"agent_scope": {"source": "mention", "agent_ids": ["agent-1"]}}
    if requested is not None:
        extend_info["execution_mode"] = requested
    request = RoomCenterUserMessageRequest(
        conversation_id="room-1",
        user_id="owner-1",
        client_request_id="cr-1",
        message=_user_message({}),
        extend_info=extend_info,
    )
    user_message = _user_message({"execution_mode": stored, "quoted_text": "q"})

    result = await MessagePreflight(
        store=store, target_scope=None
    ).prepare_orchestration_envelope(
        request,
        user_message,
        {"agent-1": "Agent One"},
        explicit_mentions=None,
        client_request_id="cr-1",
    )

    assert result.success is True
    persisted = store.update_room_user_message_by_message_id.await_args.args[1]
    assert persisted.extend_info["execution_mode"] == stored
    assert persisted.extend_info["candidate_agent_ids"] == ["agent-1"]
    assert persisted.extend_info["quoted_text"] == "q"


# -- Chat route ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_route_still_rejects_passthrough_mode():
    orchestrator = FakeChatOrchestrator()
    request = MagicMock()
    request.json = AsyncMock(
        return_value={
            "client_request_id": "cr-1",
            "mode": "passthrough",
            "message": {"message_content": {"message_text": "hi"}},
            "agent_scope": {"source": "mention", "agent_ids": ["agent-1"]},
        }
    )

    response = await send_message(
        "room-1",
        request,
        user=SimpleNamespace(user_id="owner-1"),
        store=MagicMock(),
        orchestrator=orchestrator,
        rooms=MagicMock(),
    )

    assert response.success is False
    assert response.status_code == 400
    assert "direct, supervisor" in (response.error or "")
    assert orchestrator.accepted == []


# -- Configuration ----------------------------------------------------------


def test_passthrough_settings_defaults():
    settings = Settings()

    assert settings.orchestrator_passthrough_deadline_seconds == 300.0
    assert settings.orchestrator_passthrough_max_transport_retries_per_call == 2


@pytest.mark.parametrize(
    "field",
    [
        "orchestrator_passthrough_deadline_seconds",
        "orchestrator_passthrough_max_transport_retries_per_call",
    ],
)
def test_passthrough_settings_reject_zero(field):
    with pytest.raises(ValidationError):
        Settings.model_validate({field: 0})


def test_session_start_grace_default_and_bounds():
    settings = Settings()

    assert settings.session_run_start_grace_seconds == 10.0
    field = "session_run_start_grace_seconds"
    with pytest.raises(ValidationError):
        Settings.model_validate({field: 0})
    assert Settings.model_validate({field: 5}).model_dump()[field] == 5


def test_session_send_no_longer_has_a_wait_setting():
    # Sends return a receipt at once, so the old wait field is unknown.
    with pytest.raises(ValidationError):
        Settings.model_validate({"session_send_wait_seconds": 30})
