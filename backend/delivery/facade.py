import asyncio
from typing import Any

from common.dto import (
    DeliveryEvent,
)
from common.protocols import EventPublisher
from delivery.config import DeliveryConfig
from delivery.types import SSETransport


class DeliveryFacade:
    def __init__(
        self,
        *,
        event_publisher: EventPublisher,
        sse_transport: SSETransport,
        config: DeliveryConfig,
        instance_id: str,
    ) -> None:
        self.event_publisher = event_publisher
        self.sse_transport = sse_transport
        self._event_publisher = event_publisher
        self._sse_transport = sse_transport
        self.config = config
        self.instance_id = instance_id

    async def emit(self, event: DeliveryEvent) -> bool:
        result = await self._event_publisher.emit(event)
        return result is not False

    async def open_connection(self, conversation_id: str) -> Any:
        return await self._sse_transport.open_connection(conversation_id)

    async def add_connection(self, conversation_id: str) -> Any:
        return await self.open_connection(conversation_id)

    async def remove_connection(self, conversation_id: str, connection_id: str) -> None:
        await self._sse_transport.remove_connection(conversation_id, connection_id)

    def get_room_status(self, conversation_id: str) -> dict:
        return self._sse_transport.get_room_status(conversation_id)

    @property
    def room_connections(self) -> dict:
        return self._sse_transport.room_connections

    async def stop(self) -> None:
        await self._sse_transport.close_all_connections()

    def set_draining(self, draining: bool) -> None:
        self._sse_transport.set_draining(draining)

    async def drain(self, timeout: float) -> None:
        """Refuse new streams, then wait up to ``timeout`` for open ones to end."""
        self.set_draining(True)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while (
            self._sse_transport.active_connection_count() > 0 and loop.time() < deadline
        ):
            await asyncio.sleep(0.1)


__all__ = ["DeliveryFacade"]
