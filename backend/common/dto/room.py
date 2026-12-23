from datetime import datetime
from typing import Any, Literal

from pydantic import Field

from common.dto.base import FrozenDTO


class MessageRecord(FrozenDTO):
    conversation_id: str
    message_id: str
    message_type: str
    content: dict[str, Any]
    created_at: datetime | None = None
    sender_id: str | None = None
    sender_name: str | None = None
    agent_id: str | None = None
    parent_message_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class MembershipSeed(FrozenDTO):
    mode: Literal["manual", "saved_group", "all_current_agents"]
    agent_ids: list[str] | None = None
    group_id: str | None = None
    requesting_user_id: str | None = None


class RoomMembers(FrozenDTO):
    """The agents a new room starts with (id to name), and where they came
    from."""

    agent_set: dict[str, str]
    membership_origin: str
    membership_origin_status: str
    source_group_id: str | None = None
    source_group_name: str | None = None


class RoomInfo(FrozenDTO):
    conversation_id: str
    room_name: str
    owner_id: str
    owner_name: str | None = None
    agent_ids: list[str] = Field(default_factory=list)
    agent_set: dict[str, str] = Field(default_factory=dict)
    membership_origin: str = "manual"
    membership_origin_status: str = "manual"
    source_group_id: str | None = None
    source_group_name: str | None = None
    created_at: datetime | None = None
    last_activity_at: datetime | None = None
    is_pinned: bool = False
    pin_order: float | None = None
    extend_info: dict[str, Any] | None = None
    owner_product: str = "chat"


class CreateRoomRequest(FrozenDTO):
    owner_id: str
    owner_name: str
    room_name: str
    membership_seed: MembershipSeed
    extend_info: dict[str, Any] | None = None
    owner_product: str = "chat"

    def __eq__(self, other: object) -> bool:
        if isinstance(other, CreateRoomRequest):
            return self.model_dump(mode="python") == other.model_dump(mode="python")
        return super().__eq__(other)

    __hash__ = None


class UserMessageInput(FrozenDTO):
    conversation_id: str
    message_text: str
    sender_id: str
    sender_name: str | None = None
    client_request_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class AgentMessageInput(FrozenDTO):
    conversation_id: str
    agent_id: str
    content: dict[str, Any] = Field(default_factory=dict)
    parent_message_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class SavedUserMessage(FrozenDTO):
    conversation_id: str
    message_id: str
    dispatch_root_message_id: str | None = None
    user_id: str
    user_name: str
    message: dict[str, Any] = Field(default_factory=dict)
    scope_resolution_error: dict[str, Any] | None = None


RoomMessageInfo = MessageRecord


__all__ = [
    "AgentMessageInput",
    "CreateRoomRequest",
    "MembershipSeed",
    "MessageRecord",
    "RoomInfo",
    "RoomMembers",
    "RoomMessageInfo",
    "SavedUserMessage",
    "UserMessageInput",
]
