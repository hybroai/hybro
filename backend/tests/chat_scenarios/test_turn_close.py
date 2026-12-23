"""A Session that the owner closes or deletes under a turn, and the Client API's refusals, on the
real app (B4 plan 2.5, 2.6)."""

from __future__ import annotations

import asyncio
import secrets
from typing import Any

import pytest

from tests.chat_scenarios.checks import finished, marker, tool_results
from tests.chat_scenarios.proxy import Fault, coded

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio(loop_scope="module"),
]

MESSAGES = "/api/v1/sessions/messages"
EVENTS = r"/api/v1/sessions/[^/]+/events"

# How the owner ends a Session in the Panel; chat treats both alike.
ENDED = pytest.mark.parametrize("end", ["close_session", "delete_session"])


async def _room(rig, name: str, **options: Any) -> tuple[str, Any]:
    agent_id, agent = await rig.add_agent(name=name, **options)
    return await rig.create_room([agent_id]), agent


async def _send(rig, room_id: str, tag: str) -> str:
    request_id = secrets.token_hex(8)
    ack = await rig.send(room_id, f"hi {tag}", client_request_id=request_id)
    assert ack["success"] is True, ack
    return request_id


async def _until(condition, seconds: float = 60.0) -> None:
    for _ in range(int(seconds * 10)):
        if await condition():
            return
        await asyncio.sleep(0.1)
    raise AssertionError("the condition never held")


async def _faulted(rig, room_id: str, fault: Fault, tag: str):
    rig.proxy.add(fault)
    try:
        request_id = await _send(rig, room_id, tag)
        return await finished(rig, room_id, request_id, tag)
    finally:
        rig.proxy.clear()


@ENDED
async def test_a_close_after_a_step_was_accepted_fails_the_turn(rig, end):
    gate = asyncio.Event()
    room_id, agent = await _room(rig, "ClosedAfterStepAgent", gate=gate)
    tag = marker("one_call")
    request_id = await _send(rig, room_id, tag)

    async def called() -> bool:
        return bool(agent.started)

    try:
        await _until(called)
        turn = await rig.turn(room_id, request_id)
        await getattr(rig, end)(turn["session_id"])
        done = await finished(rig, room_id, request_id, tag)
    finally:
        gate.set()

    assert (done.turn["status"], done.turn["reason"]) == ("failed", "session_closed")
    assert done.statuses()[-1] == "failed"
    assert done.types()[-1] == "run_settled"
    link = await rig.link(room_id)
    assert (link["state"], link["session_id"]) == ("closed", turn["session_id"])


@ENDED
async def test_an_idle_close_moves_the_next_turn_to_session_two(rig, end):
    room_id, agent = await _room(rig, "IdleCloseAgent", reply="second session")
    first_tag = marker("one_call")
    first = await finished(
        rig, room_id, await _send(rig, room_id, first_tag), first_tag
    )
    assert first.turn["status"] == "completed"
    await getattr(rig, end)(first.turn["session_id"])

    tag = marker("one_call")
    done = await finished(rig, room_id, await _send(rig, room_id, tag), tag)

    assert done.turn["status"] == "completed"
    assert done.turn["session_id"] != first.turn["session_id"]
    link = await rig.link(room_id)
    assert link["session_count"] == 2
    assert link["past_session_ids"] == [first.turn["session_id"]]
    assert (link["state"], link["session_id"]) == ("open", done.turn["session_id"])
    assert len(agent.received) == 2


async def test_a_cursor_ahead_reconnects_from_zero_and_writes_the_link_down(rig):
    # The Step is still open when the turn reads it after the refusal; an ended
    # one needs no second connection.
    room_id, _ = await _room(rig, "CursorAheadAgent", delay=0.5)
    first_tag = marker("one_call")
    first = await finished(
        rig, room_id, await _send(rig, room_id, first_tag), first_tag
    )
    assert first.turn["status"] == "completed"
    await rig.update_link(room_id, {"$set": {"stream_cursor": 10**6}})
    streams = rig.proxy.seen("GET", EVENTS)

    tag = marker("one_call")
    done = await finished(rig, room_id, await _send(rig, room_id, tag), tag)

    assert done.turn["status"] == "completed"
    # The refused connection, then one from the Session's start.
    assert rig.proxy.seen("GET", EVENTS) >= streams + 2
    written = (await rig.link(room_id))["stream_cursor"]
    assert written is not None and written < 10**6

    third_tag = marker("one_call")
    third = await finished(
        rig, room_id, await _send(rig, room_id, third_tag), third_tag
    )
    assert third.turn["status"] == "completed"


async def test_a_401_fails_the_turn_unauthorized(rig):
    room_id, _ = await _room(rig, "UnauthorizedAgent")
    done = await _faulted(
        rig,
        room_id,
        Fault("POST", MESSAGES, **coded(401, "unknown_client_token"), times=1),
        marker("one_call"),
    )

    assert (done.turn["status"], done.turn["reason"]) == (
        "failed",
        "client_api_unauthorized",
    )


async def test_a_429_stream_limit_waits_retry_after(rig):
    room_id, _ = await _room(rig, "StreamLimitAgent")
    streams = rig.proxy.seen("GET", EVENTS)
    done = await _faulted(
        rig,
        room_id,
        Fault(
            "GET",
            EVENTS,
            **coded(429, "stream_limit", **{"Retry-After": "1"}),
            times=1,
        ),
        marker("one_call"),
    )

    assert done.turn["status"] == "completed"
    assert rig.proxy.seen("GET", EVENTS) >= streams + 2


@pytest.mark.parametrize(
    ("status", "code"), [(422, "invalid_request"), (409, "request_conflict")]
)
async def test_a_bug_refusal_fails_the_turn_internal_error(rig, status, code):
    room_id, agent = await _room(rig, f"Refused{status}Agent")
    done = await _faulted(
        rig,
        room_id,
        Fault("POST", MESSAGES, **coded(status, code), times=1),
        marker("one_call"),
    )

    assert (done.turn["status"], done.turn["reason"]) == ("failed", "internal_error")
    assert agent.received == []


async def test_agent_not_found_reaches_the_model_as_a_failed_result(rig):
    room_id, agent = await _room(rig, "NotFoundAgent")
    tag = marker("one_call")
    done = await _faulted(
        rig,
        room_id,
        Fault("POST", MESSAGES, **coded(404, "agent_not_found"), times=1),
        tag,
    )

    assert done.turn["status"] == "completed"
    (end,) = done.of_type("tool_execution_end")
    assert end["outcome"] == "failed"
    (result,) = tool_results(done.requests[1])
    assert result["is_error"] is True
    assert agent.received == []
