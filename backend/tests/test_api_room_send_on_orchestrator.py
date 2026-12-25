"""The rooms' send route hands a chat send to the bundled orchestrator.

The route checks the body and the room as before, then calls ``accept`` with
the ``ExecutionRequest`` it built, and answers the port's ack. It never calls
the execution engine: there is no engine dependency to call.
"""

from __future__ import annotations

import inspect
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI

from api_gateway.dependencies import (
    get_chat_orchestrator,
    get_chat_rooms,
    get_room_store,
)
from api_gateway.owner_session import get_current_user
from api_gateway.routes import room_routes
from api_gateway.routes.room_routes import send_message
from common.auth import ClerkUser
from common.dto import ExecutionAck
from models.request import INVALID_MESSAGE
from tests.conftest import FakeChatOrchestrator

OWNER = "owner-1"
ROOM = "room-1"


def _user() -> ClerkUser:
    return ClerkUser(user_id=OWNER, session_id="s", claims={"sub": OWNER})


def _store():
    return SimpleNamespace(
        get_room_by_room_id=AsyncMock(
            return_value=SimpleNamespace(
                room_owner_id=OWNER,
                owner_product="chat",
                extend_info={"use_supervisor": False},
            )
        )
    )


def _rooms():
    return SimpleNamespace(update_room_default_mode=AsyncMock(return_value=True))


def _request(body):
    request = MagicMock()
    request.json = AsyncMock(return_value=body)
    return request


BODY = {
    "message": {
        "message_content": {"message_text": "hello"},
        "related_message_id": "parent-1",
    },
    "client_request_id": "c7c9a000-0000-4000-8000-000000000010",
    "mode": "direct",
    "agent_scope": {"source": "mention", "agent_ids": ["agent-2", "agent-1"]},
}


def test_the_send_route_has_no_engine_dependency():
    parameters = inspect.signature(send_message).parameters

    assert "engine" not in parameters
    assert parameters["orchestrator"].default.dependency is get_chat_orchestrator


async def test_a_send_calls_accept_with_the_request_the_route_built(caplog):
    caplog.set_level(logging.INFO)
    orchestrator = FakeChatOrchestrator()

    response = await send_message(
        ROOM,
        _request(BODY),
        _user(),
        store=_store(),
        orchestrator=orchestrator,
        rooms=_rooms(),
    )

    assert response.success is True
    assert response.message_id == "new-message-id"
    (request,) = orchestrator.accepted
    assert request.conversation_id == ROOM
    assert request.sender_id == OWNER
    assert request.client_request_id == BODY["client_request_id"]
    assert request.parent_message_id == "parent-1"
    assert request.mode == "direct"
    assert request.agent_scope.model_dump() == BODY["agent_scope"]
    assert request.message["message_content"] == {"message_text": "hello"}
    (completed,) = [
        r for r in caplog.records if r.getMessage() == "gateway_send_message_completed"
    ]
    assert completed.client_request_id == BODY["client_request_id"]
    assert completed.message_id == "new-message-id"
    assert not [
        r
        for r in caplog.records
        if r.getMessage() == "gateway_send_message_background_scheduled"
    ]


async def test_a_refused_ack_is_answered_as_the_port_gave_it():
    orchestrator = FakeChatOrchestrator()
    refused = ExecutionAck(
        success=False,
        message_id=None,
        error="Another message is still being answered.",
        status_code=409,
    )
    orchestrator.accept = AsyncMock(return_value=refused)

    response = await send_message(
        ROOM,
        _request(BODY),
        _user(),
        store=_store(),
        orchestrator=orchestrator,
        rooms=_rooms(),
    )

    assert response.model_dump(exclude_none=True) == {
        key: value
        for key, value in refused.model_dump(exclude_none=True).items()
        if key in type(response).model_fields
    }


@pytest.mark.parametrize(
    "body",
    [
        {**BODY, "client_request_id": None},
        {**BODY, "mode": "debate"},
        {**BODY, "agent_scope": {"source": "saved_group", "group_id": "room_team"}},
        {**BODY, "agent_scope": {"source": "mention", "agent_ids": []}},
    ],
)
async def test_a_refusal_before_the_port_never_calls_accept(body):
    orchestrator = FakeChatOrchestrator()

    response = await send_message(
        ROOM,
        _request(body),
        _user(),
        store=_store(),
        orchestrator=orchestrator,
        rooms=_rooms(),
    )

    assert response.success is False
    assert response.status_code == 400
    assert orchestrator.accepted == []


@pytest.mark.parametrize(
    "change",
    [
        {"message": "hello"},
        {"attachments": "file-1"},
        {"attachments": 123},
        {"attachments": True},
        {"attachments": 0},
        {"attachments": {"file_id": "file-1"}},
        {"attachments": ["file-1"]},
        {"message": {**BODY["message"], "related_message_id": 7}},
    ],
)
async def test_a_message_that_cannot_be_read_is_refused(change):
    orchestrator = FakeChatOrchestrator()
    rooms = _rooms()

    response = await send_message(
        ROOM,
        _request({**BODY, **change}),
        _user(),
        store=_store(),
        orchestrator=orchestrator,
        rooms=rooms,
    )

    assert response.success is False
    assert (response.status_code, response.error) == (400, INVALID_MESSAGE)
    assert orchestrator.accepted == []
    rooms.update_room_default_mode.assert_not_awaited()


async def test_the_send_route_is_503_when_the_app_has_no_orchestrator():
    app = FastAPI()
    app.include_router(room_routes.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = _user
    app.dependency_overrides[get_room_store] = _store
    app.dependency_overrides[get_chat_rooms] = _rooms

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(f"/api/v1/rooms/{ROOM}/messages", json=BODY)

    assert response.status_code == 503
    assert response.json() == {"detail": "Room chat is unavailable"}
