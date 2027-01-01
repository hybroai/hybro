import asyncio
from datetime import UTC, datetime

import pytest

from common.dto import (
    DeliveryEmitStatus,
    HITLRequestEvent,
    HITLResolvedEvent,
    ProcessingStatusEvent,
    RunEventNotification,
)
from common.observability import bind_log_context, log_id
from delivery.config import DeliveryConfig
from delivery.event_publisher import EventPublisherImpl
from delivery.room_events import RoomEventAppend
from delivery.sse.deduplication import TerminalStatusDeduplicator
from tests.test_delivery_deduplication import FakeTimer

NOW = datetime(2026, 5, 17, 12, 0, tzinfo=UTC)


def fixed_now():
    return NOW


class FakeTransport:
    def __init__(self):
        self.frames: list[tuple[str, dict]] = []
        self.error: Exception | None = None
        self.delivered_count = 1

    async def broadcast_frame_to_room(self, conversation_id: str, frame: dict) -> int:
        if self.error is not None:
            raise self.error
        self.frames.append((conversation_id, frame))
        return self.delivered_count


class FakeMetrics:
    def __init__(self):
        self.increments: list[tuple[str, float, dict | None]] = []

    def increment(self, name, value=1.0, tags=None):
        self.increments.append((name, value, tags))

    def gauge(self, name, value, tags=None):
        pass

    def timing(self, name, value_ms, tags=None):
        pass


def make_publisher(
    *,
    transport=None,
    dedup=None,
    metrics=None,
    room_events=None,
):
    return EventPublisherImpl(
        sse_transport=transport or FakeTransport(),
        deduplicator=dedup or TerminalStatusDeduplicator(config=DeliveryConfig()),
        config=DeliveryConfig(),
        now=fixed_now,
        metrics=metrics,
        room_events=room_events,
    )


def test_hitl_idempotency_keys_are_scoped_to_room_and_interaction():
    publisher = make_publisher()
    request_a = HITLRequestEvent(
        conversation_id="room-a",
        request_id="cloud_providers",
        message_id="agent-message",
        source="agent",
        prompt="Which providers?",
        prompt_type="text",
        interaction_id="interaction-a",
        question_count=2,
        question_index=1,
    )
    request_b = request_a.model_copy(
        update={"conversation_id": "room-b", "interaction_id": "interaction-b"}
    )
    resolved_a = HITLResolvedEvent(
        conversation_id="room-a",
        request_id="cloud_providers",
        message_id="agent-message",
        source="agent",
        status="responded",
        interaction_id="interaction-a",
        question_count=2,
        question_index=1,
    )

    request_key_a = publisher._idempotency_key(request_a, {})
    request_key_b = publisher._idempotency_key(request_b, {})
    resolved_key_a = publisher._idempotency_key(resolved_a, {})
    assert request_key_a == ("hitl_request:room-a:interaction-a:cloud_providers:1")
    assert request_key_b != request_key_a
    assert resolved_key_a == (
        "hitl_response:room-a:interaction-a:cloud_providers:responded"
    )


@pytest.mark.asyncio
async def test_emit_processing_status_translates_and_broadcasts_with_metrics():
    transport = FakeTransport()
    metrics = FakeMetrics()
    publisher = make_publisher(transport=transport, metrics=metrics)

    delivered = await publisher.emit(
        ProcessingStatusEvent(
            conversation_id="room-1", message_id="msg-1", status="processing"
        )
    )

    frame = {
        "type": "processing_status",
        "timestamp": NOW.isoformat(),
        "conversation_id": "room-1",
        "data": {
            "status": "processing",
            "message_id": "msg-1",
            "details": None,
        },
    }
    assert transport.frames == [("room-1", frame)]
    assert delivered is True
    assert metrics.increments == [
        (
            "hybro_delivery_events_emitted_total",
            1.0,
            {"event_type": "processing_status"},
        )
    ]


@pytest.mark.asyncio
async def test_run_event_checked_emit_distinguishes_inflight_and_delivered():
    timer = FakeTimer()
    dedup = TerminalStatusDeduplicator(config=DeliveryConfig(), timer=timer)
    # An emit that stopped after its reservation.
    dedup.reserve(
        conversation_id="room-1",
        message_id="evt-1",
        delivery_id="terminal:evt-1:run-event",
    )
    transport = FakeTransport()
    publisher = make_publisher(transport=transport, dedup=dedup)
    event = RunEventNotification(
        conversation_id="room-1",
        event_id="evt-1",
        delivery_id="terminal:evt-1:run-event",
        run_id="run-1",
        seq=2,
        run_event_type="turn_start",
        payload={"internal_turn_id": "turn-1", "attempt": 1},
        correlation_id="client-1",
    )

    assert await publisher.emit_checked(event) == DeliveryEmitStatus.IN_FLIGHT
    assert transport.frames == []

    timer.advance(31)
    assert await publisher.emit_checked(event) == DeliveryEmitStatus.DELIVERED
    assert transport.frames[0][1]["data"]["delivery_id"] == ("terminal:evt-1:run-event")
    assert await publisher.emit_checked(event) == DeliveryEmitStatus.ALREADY_DELIVERED


