from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from cachetools import TTLCache

from delivery.config import DeliveryConfig


class DeliveryReservationStatus(StrEnum):
    RESERVED = "reserved"
    IN_FLIGHT = "in_flight"
    ALREADY_DELIVERED = "already_delivered"


@dataclass(frozen=True)
class DeliveryReservation:
    status: DeliveryReservationStatus
    dedup_key: str


class TerminalStatusDeduplicator:
    """Lets each ended state reach the room's streams once.

    An emit reserves the state, then marks it delivered or releases it. A
    reservation is a short lease: an emit that stops in between can be repeated
    once the lease is over. No method waits, so nothing runs between a check and
    its write.
    """

    def __init__(
        self,
        *,
        config: DeliveryConfig,
        timer: Callable[[], float] | None = None,
    ) -> None:
        reservation_ttl_seconds = min(
            config.terminal_reservation_ttl_seconds,
            max(1, config.terminal_dedup_ttl_seconds - 1),
        )
        timer_kwargs = {} if timer is None else {"timer": timer}
        self.delivered: TTLCache[str, bool] = TTLCache(
            maxsize=config.terminal_dedup_cache_maxsize,
            ttl=config.terminal_dedup_ttl_seconds,
            **timer_kwargs,
        )
        self.reservations: TTLCache[str, DeliveryReservation] = TTLCache(
            maxsize=config.terminal_dedup_cache_maxsize,
            ttl=reservation_ttl_seconds,
            **timer_kwargs,
        )

    def reserve(
        self,
        *,
        conversation_id: str,
        message_id: str | None,
        delivery_id: str | None = None,
    ) -> DeliveryReservation:
        dedup_key = (
            f"delivery:{delivery_id}"
            if delivery_id
            else f"{conversation_id}:{message_id}"
        )
        if dedup_key in self.delivered:
            return DeliveryReservation(
                DeliveryReservationStatus.ALREADY_DELIVERED, dedup_key
            )
        if dedup_key in self.reservations:
            return DeliveryReservation(DeliveryReservationStatus.IN_FLIGHT, dedup_key)
        reservation = DeliveryReservation(DeliveryReservationStatus.RESERVED, dedup_key)
        self.reservations[dedup_key] = reservation
        return reservation

    def mark_delivered_after_acceptance(self, reservation: DeliveryReservation) -> None:
        """The broadcast took the frame, which cannot be undone: the state counts
        as delivered even when the lease ended in between."""
        self.release(reservation)
        self.delivered[reservation.dedup_key] = True

    def release(self, reservation: DeliveryReservation) -> None:
        """Release the caller's own reservation, not a later one of its key."""
        if self.reservations.get(reservation.dedup_key) is reservation:
            self.reservations.pop(reservation.dedup_key, None)


__all__ = [
    "DeliveryReservation",
    "DeliveryReservationStatus",
    "TerminalStatusDeduplicator",
]
