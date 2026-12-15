"""A non-success settlement after a completed internal Turn folds.

A tool turn closes its internal Turn ``completed``. When the Run then ends
without another model turn (here the deadline passes right after the tool
batch), ``_terminate`` has no open internal Turn to close, so the last
internal Turn stays ``completed`` and ``run_settled`` says ``failed``. The
publisher stores that frame without a fold check, so the Room's snapshot
must accept it or every later snapshot load of the Room fails.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from delivery.snapshot import RoomEventFold, SnapshotService
from execution.orchestrator.lifecycle import SessionEvent
from execution.orchestrator.public_projection import (
    PublicProjectionTranslator,
    canonical_settlement_payload,
)
from execution.orchestrator.run_state import SystemClock
from tests._orchestrator_helpers import (
    NOW,
    NeverCancelled,
    make_kernel,
    tool_events,
)
from tests._rule_ask_helpers import RoomLog
from tests.fakes.room_events import InMemoryRoomEventStore
from tests.test_canonical_delivery_snapshot import NOW as SNAPSHOT_NOW
from tests.test_canonical_delivery_snapshot import _run_event, _tool_turn_events
from tests.test_orchestrator_passthrough import AGENT, answer, make_passthrough_kernel


class DeadlineAfterToolTurnClock(SystemClock):
    """Returns NOW until the first internal Turn completes, then a time past
    the Run's deadline."""

    def __init__(self) -> None:
        self.passed = False

    def now(self) -> datetime:
        return NOW + timedelta(hours=1) if self.passed else NOW


def _json_safe(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value.isoformat() if isinstance(value, datetime) else value
        for key, value in payload.items()
    }


async def test_deadline_after_tool_turn_settles_failed_and_folds():
    kernel, store, _, _ = await make_kernel(
        [tool_events(("call-1", "fake_agent_echo", '{"value":"hi"}'))]
    )
    clock = DeadlineAfterToolTurnClock()
    kernel.clock = clock
    events: list[tuple[str, dict[str, Any]]] = []

    async def lifecycle(event_type, _run, payload):
        events.append((event_type, payload))
        if event_type == "turn_completed":
            clock.passed = True

    result = await kernel.run(
        next(iter(store.runs)), signal=NeverCancelled(), lifecycle=lifecycle
    )

    # Today's kernel path: the tool turn closed completed, then the deadline
    # ended the Run with no further internal Turn.
    assert result.run.status == "budget_exhausted"
    turn_ends = [payload for kind, payload in events if kind == "turn_completed"]
    assert [payload["status"] for payload in turn_ends] == ["completed"]
    assert events[-1][0] == "turn_completed"

    # The frames go through the Room log and the snapshot build, as the
    # publisher and the snapshot route use them.
    translator = PublicProjectionTranslator()
    room_events = InMemoryRoomEventStore()
    service = SnapshotService(store=room_events)
    room_id = result.run.conversation_id
    seen: set[str] = set()
    for sequence, (event_type, payload) in enumerate(
        [("run_started", {"mode": "fast"}), *events], start=1
    ):
        projected = translator.translate(
            SessionEvent(
                event_type=event_type,
                session_id=result.run.session_id,
                run_id=result.run.run_id,
                causation_id=result.run.request.user_message_id,
                sequence=sequence,
                timestamp=NOW,
                payload=payload,
                conversation_id=room_id,
                user_message_id=result.run.request.user_message_id,
                client_request_id=result.run.client_request_id,
            ),
            catalog=result.run.tool_catalog,
        )
        if projected is None or projected.event_id in seen:
            continue
        seen.add(projected.event_id)
        await room_events.append(
            conversation_id=room_id,
            kind="run_event",
            payload_public={
                "event_id": projected.event_id,
                "run_id": projected.run_id,
                "seq": projected.seq,
                "type": projected.kind,
                "payload": projected.payload,
                "correlation_id": projected.client_request_id,
            },
            idempotency_key=projected.event_id,
            ts=NOW,
        )

    turn = (await service.snapshot(room_id))["turns"][0]
    assert [item["status"] for item in turn["internal_turns"]] == ["completed"]

    settlement = _json_safe(canonical_settlement_payload(result.run))
    assert settlement["status"] == "failed"
    assert settlement["failure_code"] == "budget_exhausted"
    await room_events.append(
        conversation_id=room_id,
        kind="run_event",
        payload_public={
            "event_id": f"public:{result.run.run_id}:run_settled",
            "run_id": result.run.run_id,
            "seq": result.run.state_version,
            "type": "run_settled",
            "payload": settlement,
            "correlation_id": result.run.client_request_id,
        },
        idempotency_key=f"public:{result.run.run_id}:run_settled",
        ts=NOW,
    )
    for force in (False, True):
        turn = (await service.snapshot(room_id, force=force))["turns"][0]
        assert turn["state"] == "failed"
        assert turn["terminal_code"] == "budget_exhausted"
        assert [item["status"] for item in turn["internal_turns"]] == ["completed"]


async def test_a_step_that_fails_after_its_call_turn_completed_folds():
    """An answer over the public text limit fails the Step with no Turn open."""
    kernel, store, _, runtime, _, run_id = await make_passthrough_kernel()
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
