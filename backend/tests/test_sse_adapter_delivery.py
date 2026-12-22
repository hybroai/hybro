from __future__ import annotations

import pytest

from delivery.facade import DeliveryFacade
from tests.fakes.delivery import (
    FakeDeliveryCompat,
    FakeEventPublisher,
    make_delivery_facade,
)


def _bind(
    compat: FakeDeliveryCompat | None = None,
    event_publisher: FakeEventPublisher | None = None,
) -> DeliveryFacade:
    return make_delivery_facade(
        compat=compat,
        event_publisher=event_publisher,
        instance_id="worker-bound",
    )


@pytest.mark.asyncio
async def test_lifecycle_start_stop_uses_delivery_surfaces():
    compat = FakeDeliveryCompat()
    fake_publisher = FakeEventPublisher()
    facade = _bind(compat=compat, event_publisher=fake_publisher)

    await facade.start()
    await facade.stop()

    assert compat.lifecycle_calls == [
        ("start", None),
        ("refresh_health", None),
        ("close_all_connections", None),
        ("stop", None),
    ]
    assert fake_publisher.lifecycle_calls == []
