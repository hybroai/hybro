from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from api_gateway.routes.room_routes import send_message
from chat.orchestrator.contracts.fingerprint import (
    IDEMPOTENCY_FINGERPRINT_VERSION,
    execution_request_fingerprint_payload,
)
from common.dto.execution import ExecutionRequest
from tests.conftest import FakeChatOrchestrator


def test_request_uses_canonical_mode_and_mention_scope() -> None:
    request = ExecutionRequest(
        conversation_id="room-1",
        sender_id="user-1",
        mode="supervisor",
        agent_scope={"source": "mention", "agent_ids": ["b", "a"]},
    )

    payload = execution_request_fingerprint_payload(request)

    assert IDEMPOTENCY_FINGERPRINT_VERSION == 2
    assert payload["mode"] == "supervisor"
    assert payload["agent_scope"] == {
        "source": "mention",
        "agent_ids": ["a", "b"],
    }
    assert "selected_agent_ids" not in payload
    assert "message_target_mode" not in payload


def test_saved_group_scope_contains_only_server_resolved_group_id() -> None:
    request = ExecutionRequest(
        conversation_id="room-1",
        sender_id="user-1",
        mode="direct",
        agent_scope={"source": "saved_group", "group_id": "group-1"},
    )
    assert request.agent_scope.model_dump() == {
        "source": "saved_group",
        "group_id": "group-1",
    }


@pytest.mark.parametrize(
    "agent_scope",
    [
        {"source": "mention", "agent_ids": ["agent-1"], "extra": True},
        {"source": "room_default", "agent_ids": ["agent-1"]},
        {"source": "all_agents", "group_id": "group-1"},
        {"source": "saved_group", "group_id": "group-1", "agent_ids": []},
    ],
)
def test_every_agent_scope_variant_forbids_extra_fields(agent_scope) -> None:
    with pytest.raises(ValidationError):
        ExecutionRequest(
            conversation_id="room-1",
            sender_id="user-1",
            mode="direct",
            agent_scope=agent_scope,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("group_id", ["room_team", "all_agents"])
async def test_saved_group_rejects_reserved_group_ids(group_id: str) -> None:
    request = MagicMock()
    request.json = AsyncMock(
        return_value={
            "message": "hello",
            "client_request_id": "request-1",
            "mode": "direct",
            "agent_scope": {"source": "saved_group", "group_id": group_id},
        }
    )

    response = await send_message(
        "room-1",
        request,
        MagicMock(user_id="user-1"),
        store=MagicMock(),
        orchestrator=FakeChatOrchestrator(),
    )

    assert response.status_code == 400
    assert response.error == "saved_group agent_scope.group_id cannot be reserved"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "agent_scope",
    [
        {"source": "mention", "agent_ids": ["agent-1"]},
        {"source": "room_default"},
        {"source": "all_agents"},
        {"source": "saved_group", "group_id": "group-1"},
    ],
)
async def test_send_message_hands_each_canonical_scope_to_accept(agent_scope) -> None:
    request = MagicMock()
    request.json = AsyncMock(
        return_value={
            "message": {"message_content": {"message_text": "hello"}},
            "client_request_id": "request-1",
            "mode": "supervisor",
            "agent_scope": agent_scope,
        }
    )
    user = SimpleNamespace(user_id="user-1", username="User", email=None)
    store = SimpleNamespace(
        get_room_by_room_id=AsyncMock(
            return_value=SimpleNamespace(room_owner_id="user-1")
        )
    )
    orchestrator = FakeChatOrchestrator()

    response = await send_message(
        "room-1", request, user, store=store, orchestrator=orchestrator
    )

    assert response.success is True
    (execution_request,) = orchestrator.accepted
    assert execution_request.agent_scope.model_dump() == agent_scope


def test_mention_scope_must_be_non_empty_and_debate_is_not_a_mode() -> None:
    with pytest.raises(ValidationError):
        ExecutionRequest(
            conversation_id="room-1",
            sender_id="user-1",
            mode="supervisor",
            agent_scope={"source": "mention", "agent_ids": []},
        )
    with pytest.raises(ValidationError):
        ExecutionRequest(
            conversation_id="room-1",
            sender_id="user-1",
            mode="debate",
            agent_scope={"source": "room_default"},
        )
