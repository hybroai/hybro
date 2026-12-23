"""A non-success settlement after a completed internal Turn folds.

When a Run fails or is canceled with no further internal Turn, its last
internal Turn stays ``completed`` and ``run_settled`` says ``failed`` or
``canceled``. The publisher stores that frame without a fold check, so the
Room's snapshot must accept it or every later snapshot load of the Room fails.
An open internal Turn still refuses the settlement.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from delivery.snapshot import RoomEventFold
from tests.test_canonical_delivery_snapshot import NOW as SNAPSHOT_NOW
from tests.test_canonical_delivery_snapshot import _run_event, _tool_turn_events


@pytest.mark.parametrize(
    ("status", "code_field", "code"),
    [
        ("failed", "failure_code", "internal_error"),
        ("canceled", "cancellation_code", "user_requested"),
    ],
)
def test_non_success_settlement_after_completed_tool_turn_folds(
    status: str, code_field: str, code: str
):
    fold = RoomEventFold()
    events = _tool_turn_events(["inv_tool_a_0001"], ["inv_tool_a_0001"])
    for event in events:
        assert fold.apply(event), event["room_seq"]
    payload: dict[str, Any] = {
        "status": status,
        "started_at": SNAPSHOT_NOW.isoformat(),
        "settled_at": (SNAPSHOT_NOW + timedelta(seconds=1)).isoformat(),
        "duration_ms": 1000,
        code_field: code,
    }
    if status == "failed":
        payload["error_summary"] = "The run could not be completed."
    seq = len(events) + 1
    assert fold.apply(_run_event(seq, "run_settled", payload))
    turn = fold.state(room_seq=seq)["turns"][0]
    assert turn["state"] == status
    assert turn["terminal_code"] == code


@pytest.mark.parametrize("status", ["failed", "canceled"])
def test_non_success_settlement_with_an_open_internal_turn_is_refused(status: str):
    fold = RoomEventFold()
    events = _tool_turn_events(["inv_tool_a_0001"], ["inv_tool_a_0001"])
    events.append(
        _run_event(
            len(events) + 1,
            "turn_start",
            {"internal_turn_id": "turn-2", "attempt": 1},
        )
    )
    for event in events:
        assert fold.apply(event), event["room_seq"]
    payload: dict[str, Any] = {
        "status": status,
        "started_at": SNAPSHOT_NOW.isoformat(),
        "settled_at": (SNAPSHOT_NOW + timedelta(seconds=1)).isoformat(),
        "duration_ms": 1000,
    }
    if status == "failed":
        payload.update(
            failure_code="internal_error",
            error_summary="The run could not be completed.",
        )
    else:
        payload["cancellation_code"] = "user_requested"
    assert not fold.apply(_run_event(len(events) + 1, "run_settled", payload))
