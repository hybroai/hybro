"""Scenarios on the second configuration (plan 14.1): a 10-s ``fast``
deadline and sequential ``ultimate`` calls, in their own app subprocess.

The empty scope runs first: it needs an owner with no agent.
"""

from __future__ import annotations

import secrets
import time

import pytest

from tests.chat_scenarios.checks import (
    NEEDS_STEP,
    finished,
    marker,
    tool_results,
    with_message,
)
from tests.chat_scenarios.rig import Concurrency

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio(loop_scope="module"),
    NEEDS_STEP,
]

FAST_DEADLINE_SECONDS = 10
# Each Step is held under its own limit and the turn's remaining time.
HELD_SECONDS = 6.0


async def test_an_empty_scope_after_run_started_fails_the_turn(limits_rig):
    rig = limits_rig
    room_id = await rig.create_room([])
    request_id = secrets.token_hex(8)
    tag = marker("text")

    # O3's example: an all_agents send when the owner has no agent.
    ack = await rig.send(
        room_id,
        f"anyone {tag}",
        client_request_id=request_id,
        scope={"source": "all_agents"},
    )
    assert ack["success"] is True, ack
    done = await finished(rig, room_id, request_id, tag)

    # O3 (a): the generic frames.
    assert done.types() == ["run_started", "run_settled"]
    (settled,) = done.of_type("run_settled")
    assert settled["status"] == "failed"
    assert settled["failure_code"] == "internal_error"
    terminal = [r for r in done.rows if r["kind"] == "processing_status"][-1]
    assert terminal["payload_public"]["status"] == "failed"
    assert terminal["payload_public"]["details"] is None
    assert done.turn["status"] == "failed"
    assert done.turn["reason"] == "no_agents_in_scope"
    assert done.requests == []


async def test_sequential_calls_run_one_at_a_time(limits_rig):
    rig = limits_rig
    shared = Concurrency()
    agents = [
        await rig.add_agent(echo=True, delay=0.3, shared=shared) for _ in range(3)
    ]
    room_id = await rig.create_room([agent_id for agent_id, _ in agents])
    tag = marker("call_each")
    request_id = secrets.token_hex(8)

    ack = await rig.send(
        room_id, f"line {tag}", client_request_id=request_id, mode="supervisor"
    )
    assert ack["success"] is True, ack
    done = await finished(rig, room_id, request_id, tag)

    assert done.turn["status"] == "completed"
    assert shared.most == 1
    assert shared.started == [
        with_message(f"task {n}", f"line {tag}") for n in range(3)
    ]


async def test_the_clock_stops_while_steps_run(limits_rig):
    rig = limits_rig
    agent_id, agent = await rig.add_agent(echo=True, delay=HELD_SECONDS)
    room_id = await rig.create_room([agent_id])
    tag = marker("two_batches")
    request_id = secrets.token_hex(8)

    started = time.monotonic()
    ack = await rig.send(room_id, f"slow {tag}", client_request_id=request_id)
    assert ack["success"] is True, ack
    done = await finished(rig, room_id, request_id, tag)
    elapsed = time.monotonic() - started

    assert done.turn["status"] == "completed"
    assert [call["step_state"] for call in done.turn["calls"]] == ["completed"] * 2
    batches = [with_message(f"batch {n}", f"slow {tag}") for n in range(2)]
    assert agent.received == batches
    second, third = done.requests[1], done.requests[2]
    # The echo agent answers its whole text, the person's message last.
    assert tool_results(second)[-1]["content"].endswith("\n" + batches[0])
    assert tool_results(third)[-1]["content"].endswith("\n" + batches[1])
    # Only a stopped clock lets two 6-s Steps fit in a 10-s deadline.
    assert elapsed > FAST_DEADLINE_SECONDS
