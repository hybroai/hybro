from datetime import UTC, datetime

import pytest
from pydantic import ValidationError as PydanticValidationError

from common.dto import (
    AgentCardSnapshot,
    AgentInfo,
    AgentMessageFinal,
    CreateRoomRequest,
    ExecutionAck,
    ExecutionRequest,
    HITLRequestEvent,
    HITLResolvedEvent,
    LLMResponse,
    MembershipSeed,
    MessageRecord,
    ProcessingStatusEvent,
    RoomInfo,
    RoomMembers,
    RunEventNotification,
    RunInfo,
    RunState,
    SavedUserMessage,
    TaskSubmittedEvent,
    TaskUpdateEvent,
)
from delivery.translator import to_sse_frame
from llm_gateway.model_registry import ModelInfo


def _members(agent_set: dict[str, str] | None = None) -> RoomMembers:
    return RoomMembers(
        agent_set=agent_set or {},
        membership_origin="manual",
        membership_origin_status="manual",
    )


def test_common_dtos_can_be_instantiated():
    now = datetime.now(UTC)

    AgentInfo(agent_id="a1", name="Agent", status="active")
    AgentCardSnapshot(agent_id="a1", url="http://agent", name="Agent", raw_card={})
    MessageRecord(
        conversation_id="r1",
        message_id="m1",
        message_type="user",
        content={},
        created_at=now,
    )
    MembershipSeed(mode="manual", agent_ids=["a1"])
    members = _members({"a1": "Agent"})
    RoomInfo(
        conversation_id="r1",
        room_name="Room",
        owner_id="u1",
        owner_name="User",
        agent_ids=["a1"],
        created_at=now,
    )
    CreateRoomRequest(
        owner_id="u1",
        owner_name="User",
        room_name="Room",
        membership=members,
    )
    SavedUserMessage(
        conversation_id="r1",
        message_id="m1",
        user_id="u1",
        user_name="User",
        message={},
    )
    ExecutionRequest(
        conversation_id="r1", message_text="hello", sender_id="u1", sender_name="User"
    )
    ExecutionAck(
        conversation_id="r1",
        message_id="m1",
        user_id="u1",
        user_name="User",
        message={},
    )
    RunInfo(run_id="run1", conversation_id="r1", state=RunState.PROCESSING)
    ProcessingStatusEvent(conversation_id="r1", message_id="m1", status="processing")
    RunEventNotification(
        conversation_id="r1",
        event_id="e1",
        run_id="run1",
        seq=1,
        run_event_type="turn_start",
        payload={"internal_turn_id": "turn-1", "attempt": 1},
        correlation_id="cr1",
    )
    AgentMessageFinal(
        conversation_id="r1",
        message_id="m1",
        agent_id="a1",
        content={"text": "done"},
    )
    HITLRequestEvent(
        conversation_id="r1",
        request_id="h1",
        prompt="Continue?",
        prompt_type="text",
        source="agent",
        message_id="m1",
    )
    HITLResolvedEvent(
        conversation_id="r1", request_id="h1", message_id="m1", source="agent"
    )
    TaskSubmittedEvent(
        conversation_id="r1",
        message_id="m1",
        task_id="t1",
        agent_name="Agent",
    )
    TaskUpdateEvent(conversation_id="r1", message_id="m1", status="working")
    LLMResponse(content="ok", model="test")
    ModelInfo(
        model_id="m1",
        logical_name="test",
        provider="openai",
        capabilities=[],
        max_context_tokens=1,
    )


def test_removed_dtos_are_not_exported():
    import common.dto as dto

    removed_names = {
        "InternalDomainEvent",
        "RunStateChanged",
        "AgentRegistered",
        "DeliveryEnvelope",
        "EmbeddingResult",
        "ExecutionResult",
        "FileMetadata",
        "GatewayDiscoveryAgentResult",
        "GatewayDiscoveryResponse",
        "GatewayRequest",
        "GatewayResponse",
        "GatewayRoute",
        "InternalEvent",
        "LLMRequest",
        "NotificationPayload",
        "RateLimitInfo",
        "RateLimitResult",
        "RoomCreated",
        "RoomMembership",
        "RoomMemoryGenerationInput",
        "RoomMessageSummary",
        "RoomSummary",
        "SSEEvent",
        "WorkflowState",
    }

    assert removed_names.isdisjoint(dto.__all__)
    assert removed_names.isdisjoint(vars(dto))
    assert dto.FileInfo


