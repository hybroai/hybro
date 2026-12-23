import asyncio
import logging
from datetime import UTC, datetime

import pytest

from delivery.config import DeliveryConfig
from delivery.sse.manager import SSETransportImpl

NOW = datetime(2026, 5, 17, 12, 0, tzinfo=UTC)


def fixed_now():
    return NOW


def task_runner(coro, *, name=None):
    return asyncio.create_task(coro, name=name)


class FakeMetrics:
    def __init__(self):
        self.gauges: list[tuple[str, float, dict[str, str] | None]] = []

    def increment(self, name, value=1.0, tags=None):
        pass

    def gauge(self, name, value, tags=None):
        self.gauges.append((name, value, tags))

    def timing(self, name, value_ms, tags=None):
        pass


class IdFactory:
    def __init__(self):
        self.next_ids = ["conn-1", "conn-2", "conn-3"]
        self.calls = 0

    def __call__(self):
        value = self.next_ids[self.calls]
        self.calls += 1
        return value


def make_transport(
    *,
    config: DeliveryConfig | None = None,
    metrics: FakeMetrics | None = None,
    id_factory: IdFactory | None = None,
    snapshot_provider=None,
):
    return SSETransportImpl(
        config=config or DeliveryConfig(),
        now=fixed_now,
        id_factory=id_factory or IdFactory(),
        instance_id="worker-1",
        task_runner=task_runner,
        metrics=metrics,
        snapshot_provider=snapshot_provider,
    )


@pytest.mark.asyncio
async def test_open_connection_adds_room_maps_and_uses_id_factory():
    ids = IdFactory()
    transport = make_transport(id_factory=ids)

    connection = await transport.open_connection("room-1")

    assert ids.calls == 1
    assert connection.connection_id == "conn-1"
    assert transport.room_connections["room-1"]["conn-1"] is connection
    assert transport.connection_rooms["conn-1"] == "room-1"


@pytest.mark.asyncio
async def test_protocol_connect_uses_caller_connection_id_and_disconnects_in_finally():
    transport = make_transport(config=DeliveryConfig(heartbeat_interval_seconds=0.01))

    iterator = transport.connect("room-1", "provided-conn")
    frame_task = asyncio.create_task(iterator.__anext__())
    await asyncio.sleep(0)

    assert "provided-conn" in transport.room_connections["room-1"]

    frame = await frame_task
    assert frame["type"] == "heartbeat"

    await iterator.aclose()
    assert transport.room_connections == {}
    assert transport.connection_rooms == {}


@pytest.mark.asyncio
async def test_custom_heartbeat_interval_is_passed_to_connection():
    transport = make_transport(config=DeliveryConfig(heartbeat_interval_seconds=3))

    connection = await transport.open_connection("room-1")

    assert connection.heartbeat_interval == 3


@pytest.mark.asyncio
async def test_broadcast_frame_to_room_preserves_order_and_empty_room_is_noop():
    transport = make_transport()
    connection = await transport.open_connection("room-1")

    assert await transport.broadcast_frame_to_room("missing", {"type": "noop"}) == 0
    assert (
        await transport.broadcast_frame_to_room(
            "room-1", {"type": "one", "room_id": "room-1"}
        )
        == 1
    )
    await transport.broadcast_frame_to_room(
        "room-1", {"type": "two", "room_id": "room-1"}
    )

    assert await connection.next_frame(timeout=0.01) == {
        "type": "one",
        "room_id": "room-1",
    }
    assert await connection.next_frame(timeout=0.01) == {
        "type": "two",
        "room_id": "room-1",
    }


@pytest.mark.asyncio
async def test_slow_connection_overflow_does_not_block_fast_connection():
    # Room Stream Snapshot plan §7: a slow consumer is marked for resync,
    # NOT disconnected. Both connections stay alive and keep receiving.
    config = DeliveryConfig(sse_connection_queue_maxsize=1)
    transport = make_transport(config=config)
    slow = await transport.open_connection("room-1")
    fast = await transport.open_connection("room-1")

    await transport.broadcast_frame_to_room("room-1", {"type": "first"})
    assert await fast.next_frame(timeout=0.01) == {"type": "first"}
    await transport.broadcast_frame_to_room("room-1", {"type": "second"})

    assert slow.is_active is True
    assert slow.needs_resync is True
    assert slow.connection_id in transport.room_connections["room-1"]
    assert await fast.next_frame(timeout=0.01) == {"type": "second"}


@pytest.mark.asyncio
async def test_overflow_broadcast_does_not_disconnect():
    # Slow-consumer overflow marks the connection for resync (§7).
    transport = make_transport(
        config=DeliveryConfig(sse_connection_queue_maxsize=1),
    )
    connection = await transport.open_connection("room-1")
    await transport.broadcast_frame_to_room("room-1", {"type": "first"})

    broadcast = asyncio.create_task(
        transport.broadcast_frame_to_room("room-1", {"type": "overflow"})
    )
    await asyncio.wait_for(broadcast, timeout=0.1)

    assert connection.is_active is True
    assert connection.needs_resync is True
    assert "room-1" in transport.room_connections


