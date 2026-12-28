"""The container does not wire the cancellation markers."""

from __future__ import annotations

import inspect


def test_room_state_deletion_no_longer_lists_cancelled_messages():
    import container

    assert "cancelled_messages" not in inspect.getsource(container)