def test_create_room_request_requires_its_members():
    members = _members()
    request = CreateRoomRequest(
        owner_id="u1",
        owner_name="User",
        room_name="Room",
        membership=members,
    )

    assert request.membership == members
    with pytest.raises(PydanticValidationError) as exc_info:
        CreateRoomRequest(owner_id="u1", owner_name="User", room_name="Room")
    assert exc_info.value.errors()[0]["loc"] == ("membership",)


def test_create_room_request_is_unhashable_to_avoid_any_payload_hash_contract():
    request = CreateRoomRequest(
        owner_id="u1",
        owner_name="User",
        room_name="Room",
        membership=_members(),
        extend_info={"a": 1},
    )

    with pytest.raises(TypeError):
        hash(request)


def test_create_room_request_payloads_are_frozen():
    request = CreateRoomRequest(
        owner_id="u1",
        owner_name="User",
        room_name="Room",
        membership=_members(),
        extend_info={"a": 1},
    )

    assert type(request.extend_info).__name__ == "FrozenDict"
    with pytest.raises(TypeError):
        request.extend_info["a"] = 2


def test_frozen_containers_support_deepcopy_without_losing_immutability():
    """Deepcopy must not raise through FrozenDict/FrozenList mutators."""
    from copy import deepcopy

    from common.dto.base import FrozenDict, FrozenList

    frozen_dict = FrozenDict({"nested": FrozenList([1, 2])})
    copied = deepcopy(frozen_dict)
    assert copied == frozen_dict
    assert isinstance(copied, FrozenDict)
    assert isinstance(copied["nested"], FrozenList)
    assert copied is not frozen_dict
    assert copied["nested"] is not frozen_dict["nested"]
    with pytest.raises(TypeError):
        copied["nested"].append(3)


def test_frozen_dto_deepcopy_is_isolated_and_still_immutable():
    """Frozen DTO deep copies must succeed (pydantic model_copy(deep=True))
    and produce an equal, independent, still-immutable instance."""
    from copy import deepcopy

    request = CreateRoomRequest(
        owner_id="u1",
        owner_name="User",
        room_name="Room",
        membership=_members(),
        extend_info={"a": 1},
    )
    copied = deepcopy(request)
    assert copied is not request
    assert copied == request
    assert type(copied.extend_info).__name__ == "FrozenDict"
    with pytest.raises(TypeError):
        copied.extend_info["a"] = 2
    with pytest.raises(PydanticValidationError):
        copied.owner_id = "u2"


def test_frozen_dto_model_copy_deep_true_does_not_raise():
    """pydantic invokes __deepcopy__() without a memo argument; deep copies of
    FrozenDTOs must keep working through model_copy(deep=True)."""
    request = CreateRoomRequest(
        owner_id="u1",
        owner_name="User",
        room_name="Room",
        membership=_members(),
        extend_info={"a": 1},
    )

    copied = request.model_copy(deep=True)

    assert copied is not request
    assert copied == request
    assert type(copied.extend_info).__name__ == "FrozenDict"
    with pytest.raises(TypeError):
        copied.extend_info["a"] = 2


def test_hitl_delivery_event_has_no_orchestration_run_link():
    event = HITLRequestEvent(
        conversation_id="room-1",
        request_id="hitl-1",
        message_id="display-msg-1",
        source="supervisor",
        prompt="Clarify the scope",
        prompt_type="text",
        related_message_id="user-msg-1",
    )

    assert "orchestration_run_id" not in HITLRequestEvent.model_fields
    assert "orchestration_run_id" not in event.model_dump()
    frame = to_sse_frame(event, timestamp=datetime(2026, 7, 5, 12, 0, tzinfo=UTC))

    assert frame["data"]["message_id"] == "display-msg-1"
    assert frame["data"]["related_message_id"] == "user-msg-1"
    assert "orchestration_run_id" not in frame["data"]
    assert "lifecycle_message_id" not in frame["data"]