@pytest.mark.asyncio
async def test_two_emits_of_one_ended_state_at_once_deliver_it_once():
    class WaitingRoomEvents:
        async def append(self, **_kwargs):
            await asyncio.sleep(0)
            return RoomEventAppend(room_seq=1, room_event_id="event-1")

    transport = FakeTransport()
    publisher = make_publisher(transport=transport, room_events=WaitingRoomEvents())
    event = ProcessingStatusEvent(
        conversation_id="room-1", message_id="msg-1", status="completed"
    )

    statuses = await asyncio.gather(
        publisher.emit_checked(event), publisher.emit_checked(event)
    )

    assert statuses == [DeliveryEmitStatus.DELIVERED, DeliveryEmitStatus.IN_FLIGHT]
    assert len(transport.frames) == 1


@pytest.mark.asyncio
async def test_emit_suppresses_terminal_duplicate_and_counts_dedup():
    transport = FakeTransport()
    metrics = FakeMetrics()
    publisher = make_publisher(
        transport=transport,
        metrics=metrics,
    )

    ended = ProcessingStatusEvent(
        conversation_id="room-1", message_id="msg-1", status="completed"
    )

    assert await publisher.emit(ended) is True
    assert await publisher.emit(ended.model_copy(update={"status": "failed"})) is False
    assert len(transport.frames) == 1
    assert metrics.increments[1:] == [
        (
            "hybro_delivery_events_deduplicated_total",
            1.0,
            {"event_type": "processing_status"},
        )
    ]


def _hitl_request() -> HITLRequestEvent:
    return HITLRequestEvent(
        conversation_id="room-1",
        request_id="travel_dates",
        message_id="agent-message",
        source="agent",
        prompt="When do you travel?",
        prompt_type="text",
        interaction_id="interaction-1",
        question_count=1,
        question_index=1,
    )


@pytest.mark.asyncio
async def test_a_frame_counts_as_delivered_without_an_open_stream():
    # A session started through MCP has no browser on the room; the persisted
    # HITL request must still count as delivered so the Run can park.
    transport = FakeTransport()
    transport.delivered_count = 0
    publisher = make_publisher(transport=transport)

    assert await publisher.emit_checked(_hitl_request()) == DeliveryEmitStatus.DELIVERED
    assert len(transport.frames) == 1


def _failed(caplog) -> tuple[str, str, str, str]:
    (record,) = [r for r in caplog.records if r.getMessage() == "delivery_failed"]
    return record.stage, record.event_type, record.conversation_id, record.error_type


@pytest.mark.asyncio
async def test_a_failed_broadcast_is_reported(caplog):
    transport = FakeTransport()
    transport.error = RuntimeError("PRIVATE_TRANSPORT_SENTINEL")
    publisher = make_publisher(transport=transport)

    assert await publisher.emit_checked(_hitl_request()) == DeliveryEmitStatus.FAILED
    room_id = _hitl_request().conversation_id
    expected = ("broadcast", "hitl_request", log_id(room_id), "RuntimeError")
    assert _failed(caplog) == expected
    assert "PRIVATE_TRANSPORT_SENTINEL" not in caplog.text


@pytest.mark.asyncio
async def test_emit_returns_false_when_translation_fails(monkeypatch, caplog):
    publisher = make_publisher()

    def fail_translation(*_args, **_kwargs):
        raise ValueError("PRIVATE_TRANSLATION_SENTINEL")

    monkeypatch.setattr(
        "delivery.event_publisher.to_sse_frame",
        fail_translation,
    )

    delivered = await publisher.emit(
        ProcessingStatusEvent(
            conversation_id="room-1", message_id="msg-1", status="processing"
        )
    )

    assert delivered is False
    expected = ("persist", "processing_status", log_id("room-1"), "ValueError")
    assert _failed(caplog) == expected
    assert "PRIVATE_TRANSLATION_SENTINEL" not in caplog.text


@pytest.mark.asyncio
async def test_failed_terminal_delivery_releases_dedup_reservation_for_retry():
    transport = FakeTransport()
    dedup = TerminalStatusDeduplicator(config=DeliveryConfig())
    publisher = make_publisher(transport=transport, dedup=dedup)
    event = ProcessingStatusEvent(
        conversation_id="room-1",
        message_id="msg-terminal",
        status="completed",
    )
    transport.error = RuntimeError("local down")

    assert await publisher.emit(event) is False

    transport.error = None
    assert await publisher.emit(event) is True
    assert await publisher.emit(event) is False
    assert len(transport.frames) == 1


@pytest.mark.asyncio
async def test_trace_context_is_added_to_typed_frames():
    transport = FakeTransport()
    publisher = make_publisher(transport=transport)

    with bind_log_context(trace_id="trace-123"):
        await publisher.emit(
            ProcessingStatusEvent(
                conversation_id="room-1", message_id="msg-1", status="processing"
            )
        )

    assert transport.frames[0][1]["data"]["trace_id"] == "trace-123"


@pytest.mark.asyncio
async def test_the_events_own_trace_is_added_to_its_frame():
    transport = FakeTransport()
    publisher = make_publisher(transport=transport)

    await publisher.emit(
        ProcessingStatusEvent(
            conversation_id="room-1",
            message_id="msg-1",
            status="processing",
            trace_id="trace-from-event",
        )
    )

    assert transport.frames[0][1]["data"]["trace_id"] == "trace-from-event"
