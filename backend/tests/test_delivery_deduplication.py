import pytest

from delivery.config import DeliveryConfig
from delivery.sse.deduplication import (
    DeliveryReservation,
    DeliveryReservationStatus,
    TerminalStatusDeduplicator,
)

RESERVED = DeliveryReservationStatus.RESERVED
IN_FLIGHT = DeliveryReservationStatus.IN_FLIGHT
ALREADY_DELIVERED = DeliveryReservationStatus.ALREADY_DELIVERED


class FakeTimer:
    def __init__(self):
        self.value = 0.0

    def __call__(self):
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def _reserve(
    dedup: TerminalStatusDeduplicator, delivery_id: str | None = None
) -> DeliveryReservation:
    return dedup.reserve(
        conversation_id="room-1", message_id="msg-1", delivery_id=delivery_id
    )


@pytest.mark.core
def test_an_ended_message_is_delivered_once():
    dedup = TerminalStatusDeduplicator(config=DeliveryConfig())

    first = _reserve(dedup)
    assert first.status == RESERVED
    dedup.mark_delivered_after_acceptance(first)

    assert _reserve(dedup).status == ALREADY_DELIVERED
    assert list(dedup.delivered) == ["room-1:msg-1"]
    assert list(dedup.reservations) == []


def test_a_delivery_id_is_the_key_when_there_is_one():
    dedup = TerminalStatusDeduplicator(config=DeliveryConfig())

    dedup.mark_delivered_after_acceptance(_reserve(dedup, "terminal:event-1:status"))

    assert list(dedup.delivered) == ["delivery:terminal:event-1:status"]
    assert _reserve(dedup, "terminal:event-1:status").status == ALREADY_DELIVERED
    assert _reserve(dedup, "terminal:event-2:status").status == RESERVED


def test_an_abandoned_reservation_can_be_retried_after_its_lease():
    timer = FakeTimer()
    dedup = TerminalStatusDeduplicator(config=DeliveryConfig(), timer=timer)
    abandoned = _reserve(dedup)

    timer.advance(29)
    assert _reserve(dedup).status == IN_FLIGHT
    timer.advance(2)
    retry = _reserve(dedup)
    assert retry.status == RESERVED

    # The first owner comes back late: it does not release the second one's.
    dedup.release(abandoned)
    assert _reserve(dedup).status == IN_FLIGHT
    dedup.mark_delivered_after_acceptance(retry)
    assert _reserve(dedup).status == ALREADY_DELIVERED


def test_a_released_reservation_can_be_reserved_again():
    dedup = TerminalStatusDeduplicator(config=DeliveryConfig())

    dedup.release(_reserve(dedup))

    assert _reserve(dedup).status == RESERVED


def test_an_accepted_delivery_counts_after_its_lease_ended():
    timer = FakeTimer()
    dedup = TerminalStatusDeduplicator(config=DeliveryConfig(), timer=timer)
    reservation = _reserve(dedup)

    timer.advance(31)
    dedup.mark_delivered_after_acceptance(reservation)

    assert _reserve(dedup).status == ALREADY_DELIVERED


def test_a_delivery_is_forgotten_after_the_configured_time():
    timer = FakeTimer()
    config = DeliveryConfig(terminal_dedup_ttl_seconds=7)
    dedup = TerminalStatusDeduplicator(config=config, timer=timer)
    dedup.mark_delivered_after_acceptance(_reserve(dedup))

    timer.advance(6)
    assert _reserve(dedup).status == ALREADY_DELIVERED
    timer.advance(2)
    assert _reserve(dedup).status == RESERVED


def test_the_caches_use_the_configured_size_and_times():
    config = DeliveryConfig(
        terminal_dedup_cache_maxsize=2,
        terminal_dedup_ttl_seconds=7,
    )
    dedup = TerminalStatusDeduplicator(config=config)

    assert dedup.delivered.maxsize == 2
    assert dedup.delivered.ttl == 7
    assert dedup.reservations.maxsize == 2
    assert dedup.reservations.ttl == 6


def test_default_terminal_statuses_include_failure_variants():
    assert {"rejected", "expired", "rate_limited", "error"} <= (
        DeliveryConfig().terminal_processing_statuses
    )
