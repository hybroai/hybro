"""Room ownership on the rooms' HITL routes.

Each route checks the room's owner before it reaches the chat orchestrator.
The chat branch itself is covered in ``test_api_hitl_chat_cards.py``.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from api_gateway.routes.hitl_routes import (
    cancel_hitl_interaction,
    get_pending_hitl_requests,
    respond_to_hitl_interaction,
)
from common.dto import HITLCancelCommand
from models.hitl import HITLBatchResponseRequest
from tests.conftest import FakeChatOrchestrator


def _room_ownership(owner_id):
    reader = MagicMock()
    reader.get_room_owner = AsyncMock(return_value=owner_id)
    return reader


class _UntouchedPort(FakeChatOrchestrator):
    """Fails the test if a route reaches the port before the ownership check."""

    async def holds_question(self, room_id, interaction_id):
        raise AssertionError("the port was reached before the ownership check")

    async def pending_questions(self, room_id):
        raise AssertionError("the port was reached before the ownership check")


async def _respond(room_id, user, reader):
    body = HITLBatchResponseRequest.model_validate(
        {
            "interaction_id": "interaction-1",
            "answers": [{"request_id": "question-1", "user_input": "answer"}],
            "client_request_id": "client-1",
        }
    )
    return await respond_to_hitl_interaction(
        room_id,
        body,
        user,
        orchestrator=_UntouchedPort(),
        room_ownership=reader,
    )


async def _pending(room_id, user, reader):
    return await get_pending_hitl_requests(
        room_id,
        user,
        orchestrator=_UntouchedPort(),
        room_ownership=reader,
    )


async def _cancel(room_id, user, reader):
    body = HITLCancelCommand(
        interaction_id="interaction-to-cancel",
        expected_interaction_version=1,
        client_request_id="cancel-1",
    )
    return await cancel_hitl_interaction(
        room_id,
        "interaction-to-cancel",
        body,
        user,
        orchestrator=_UntouchedPort(),
        room_ownership=reader,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("route", [_respond, _pending, _cancel])
async def test_another_users_room_is_403(route, mock_user_2, sample_room):
    with pytest.raises(HTTPException) as exc_info:
        await route(
            sample_room.conversation_id,
            mock_user_2,
            _room_ownership(sample_room.room_owner_id),
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "You do not have permission to access this room"


@pytest.mark.asyncio
@pytest.mark.parametrize("route", [_respond, _pending, _cancel])
async def test_an_unknown_room_is_404(route, mock_user, sample_room):
    with pytest.raises(HTTPException) as exc_info:
        await route(sample_room.conversation_id, mock_user, _room_ownership(None))

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Room not found"
