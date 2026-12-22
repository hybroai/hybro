from typing import Protocol, runtime_checkable


@runtime_checkable
class RoomDistributedLock(Protocol):
    async def acquire(
        self, conversation_id: str, owner: str, ttl: int
    ) -> bool | None: ...
    async def renew(
        self, conversation_id: str, owner: str, ttl: int
    ) -> bool | None: ...
    async def release(self, conversation_id: str, owner: str) -> None: ...


__all__ = [
    "RoomDistributedLock",
]
