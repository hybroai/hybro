from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from common.dto import CancellationAck, ExecutionAck, ExecutionRequest, RunInfo
from common.dto.execution import OwnerCancelCause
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


class ChatQuestionRefused(Exception):  # noqa: N818
    """The orchestrator refused a card answer or cancel: the HTTP ``status``
    and a fixed ``detail`` (text, or today's ``delivery_uncertain`` body)."""

    def __init__(self, status: int, detail: str | dict[str, str]) -> None:
        super().__init__(status)
        self.status = status
        self.detail = detail


@runtime_checkable
class ChatOrchestratorPort(Protocol):
    """Room chat's entry into the bundled orchestrator.

    The rooms routes reach it on ``app.state``; the composition root sets it
    from PR 3. Methods are added by the PR that first needs them; PR 7 calls
    ``cancel`` and ``active_turns``, and wires the rooms' HITL routes to
    ``pending_questions``, ``answer_question`` and ``cancel_question``
    (until then only the scenario rig's test routes reach them).
    """

    async def accept(self, request: ExecutionRequest) -> ExecutionAck:
        """Store a chat send and start its turn, or refuse it as the room's
        send does today."""
        ...

    async def cancel(
        self,
        conversation_id: str,
        message_id: str,
        *,
        requested_by_user_id: str,
        cause: OwnerCancelCause = "user_requested",
    ) -> CancellationAck | None:
        """Cancel the turn of a room message; ``None`` when it has none."""
        ...

    async def active_turns(self, room_ids: list[str]) -> list[RunInfo]:
        """The open turns of the rooms, mapped as the canonical Runs are."""
        ...

    async def pending_questions(self, room_id: str) -> list[dict[str, Any]]:
        """The room's shown cards, one entry per request, in the pending
        HITL list's fields."""
        ...

    async def answer_question(
        self,
        room_id: str,
        interaction_id: str,
        answers: list[dict[str, Any]],
        client_request_id: str | None,
    ) -> dict[str, Any]:
        """Answer a shown card; raises ``ChatQuestionRefused``."""
        ...

    async def cancel_question(
        self,
        room_id: str,
        interaction_id: str,
        expected_interaction_version: int,
        client_request_id: str | None,
        *,
        requested_by_user_id: str,
    ) -> dict[str, Any]:
        """Cancel a shown card and its turn; raises ``ChatQuestionRefused``."""
        ...


__all__ = ["ChatOrchestratorPort", "ChatQuestionRefused", "ChatRooms"]
