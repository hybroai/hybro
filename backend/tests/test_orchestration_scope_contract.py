from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from api_gateway.routes.room_routes import send_message
from common.dto import ExecutionRequest
from tests.conftest import FakeChatOrchestrator


def test_execution_request_accepts_only_canonical_scope() -> None:
    request = ExecutionRequest(
        conversation_id="room-1",
        sender_id="user-1",
        mode="supervisor",
        agent_scope={"source": "mention", "agent_ids": ["agent-1", "agent-2"]},
    )

    assert request.mode == "supervisor"
    assert request.agent_scope.source == "mention"
    assert request.agent_scope.agent_ids == ["agent-1", "agent-2"]
    assert not hasattr(request, "selected_agent_ids")


@pytest.mark.asyncio
async def test_send_message_persists_changed_mode_before_execution_and_ack(
    mock_user,
    sample_room,
    sample_user_message,
    patch_chat_rooms_deps,
):
    request = MagicMock()
    request.json = AsyncMock(
        return_value={
            "message": sample_user_message.model_dump(mode="json"),
            "client_request_id": "scope-v2-1",
            "mode": "supervisor",
            "agent_scope": {"source": "mention", "agent_ids": ["agent-1"]},
        }
    )
    sample_room.extend_info = {"use_supervisor": False, "preserved": "value"}
    patch_chat_rooms_deps["db_service"].get_room_by_room_id.return_value = sample_room
    call_order: list[str] = []

    async def update_mode(*_args, **_kwargs):
        call_order.append("persist_mode")
        return True

    orchestrator = FakeChatOrchestrator()
    accept = orchestrator.accept

    async def accept_in_order(request):
        call_order.append("accept")
        return await accept(request)

    orchestrator.accept = accept_in_order

    patch_chat_rooms_deps[
        "chat_rooms"
    ].update_room_default_mode.side_effect = update_mode

    response = await send_message(
        sample_room.conversation_id,
        request,
        mock_user,
        store=patch_chat_rooms_deps["db_service"],
        orchestrator=orchestrator,
        rooms=patch_chat_rooms_deps["chat_rooms"],
    )

    assert response.success is True
    assert call_order == ["persist_mode", "accept"]
    patch_chat_rooms_deps[
        "chat_rooms"
    ].update_room_default_mode.assert_awaited_once_with(
        sample_room.conversation_id,
        use_supervisor=True,
    )
    (execution_request,) = orchestrator.accepted
    assert execution_request.mode == "supervisor"
    assert execution_request.agent_scope.model_dump() == {
        "source": "mention",
        "agent_ids": ["agent-1"],
    }


@pytest.mark.asyncio
async def test_send_message_stops_before_execution_when_mode_write_fails(
    mock_user,
    sample_room,
    sample_user_message,
    patch_chat_rooms_deps,
):
    sample_room.extend_info = {"use_supervisor": False}
    request = MagicMock()
    request.json = AsyncMock(
        return_value={
            "message": sample_user_message.model_dump(mode="json"),
            "client_request_id": "mode-write-failure",
            "mode": "supervisor",
            "agent_scope": {"source": "room_default"},
        }
    )
    patch_chat_rooms_deps["db_service"].get_room_by_room_id.return_value = sample_room
    patch_chat_rooms_deps["chat_rooms"].update_room_default_mode.return_value = False

    with pytest.raises(HTTPException) as exc_info:
        await send_message(
            sample_room.conversation_id,
            request,
            mock_user,
            store=patch_chat_rooms_deps["db_service"],
            orchestrator=patch_chat_rooms_deps["chat_orchestrator"],
            rooms=patch_chat_rooms_deps["chat_rooms"],
        )

    assert exc_info.value.status_code == 500
    assert patch_chat_rooms_deps["chat_orchestrator"].accepted == []


@pytest.mark.asyncio
async def test_send_message_rejects_debate_mode(
    mock_user,
    sample_room,
    sample_user_message,
    patch_chat_rooms_deps,
):
    request = MagicMock()
    request.json = AsyncMock(
        return_value={
            "message": sample_user_message.model_dump(mode="json"),
            "client_request_id": "scope-v2-2",
            "mode": "debate",
            "agent_scope": {"source": "room_default"},
        }
    )

    response = await send_message(
        sample_room.conversation_id,
        request,
        mock_user,
        store=patch_chat_rooms_deps["db_service"],
        orchestrator=patch_chat_rooms_deps["chat_orchestrator"],
    )

    assert response.status_code == 400
    assert "direct, supervisor" in (response.error or "")
    assert patch_chat_rooms_deps["chat_orchestrator"].accepted == []
