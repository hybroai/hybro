from __future__ import annotations

from typing import Protocol, runtime_checkable


@runtime_checkable
class RoomOwnershipReader(Protocol):
    async def get_room_owner(self, conversation_id: str) -> str | None: ...


__all__ = [
    "RoomOwnershipReader",
]
