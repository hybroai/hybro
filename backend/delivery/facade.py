import asyncio
from typing import Any

from common.dto import (
    DeliveryEvent,
)
from common.protocols import EventPublisher, RedisKV
from delivery.config import DeliveryConfig
from delivery.types import SSETransport


class DeliveryFacade:
    def __init__(
        self,
        *,
        event_publisher: EventPublisher,
        sse_transport: SSETransport,
        event_bus: Any,
        redis_kv: RedisKV | None,
        config: DeliveryConfig,
        instance_id: str,
    ) -> None:
        self.event_publisher = event_publisher
        self.sse_transport = sse_transport
        self._event_publisher = event_publisher
        self._sse_transport = sse_transport
        self._event_bus = event_bus
        self._redis_kv = redis_kv
        self.config = config
        self.instance_id = instance_id
        self._delivery_kv_connected = False
        self._delivery_pubsub_connected = False
        self._started = False
        self._kv_closed = False

    @property
    def delivery_kv_connected(self) -> bool:
        return self._delivery_kv_connected

    @property
    def delivery_pubsub_connected(self) -> bool:
        return self._delivery_pubsub_connected

    @property
    def redis_connected(self) -> bool:
        return self.delivery_kv_connected

    @property
    def broker_connected(self) -> bool:
        return self.delivery_pubsub_connected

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

    async def refresh_health(self) -> None:
        if self._redis_kv is None:
            self._delivery_kv_connected = False
        else:
            try:
                self._delivery_kv_connected = await self._redis_kv.ping()
            except Exception:
                self._delivery_kv_connected = False

        try:
            await self._event_bus.refresh_health()
            self._delivery_pubsub_connected = bool(self._event_bus.is_connected)
        except Exception:
            self._delivery_pubsub_connected = False

    async def start(self) -> None:
        started: list[str] = []
        try:
            await self._event_bus.start()
            started.append("bus")
            await self.refresh_health()
            self._started = True
        except Exception:
            await self._rollback_start(started)
            raise

    async def stop(self) -> None:
        if not self._started:
            await self._close_kv_once()
            return
        await self._sse_transport.close_all_connections()
        await self._event_bus.stop()
        await self._close_kv_once()
        self._started = False

    def set_draining(self, draining: bool) -> None:
        self._sse_transport.set_draining(draining)

    async def drain(self, timeout: float) -> None:
        """Refuse new streams, then wait up to ``timeout`` for open ones to end,
        the room streams and the client event streams' listeners."""
        self.set_draining(True)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        transport = self._sse_transport
        while (
            transport.active_connection_count() > 0
            or transport.active_listener_count() > 0
        ) and loop.time() < deadline:
            await asyncio.sleep(0.1)

    async def _rollback_start(self, started: list[str]) -> None:
        if "bus" in started:
            await self._event_bus.stop()
        self._started = False

    async def _close_kv_once(self) -> None:
        if self._redis_kv is not None and not self._kv_closed:
            await self._redis_kv.close()
            self._kv_closed = True


__all__ = ["DeliveryFacade"]
