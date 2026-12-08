"""The chat orchestrator's room-state owner (B4 plan 2.8, O3 (a)).

``room_files`` binds its owners before the orchestrator is built, and a
stale deletion may run in the cleaner's first pass at startup. This owner
is bound first and forwards to the orchestrator once it is attached; until
then a deletion waits, and answers not done after the wait or a failed
startup, so the cleaner retries it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

# How long a deletion waits for the orchestrator to be attached.
ATTACH_WAIT_SECONDS = 60.0


class ChatRoomStateOwner:
    """Forward ``delete_room_state`` to the attached orchestrator."""

    def __init__(self) -> None:
        self._delete: Callable[[str], Awaitable[bool]] | None = None
        self._settled = asyncio.Event()

    def attach(self, delete: Callable[[str], Awaitable[bool]]) -> None:
        """Forward to ``delete``, the orchestrator's ``delete_room_state``."""

        self._delete = delete
        self._settled.set()

    def fail(self) -> None:
        """The orchestrator did not start: release every waiting deletion,
        not done."""

        self._settled.set()

    async def delete_room_state(self, conversation_id: str) -> bool:
        try:
            await asyncio.wait_for(self._settled.wait(), ATTACH_WAIT_SECONDS)
        except TimeoutError:
            return False
        if self._delete is None:
            return False
        return await self._delete(conversation_id)


__all__ = ["ATTACH_WAIT_SECONDS", "ChatRoomStateOwner"]
