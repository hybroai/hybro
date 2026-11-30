"""One pass of the room event log resolves several steps at once."""

from __future__ import annotations

from typing import Any

import pytest

from session.waiter import CorrelatedOutcome, SessionWaiter
from tests.fakes.room_events import InMemoryRoomEventStore


async def _run_event(
    events: InMemoryRoomEventStore,
    event_type: str,
    correlation_id: str,
    run_id: str,
    payload: dict[str, Any] | None = None,
) -> int:
    appended = await events.append(
        conversation_id="room-1",
        kind="run_event",
        payload_public={
            "type": event_type,
            "run_id": run_id,
            "correlation_id": correlation_id,
            "payload": payload or {},
        },
    )
    return appended.room_seq


async def _interleaved() -> tuple[InMemoryRoomEventStore, dict[str, int]]:
    """Steps A and B, with a third step C no one asks about, interleaved."""
    events = InMemoryRoomEventStore()
    starts = {"A": 0}
    await _run_event(events, "run_started", "A", "run-a", {"user_message_id": "m-a"})
    starts["B"] = await events.latest_seq("room-1")
    await _run_event(events, "run_started", "B", "run-b", {"user_message_id": "m-b"})
    await events.append(
        conversation_id="room-1",
        kind="hitl_request",
        payload_public={
            "client_request_id": "A",
            "interaction_id": "int-a",
            "request_id": "req-a",
            "prompt": "Allow?",
        },
    )
    await _run_event(events, "run_waiting_input", "A", "run-a")
    await _run_event(events, "tool_execution_start", "B", "run-b", {"tool_name": "X"})
    await _run_event(events, "run_started", "C", "run-c")
    await events.append(
        conversation_id="room-1",
        kind="hitl_response",
        payload_public={
            "run_id": "run-a",
            "status": "canceled",
            "interaction_id": "int-a",
            "request_id": "req-a",
            "client_request_id": "A",
        },
    )
    await _run_event(
        events,
        "run_settled",
        "B",
        "run-b",
        {"status": "completed", "final_message_id": "f"},
    )
    await _run_event(events, "run_settled", "A", "run-a", {"status": "canceled"})
    return events, starts


def _view(outcome: CorrelatedOutcome) -> tuple[Any, ...]:
    return (
        outcome.seen,
        outcome.run_id,
        outcome.last_type,
        outcome.paused,
        outcome.settlement,
        outcome.rejected,
        outcome.user_message_id,
        outcome.agent_label,
        outcome.not_started,
        {key: (q.status, dict(q.items)) for key, q in outcome.questions.items()},
    )


@pytest.mark.asyncio
async def test_one_pass_gives_each_step_the_outcome_of_its_own_scan():
    events, starts = await _interleaved()
    waiter = SessionWaiter(events, start_grace_seconds=1, page_size=2)

    outcomes = await waiter.outcomes("room-1", ["A", "B"], after=min(starts.values()))

    assert set(outcomes) == {"A", "B"}
    for step_id in ("A", "B"):
        own = await waiter.scan("room-1", step_id, after=starts[step_id])
        assert _view(outcomes[step_id]) == _view(own)
    assert outcomes["A"].rejected is True
    assert outcomes["B"].settlement == {"status": "completed", "final_message_id": "f"}


@pytest.mark.asyncio
async def test_a_step_without_events_reads_as_not_seen():
    events, _starts = await _interleaved()
    waiter = SessionWaiter(events, start_grace_seconds=1)

    outcomes = await waiter.outcomes("room-1", ["A", "never"], after=0)

    assert outcomes["never"].seen is False
    assert outcomes["never"].settlement is None


async def _status(events: InMemoryRoomEventStore, value: str, request: str) -> None:
    await events.append(
        conversation_id="room-1",
        kind="processing_status",
        payload_public={"status": value, "client_request_id": request},
    )


@pytest.mark.asyncio
async def test_a_terminal_status_before_any_run_reads_as_not_started():
    events, starts = await _interleaved()
    starts["D"] = await events.latest_seq("room-1")
    await _status(events, "processing", "D")
    await _status(events, "failed", "D")
    # Another request's terminal status is not D's, nor A's after its Run.
    await _status(events, "failed", "A")
    await _status(events, "canceled", "E")
    waiter = SessionWaiter(events, start_grace_seconds=1, page_size=2)

    outcomes = await waiter.outcomes("room-1", ["A", "D", "E"], after=0)

    assert outcomes["D"].not_started is True
    assert outcomes["D"].seen is False
    assert outcomes["A"].not_started is False
    assert outcomes["E"].not_started is True
    for step_id in ("A", "D", "E"):
        own = await waiter.scan("room-1", step_id, after=starts.get(step_id, 0))
        assert _view(outcomes[step_id]) == _view(own)


@pytest.mark.asyncio
async def test_no_step_reads_nothing():
    events, _starts = await _interleaved()
    waiter = SessionWaiter(events, start_grace_seconds=1)

    assert await waiter.outcomes("room-1", [], after=0) == {}


