from __future__ import annotations

from typing import Protocol, runtime_checkable

from common.dto import ExecutionAck, ExecutionRequest
from common.json_types import JsonValue
from models.response import (
    RoomCenterRoomMessageResponse,
    RoomCenterRoomSettingResponse,
)


@runtime_checkable
class ChatRooms(Protocol):
    async def create_room(
        self,
        *,
        owner_id: str,
        owner_name: str | None,
        room_name: str | None,
        extend_info: dict[str, JsonValue] | None,
        membership_seed_input: str | None,
        room_agent_ids: list[str] | None,
        seed_group_id: str | None,
        seed_all_current_agents: bool | None,
    ) -> RoomCenterRoomSettingResponse: ...
    async def get_room(self, conversation_id: str) -> RoomCenterRoomSettingResponse: ...
    async def list_rooms_for_owner(
        self, owner_id: str
    ) -> RoomCenterRoomSettingResponse: ...
    async def list_room_history(
        self, owner_id: str
    ) -> RoomCenterRoomSettingResponse: ...
    async def rename_room(
        self, conversation_id: str, room_name: str
    ) -> RoomCenterRoomSettingResponse: ...
    async def update_history_fields(
        self,
        conversation_id: str,
        *,
        is_pinned: bool | None,
        pin_order: float | None,
    ) -> RoomCenterRoomSettingResponse: ...
    async def update_room_default_mode(
        self,
        conversation_id: str,
        *,
        use_supervisor: bool,
    ) -> bool: ...
    async def delete_room(
        self, conversation_id: str, *, requesting_user_id: str
    ) -> RoomCenterRoomSettingResponse: ...
    async def read_messages(
        self,
        conversation_id: str,
        *,
        limit: int | None,
        cursor: str | None,
    ) -> RoomCenterRoomMessageResponse: ...


@runtime_checkable
class ChatOrchestratorPort(Protocol):
    """Room chat's entry into the bundled orchestrator.

    The rooms routes reach it on ``app.state``; the composition root sets it
    from PR 3. Methods are added by the PR that first calls them.
    """

    async def accept(self, request: ExecutionRequest) -> ExecutionAck:
        """Store a chat send and start its turn, or refuse it as the room's
        send does today."""
        ...


__all__ = ["ChatOrchestratorPort", "ChatRooms"]
