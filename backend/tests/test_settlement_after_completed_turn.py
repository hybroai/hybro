"""A non-success settlement after a completed internal Turn folds.

A Step's call turn closes its internal Turn ``completed``. When the Run then
fails with no further internal Turn (here the Agent's answer is over the
public text limit), ``_terminate`` has no open internal Turn to close, so the
last internal Turn stays ``completed`` and ``run_settled`` says ``failed``. The
publisher stores that frame without a fold check, so the Room's snapshot
must accept it or every later snapshot load of the Room fails.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from delivery.snapshot import RoomEventFold, SnapshotService
from tests._orchestrator_helpers import NeverCancelled
from tests._rule_ask_helpers import RoomLog
from tests.test_canonical_delivery_snapshot import NOW as SNAPSHOT_NOW
from tests.test_canonical_delivery_snapshot import _run_event, _tool_turn_events
from tests.test_orchestrator_passthrough import AGENT, answer, make_passthrough_kernel


async def test_a_step_that_fails_after_its_call_turn_completed_folds():
    """An answer over the public text limit fails the Step with no Turn open."""
    kernel, store, runtime, _, run_id = await make_passthrough_kernel()
    runtime.answers[AGENT] = [answer("x" * 32_001)]
    room = RoomLog()
    kernel.canonical_event_reader = room.read
    await room.lifecycle("run_started", store.runs[run_id], {"mode": "passthrough"})

    result = await kernel.run(run_id, signal=NeverCancelled(), lifecycle=room.lifecycle)

    assert result.run.status == "failed"
    assert result.run.terminal_reason == "public_text_oversized"
    assert result.run.proposed_final_message_id is None
    turn_ends = [payload for kind, payload in room.emitted if kind == "turn_completed"]
    assert [payload["status"] for payload in turn_ends] == ["completed"]
    assert room.emitted[-1][0] == "turn_completed"
    turn = await room.snapshot_turn(result.run)
    assert [item["status"] for item in turn["internal_turns"]] == ["completed"]

    await room.settle(result.run)

    service = SnapshotService(store=room.store)
    for force in (False, True):
        state = await service.snapshot(result.run.conversation_id, force=force)
        (turn,) = state["turns"]
        assert turn["state"] == "failed"
        assert turn["terminal_code"] == "internal_error"
        assert [item["status"] for item in turn["internal_turns"]] == ["completed"]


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
