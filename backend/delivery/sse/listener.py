"""A wake-up listener on a room: told that the room's log may have grown.

It holds no frames. The client event stream reads the durable event log by
sequence and uses a listener only to know when to read again, so a slow
reader never drops anything and never holds frames in memory.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable


class RoomListener:
    """One listener; ``on_wake`` is called on each broadcast and wake.

    ``on_wake`` runs inside the broadcast and must not raise or block: the
    client event stream passes an ``asyncio.Event.set``.

    ``active`` is False once the transport ended it (shutdown) or it was
    closed; the transport calls ``on_wake`` once more when it ends it, so the
    owner of the listener notices at once.
    """

    def __init__(
        self,
        *,
        conversation_id: str,
        listener_id: str,
        on_wake: Callable[[], None],
        release: Callable[[RoomListener], Awaitable[None]],
    ) -> None:
        self.conversation_id = conversation_id
        self.listener_id = listener_id
        self._on_wake = on_wake
        self._release = release
        self._active = True
        self._closed = False

    @property
    def active(self) -> bool:
        return self._active

    def notify(self) -> None:
        if self._active:
            self._on_wake()

    def end(self) -> None:
        """End it from the transport's side: it wakes once, then never."""
        if self._active:
            self._active = False
            self._on_wake()

    async def close(self) -> None:
        """Leave the room; the last one out of a room unsubscribes it."""
        self._active = False
        if self._closed:
            return
        self._closed = True
        await self._release(self)


__all__ = ["RoomListener"]
