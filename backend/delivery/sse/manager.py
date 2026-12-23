import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime
from typing import Any

from common.observability import MetricsCollector, NoopMetricsCollector, get_logger
from common.observability import events as E
from delivery.config import DeliveryConfig
from delivery.sse.connection import SSEConnection
from delivery.types import TaskRunner

logger = get_logger(__name__)


class SSETransportImpl:
    def __init__(
        self,
        *,
        config: DeliveryConfig,
        now: Callable[[], datetime],
        id_factory: Callable[[], str],
        instance_id: str,
        task_runner: TaskRunner,
        metrics: MetricsCollector | None = None,
        room_seq_reader: Callable[[str], Awaitable[int | None]] | None = None,
        snapshot_provider: Callable[[str], Awaitable[dict[str, Any] | None]]
        | None = None,
    ) -> None:
        self.config = config
        self._now = now
        self._id_factory = id_factory
        self.instance_id = instance_id
        self._task_runner = task_runner
        self._metrics = metrics or NoopMetricsCollector()
        self._room_seq_reader = room_seq_reader
        self._snapshot_provider = snapshot_provider
        self.room_connections: dict[str, dict[str, SSEConnection]] = {}
        self.connection_rooms: dict[str, str] = {}
        self._draining = False
        self._record_connection_gauge()

    def connect(self, conversation_id: str, connection_id: str) -> AsyncIterator[dict]:
        async def iterator() -> AsyncIterator[dict]:
            connection = self._admit_connection(conversation_id, connection_id)
            try:
                while connection.is_active:
                    yield await connection.next_frame(
                        timeout=self.config.heartbeat_interval_seconds
                    )
            finally:
                await self.disconnect(connection_id)

        return iterator()

    async def disconnect(self, connection_id: str) -> None:
        conversation_id = self.connection_rooms.get(connection_id)
        if conversation_id is None:
            return
        await self.remove_connection(conversation_id, connection_id)

    async def open_connection(self, conversation_id: str) -> SSEConnection:
        return self._admit_connection(conversation_id, self._id_factory())

    async def remove_connection(self, conversation_id: str, connection_id: str) -> None:
        self._remove_connections(conversation_id, [connection_id])

    async def broadcast_frame_to_room(
        self, conversation_id: str, frame: dict[str, Any]
    ) -> int:
        connections = list(self.room_connections.get(conversation_id, {}).items())

        disconnected: list[str] = []
        delivered = 0
        for connection_id, connection in connections:
            if await connection.send_frame(frame):
                delivered += 1
            else:
                disconnected.append(connection_id)

        if disconnected:
            self._remove_connections(conversation_id, disconnected)

        # Boundary checkpoint (Room Stream Snapshot plan §7): a settled
        # terminal frame forces an immediate snapshot so slow/reconnecting
        # consumers converge on the final room state without waiting for
        # their own gap recovery.
        if self._snapshot_provider is not None and self._is_terminal_frame(frame):
            self._task_runner(
                self._enqueue_room_snapshot(conversation_id),
                name=f"delivery-snapshot-boundary-{conversation_id}",
            )
        return delivered

    async def _enqueue_room_snapshot(self, conversation_id: str) -> None:
        try:
            data = await self._snapshot_provider(conversation_id)
        except Exception:
            return
        if data is None:
            return
        frame = {
            "type": "snapshot",
            "timestamp": self._now().isoformat(),
            "conversation_id": conversation_id,
            "data": data,
        }
        await self.broadcast_frame_to_room(conversation_id, frame)

    def _is_terminal_frame(self, frame: dict[str, Any]) -> bool:
        frame_type = frame.get("type")
        data = frame.get("data")
        if not isinstance(data, dict):
            return False
        if frame_type in {"processing_status", "task_update"}:
            return data.get("status") in self.config.terminal_processing_statuses
        if frame_type == "run_event":
            # Terminal run facts carry a delivery_id; public trace kinds do not.
            return bool(data.get("delivery_id"))
        return False

    async def close_all_connections(self) -> None:
        connections = [
            connection
            for room_connections in self.room_connections.values()
            for connection in room_connections.values()
        ]
        self.room_connections.clear()
        self.connection_rooms.clear()
        for connection in connections:
            connection.close()
        self._record_connection_gauge()

    def get_room_status(self, conversation_id: str) -> dict[str, Any]:
        room_connections = self.room_connections.get(conversation_id, {})
        return {
            "conversation_id": conversation_id,
            "connection_count": len(room_connections),
            "connections": list(room_connections),
        }

    def set_draining(self, draining: bool) -> None:
        """While draining no stream is admitted."""
        self._draining = draining

    def _admit_connection(
        self, conversation_id: str, connection_id: str
    ) -> SSEConnection:
        if self._draining:
            # Expected during shutdown.
            logger.emit(
                E.SSE_SUBSCRIPTION_REFUSED,
                level=logging.INFO,
                conversation_id=conversation_id,
                reason="draining",
            )
            raise ConnectionRefusedError(
                "Server is draining - rejecting new SSE connections"
            )
        connection = SSEConnection(
            conversation_id=conversation_id,
            connection_id=connection_id,
            heartbeat_interval=self.config.heartbeat_interval_seconds,
            queue_maxsize=self.config.sse_connection_queue_maxsize,
            now=self._now,
            room_seq_reader=self._room_seq_reader,
            snapshot_provider=self._snapshot_provider,
        )
        self.room_connections.setdefault(conversation_id, {})[connection_id] = (
            connection
        )
        self.connection_rooms[connection_id] = conversation_id
        self._record_connection_gauge()
        return connection

    def _remove_connections(
        self, conversation_id: str, connection_ids: list[str]
    ) -> None:
        room_connections = self.room_connections.get(conversation_id)
        if not room_connections:
            return
        for connection_id in connection_ids:
            connection = room_connections.pop(connection_id, None)
            if self.connection_rooms.get(connection_id) == conversation_id:
                self.connection_rooms.pop(connection_id, None)
            if connection is not None:
                connection.close()
        if not room_connections:
            self.room_connections.pop(conversation_id, None)
        self._record_connection_gauge()

    def active_connection_count(self) -> int:
        return sum(len(connections) for connections in self.room_connections.values())

    def _record_connection_gauge(self) -> None:
        try:
            self._metrics.gauge(
                "hybro_delivery_sse_connections",
                self.active_connection_count(),
                {"worker_id": self.instance_id},
            )
        except Exception:
            return


__all__ = ["SSETransportImpl"]