@pytest.mark.asyncio
async def test_broadcast_removes_a_closed_connection():
    metrics = FakeMetrics()
    transport = make_transport(metrics=metrics)
    connection = await transport.open_connection("room-1")
    connection.close()

    await transport.broadcast_frame_to_room("room-1", {"type": "update"})

    assert transport.room_connections == {}
    assert transport.connection_rooms == {}
    assert metrics.gauges[-1] == (
        "hybro_delivery_sse_connections",
        0,
        {"worker_id": "worker-1"},
    )


@pytest.mark.asyncio
async def test_close_all_connections_clears_maps_and_is_idempotent():
    metrics = FakeMetrics()
    transport = make_transport(metrics=metrics)
    first = await transport.open_connection("room-1")
    second = await transport.open_connection("room-2")

    await transport.close_all_connections()
    await transport.close_all_connections()

    assert first.is_active is False
    assert second.is_active is False
    assert transport.room_connections == {}
    assert transport.connection_rooms == {}
    assert metrics.gauges[-1] == (
        "hybro_delivery_sse_connections",
        0,
        {"worker_id": "worker-1"},
    )


@pytest.mark.asyncio
async def test_draining_rejects_new_connections():
    transport = make_transport()
    transport.set_draining(True)

    with pytest.raises(ConnectionRefusedError):
        await transport.open_connection("room-1")


@pytest.mark.asyncio
async def test_active_connection_count_follows_open_and_removed_streams():
    transport = make_transport()
    first = await transport.open_connection("room-1")
    await transport.open_connection("room-2")
    assert transport.active_connection_count() == 2

    await transport.remove_connection("room-1", first.connection_id)

    assert transport.active_connection_count() == 1


@pytest.mark.asyncio
async def test_terminal_frame_forces_boundary_snapshot():
    # Boundary checkpoint (§7): a settled terminal frame triggers an
    # immediate snapshot fanout so consumers converge on the final state.
    snapshots: dict[str, dict] = {}

    async def snapshot_provider(conversation_id: str):
        snapshots[conversation_id] = {"room_seq": 9, "messages": []}
        return snapshots[conversation_id]

    config = DeliveryConfig()
    transport = make_transport(
        config=config,
        snapshot_provider=snapshot_provider,
    )
    connection = await transport.open_connection("room-1")
    await transport.broadcast_frame_to_room(
        "room-1",
        {
            "type": "processing_status",
            "timestamp": "2026-05-17T12:00:00+00:00",
            "room_id": "room-1",
            "data": {"message_id": "m1", "status": "completed"},
        },
    )
    for _ in range(20):
        if snapshots:
            break
        await asyncio.sleep(0)

    assert snapshots.get("room-1") == {"room_seq": 9, "messages": []}
    frame = await connection.next_frame(timeout=0.01)
    assert frame["type"] == "processing_status"
    snapshot_frame = await connection.next_frame(timeout=0.01)
    assert snapshot_frame["type"] == "snapshot"
    assert snapshot_frame["data"]["room_seq"] == 9


@pytest.mark.asyncio
async def test_non_terminal_frame_does_not_force_snapshot():
    calls: list[str] = []

    async def snapshot_provider(conversation_id: str):
        calls.append(conversation_id)
        return {"room_seq": 0, "messages": []}

    transport = make_transport(
        config=DeliveryConfig(),
        snapshot_provider=snapshot_provider,
    )
    await transport.open_connection("room-1")
    await transport.broadcast_frame_to_room(
        "room-1",
        {
            "type": "processing_status",
            "timestamp": "2026-05-17T12:00:00+00:00",
            "room_id": "room-1",
            "data": {"message_id": "m1", "status": "processing"},
        },
    )
    await asyncio.sleep(0)
    assert calls == []


def _refusals(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage() == "sse_subscription_refused"]


@pytest.mark.asyncio
async def test_draining_refusal_is_logged_at_info(caplog):
    transport = make_transport()
    transport.set_draining(True)

    with caplog.at_level(logging.DEBUG, logger="delivery.sse.manager"):
        with pytest.raises(ConnectionRefusedError):
            await transport.open_connection("room-1")

    [record] = _refusals(caplog)
    assert record.levelno == logging.INFO
    assert record.reason == "draining"
    assert record.conversation_id == "room-1"
    assert record._hybro_system is True


@pytest.mark.asyncio
async def test_room_status_counts_the_open_streams_of_that_room():
    transport = make_transport()
    await transport.open_connection("room-1")
    await transport.open_connection("room-2")

    assert transport.get_room_status("room-1") == {
        "conversation_id": "room-1",
        "connection_count": 1,
        "connections": ["conn-1"],
    }
    assert transport.get_room_status("room-3")["connection_count"] == 0