@pytest.mark.asyncio
async def test_the_pass_starts_after_the_given_position(monkeypatch):
    events, starts = await _interleaved()
    waiter = SessionWaiter(events, start_grace_seconds=1)
    reads: list[int] = []
    real = events.read_range

    async def read_range(conversation_id: str, *, after: int = 0, limit: int = 500):
        reads.append(after)
        return await real(conversation_id, after=after, limit=limit)

    monkeypatch.setattr(events, "read_range", read_range)

    outcomes = await waiter.outcomes("room-1", ["B"], after=starts["B"])

    assert reads[0] == starts["B"]
    assert outcomes["B"].user_message_id == "m-b"


@pytest.mark.asyncio
async def test_two_steps_published_through_the_real_publisher_resolve_apart():
    from common.dto import RunEventNotification
    from session.projection import resolve_state
    from tests.test_delivery_event_publisher import make_publisher

    events = InMemoryRoomEventStore()
    publisher = make_publisher(room_events=events)
    at = "2026-10-14T09:00:00Z"
    sequence = [
        ("A", "run-a", "run_started", {"user_message_id": "m-a"}),
        ("B", "run-b", "run_started", {"user_message_id": "m-b"}),
        (
            "A",
            "run-a",
            "run_waiting_input",
            {"interaction_id": "int-a", "request_ids": ["req-a"], "requested_at": at},
        ),
        (
            "B",
            "run-b",
            "run_settled",
            {
                "status": "completed",
                "started_at": at,
                "settled_at": at,
                "duration_ms": 5,
                "final_message_id": "f-b",
            },
        ),
    ]
    starts: dict[str, int] = {}
    for index, (step_id, run_id, kind, payload) in enumerate(sequence):
        starts.setdefault(step_id, await events.latest_seq("room-1"))
        if kind == "run_started":
            payload = {
                **payload,
                "hybro_turn_id": run_id,
                "started_at": at,
                "mode": "passthrough",
            }
        await publisher.emit(
            RunEventNotification(
                conversation_id="room-1",
                event_id=f"evt-{index}",
                run_id=run_id,
                seq=index,
                run_event_type=kind,
                payload=payload,
                correlation_id=step_id,
            )
        )
    waiter = SessionWaiter(events, start_grace_seconds=1)

    outcomes = await waiter.outcomes("room-1", ["A", "B"], after=0)

    assert resolve_state(outcomes["A"], closed=False) == ("waiting_on_owner", None)
    assert resolve_state(outcomes["B"], closed=False) == ("completed", None)
    for step_id in ("A", "B"):
        own = await waiter.scan("room-1", step_id, after=starts[step_id])
        assert _view(outcomes[step_id]) == _view(own)


@pytest.mark.asyncio
async def test_a_scan_bounded_at_the_settlement_gives_the_settled_outcome(
    monkeypatch,
):
    events, starts = await _interleaved()
    # B settles at 8; A's settlement follows at 9.
    settled_b = 8
    waiter = SessionWaiter(events, start_grace_seconds=1, page_size=2)
    reads: list[tuple[int, int]] = []
    real = events.read_range

    async def read_range(conversation_id: str, *, after: int = 0, limit: int = 500):
        reads.append((after, limit))
        return await real(conversation_id, after=after, limit=limit)

    monkeypatch.setattr(events, "read_range", read_range)

    bounded = await waiter.scan("room-1", "B", after=starts["B"], until=settled_b)
    read_to = max(after + limit for after, limit in reads)
    reads.clear()
    unbounded = await waiter.scan("room-1", "B", after=starts["B"])

    assert _view(bounded) == _view(unbounded)
    assert bounded.settlement == {"status": "completed", "final_message_id": "f"}
    assert bounded.last_seq == settled_b
    # No read goes past the bound.
    assert read_to == settled_b


@pytest.mark.asyncio
async def test_a_scan_bounded_before_the_settlement_stops_there():
    events, starts = await _interleaved()
    waiter = SessionWaiter(events, start_grace_seconds=1)

    outcome = await waiter.scan("room-1", "A", after=starts["A"], until=4)

    assert outcome.paused is True
    assert outcome.settlement is None
    assert outcome.last_seq == 4


@pytest.mark.asyncio
async def test_a_tombstone_inside_the_bound_lets_no_later_record_in():
    events = InMemoryRoomEventStore()
    await _run_event(events, "run_started", "A", "run-a")
    # A healed hole: the read skips it, so a page reaches past the bound.
    await events.append(conversation_id="room-1", kind="skipped", payload_public={})
    until = await _run_event(events, "run_waiting_input", "A", "run-a")
    await _run_event(events, "run_settled", "A", "run-a", {"status": "completed"})
    waiter = SessionWaiter(events, start_grace_seconds=1)

    outcome = await waiter.scan("room-1", "A", after=0, until=until)

    assert outcome.last_seq == until
    assert outcome.settlement is None
    assert outcome.paused is True
