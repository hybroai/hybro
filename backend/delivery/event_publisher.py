import hashlib
import json
from collections.abc import Callable
from datetime import datetime
from typing import Any

from common.dto import (
    AgentMessageFinal,
    DeliveryEmitStatus,
    DeliveryEvent,
    HITLRequestEvent,
    HITLResolvedEvent,
    ProcessingStatusEvent,
    RunEventNotification,
)
from common.observability import (
    MetricsCollector,
    NoopMetricsCollector,
    get_current_trace_id,
    get_logger,
    log_id,
)
from common.observability import events as E
from delivery.config import DeliveryConfig
from delivery.room_events import RoomEventStore
from delivery.sse.deduplication import (
    DeliveryReservation,
    DeliveryReservationStatus,
    TerminalStatusDeduplicator,
)
from delivery.sse.manager import SSETransportImpl
from delivery.translator import to_sse_frame

logger = get_logger(__name__)


def _frame_data_digest(frame_data: dict[str, Any]) -> str:
    canonical = json.dumps(frame_data, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


class EventPublisherImpl:
    def __init__(
        self,
        *,
        sse_transport: SSETransportImpl,
        deduplicator: TerminalStatusDeduplicator,
        config: DeliveryConfig,
        now: Callable[[], datetime],
        metrics: MetricsCollector | None = None,
        room_events: RoomEventStore | None = None,
    ) -> None:
        self.sse_transport = sse_transport
        self.deduplicator = deduplicator
        self.config = config
        self._now = now
        self._metrics = metrics or NoopMetricsCollector()
        self.room_events = room_events
        # How many statuses that end nothing were sent for each message id.
        self._status_counters: dict[str, int] = {}

    async def emit(self, event: DeliveryEvent) -> bool:
        """Return ``True`` only for a fresh, transport-accepted delivery."""
        status, _ = await self.emit_checked_identified(event)
        return status == DeliveryEmitStatus.DELIVERED

    async def emit_checked(  # noqa: C901
        self, event: DeliveryEvent
    ) -> DeliveryEmitStatus:
        status, _ = await self.emit_checked_identified(event)
        return status

    async def emit_checked_identified(  # noqa: C901
        self, event: DeliveryEvent, *, parent_event_id: str | None = None
    ) -> tuple[DeliveryEmitStatus, str | None]:
        """Persist-before-broadcast emit returning the persisted room event id.

        Callers that need to reference the persisted event later (to pass its
        ``room_event_id`` as a child's ``parent_event_id``) use this instead of
        ``emit_checked``. Existing signatures/return types are unchanged.
        """

        reservation: DeliveryReservation | None = None
        try:
            reservation_status, reservation = self._reserve_typed_delivery(event)
            if reservation_status == DeliveryReservationStatus.IN_FLIGHT:
                return DeliveryEmitStatus.IN_FLIGHT, None
            if reservation_status == DeliveryReservationStatus.ALREADY_DELIVERED:
                self._increment(
                    "hybro_delivery_events_deduplicated_total",
                    {"event_type": event.event_type},
                )
                return DeliveryEmitStatus.ALREADY_DELIVERED, None

            timestamp = event.timestamp or self._now()

            frame = to_sse_frame(event, timestamp=timestamp)
            trace_id = getattr(event, "trace_id", None) or get_current_trace_id()
            frame, room_seq, room_event_id = await self._persist_frame(
                event,
                frame,
                trace_id=trace_id,
                parent_event_id=parent_event_id,
                timestamp=timestamp,
            )
        except Exception as exc:
            if reservation is not None:
                self.deduplicator.release(reservation)
            self._log_failed(event, "persist", exc)
            return DeliveryEmitStatus.FAILED, None

        self._increment(
            "hybro_delivery_events_emitted_total",
            {"event_type": frame["type"]},
        )
        try:
            # A room without an open stream takes the frame as well: clients
            # replay the persisted frame when they connect.
            await self.sse_transport.broadcast_frame_to_room(
                event.conversation_id, frame
            )
        except Exception as exc:
            if reservation is not None:
                self.deduplicator.release(reservation)
            self._log_failed(event, "broadcast", exc)
            return DeliveryEmitStatus.FAILED, room_event_id

        # The broadcast's acceptance is the delivery boundary.
        if reservation is not None:
            self.deduplicator.mark_delivered_after_acceptance(reservation)
        return DeliveryEmitStatus.DELIVERED, room_event_id

    @staticmethod
    def _log_failed(event: DeliveryEvent, stage: str, exc: Exception) -> None:
        # A caller may ignore the status, and none gets the exception.
        logger.emit(
            E.DELIVERY_FAILED,
            exc=exc,
            conversation_id=log_id(event.conversation_id),
            event_type=event.event_type,
            stage=stage,
        )

    async def _persist_frame(
        self,
        event: DeliveryEvent,
        frame: dict[str, Any],
        *,
        trace_id: str | None,
        parent_event_id: str | None,
        timestamp: datetime,
    ) -> tuple[dict[str, Any], int | None, str | None]:
        """Persist-before-broadcast (§5): write the room_events doc BEFORE the
        delivery layer fans out the frame. Delivery never precedes durability.

        Returns the frame (with room_seq/room_event_id threaded in when the
        store is bound), the assigned room_seq, and the persisted event id.
        """

        self._inject_typed_trace_id(frame, trace_id)
        if self.room_events is None:
            return frame, None, None
        frame_data = dict(frame["data"])
        append = await self.room_events.append(
            conversation_id=event.conversation_id,
            kind=frame["type"],
            payload_public=frame_data,
            event_id=self._persisted_event_id(event),
            idempotency_key=self._idempotency_key(event, frame_data),
            parent_event_id=parent_event_id,
            run_id=getattr(event, "run_id", None),
            persist_state="settled",
            ts=timestamp,
        )
        if not append.persisted:
            return frame, None, None
        frame = to_sse_frame(
            event,
            timestamp=timestamp,
            room_seq=append.room_seq,
            room_event_id=append.room_event_id,
            parent_event_id=parent_event_id,
        )
        self._inject_typed_trace_id(frame, trace_id)
        return frame, append.room_seq, append.room_event_id

    def _reserve_typed_delivery(
        self, event: DeliveryEvent
    ) -> tuple[DeliveryReservationStatus | None, DeliveryReservation | None]:
        if not self._is_terminal_typed(event):
            return None, None
        reservation = self.deduplicator.reserve(
            conversation_id=event.conversation_id,
            message_id=self._dedup_message_id(event),
            delivery_id=getattr(event, "delivery_id", None),
        )
        return reservation.status, reservation

    def _is_terminal_typed(self, event: DeliveryEvent) -> bool:
        return (
            (
                isinstance(event, ProcessingStatusEvent)
                and event.status in self.config.terminal_processing_statuses
            )
            or (
                isinstance(event, RunEventNotification)
                and event.delivery_id is not None
            )
            or (isinstance(event, AgentMessageFinal) and event.delivery_id is not None)
        )

    @staticmethod
    def _dedup_message_id(event: DeliveryEvent) -> str | None:
        return getattr(event, "message_id", None) or getattr(event, "event_id", None)

    @staticmethod
    def _dedup_status(event: DeliveryEvent) -> str:
        return str(getattr(event, "status", "delivered"))

    def _persisted_event_id(self, event: DeliveryEvent) -> str | None:
        """Stable logical event identity stored on the room_events doc."""

        if isinstance(event, RunEventNotification):
            return event.event_id
        delivery_id = getattr(event, "delivery_id", None)
        if delivery_id:
            return str(delivery_id)
        if isinstance(event, HITLRequestEvent):
            return f"{event.request_id}:{event.question_index}"
        if isinstance(event, HITLResolvedEvent):
            return f"{event.request_id}:{event.status}"
        message_id = getattr(event, "message_id", None)
        if message_id:
            return str(message_id)
        return None

    def _idempotency_key(self, event: DeliveryEvent, frame_data: dict[str, Any]) -> str:
        """Deterministic ``_id`` so retries reuse the persisted doc (plan §5).

        Terminal events use their delivery_id/dedup key (they already re-emit
        after a failed delivery releases the reservation). Non-terminal events
        derive from stable identity fields plus a per-stream monotonic
        component so distinct streaming deltas with identical content do not
        collapse into one doc.
        """

        if self._is_terminal_typed(event):
            return (
                getattr(event, "delivery_id", None)
                or f"terminal:{event.conversation_id}:{self._dedup_message_id(event)}:"
                f"{self._dedup_status(event)}"
            )
        if isinstance(event, HITLRequestEvent):
            interaction = event.interaction_id or event.message_id
            return (
                f"hitl_request:{event.conversation_id}:{interaction}:"
                f"{event.request_id}:{event.question_index}"
            )
        if isinstance(event, HITLResolvedEvent):
            interaction = event.interaction_id or event.message_id
            return (
                f"hitl_response:{event.conversation_id}:{interaction}:"
                f"{event.request_id}:{event.status}"
            )
        if isinstance(event, RunEventNotification | AgentMessageFinal):
            return f"{event.event_type}:{self._persisted_event_id(event)}"
        # A status that repeats is a new record: a counter for each message.
        counter = self._status_counters.get(event.message_id, 0) + 1
        self._status_counters[event.message_id] = counter
        digest = _frame_data_digest(frame_data)
        return f"{event.event_type}:{event.message_id}:{counter}:{digest}"

    def _inject_typed_trace_id(
        self, frame: dict[str, Any], trace_id: str | None
    ) -> None:
        if not trace_id:
            return
        data = frame.get("data")
        if isinstance(data, dict) and "trace_id" not in data:
            data["trace_id"] = trace_id

    def _increment(self, name: str, tags: dict[str, str]) -> None:
        try:
            self._metrics.increment(name, tags=tags)
        except Exception:
            return


__all__ = ["EventPublisherImpl"]
