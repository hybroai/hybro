"""Startup and shutdown with turns open, on the real app (B4 plan 2.7)."""

from __future__ import annotations

import asyncio
import secrets
import signal
import time
from typing import Any

import pytest

from tests.chat_scenarios.checks import finished, marker, tool_results
from tests.chat_scenarios.proxy import Fault
from tests.chat_scenarios.test_turn_recovery import INTERRUPT_SECONDS

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio(loop_scope="module"),
]

# The app's 5-s graceful bound, and a second for the process to end.
SHUTDOWN_SECONDS = 6.0


async def _room(rig, name: str, **options: Any) -> tuple[str, Any]:
    agent_id, agent = await rig.add_agent(name=name, **options)
    return await rig.create_room([agent_id]), agent


async def _waiting(rig, name: str) -> tuple[str, str, str, asyncio.Event]:
    """A turn waiting on a held agent call."""

    gate = asyncio.Event()
    room_id, _agent = await _room(rig, name, gate=gate, reply="the late reply")
    request_id = secrets.token_hex(8)
    tag = marker("one_call")
    ack = await rig.send(room_id, f"hi {tag}", client_request_id=request_id)
    assert ack["success"] is True, ack
    await rig.task_stored(room_id, request_id)
    stored = await rig.turn(room_id, request_id)
    assert stored is not None and stored["status"] == "waiting"
    return room_id, request_id, tag, gate


async def test_sigterm_with_a_waiting_turn_exits_in_time_and_the_turn_resumes(rig):
    room_id, request_id, tag, gate = await _waiting(rig, "ShutdownAgent")
    process = rig.process
    assert process is not None

    started = time.monotonic()
    process.send_signal(signal.SIGTERM)
    await rig.exited(seconds=SHUTDOWN_SECONDS + 4)
    elapsed = time.monotonic() - started
    stored = await rig.turn(room_id, request_id)
    await rig.restart(kill=True)
    gate.set()
    await rig.ended_turn(room_id, request_id, seconds=INTERRUPT_SECONDS)
    done = await finished(rig, room_id, request_id, tag)

    assert elapsed <= SHUTDOWN_SECONDS, elapsed
    # Shutdown wrote nothing: the turn stayed open for the next start.
    assert stored["status"] == "waiting"
    assert stored["left_open_at"] is None
    # Resumed, not closed as interrupted.
    assert done.turn["status"] == "completed"
    # The core went on with the agent's task over the restart.
    (result,) = tool_results(done.requests[-1])
    assert result["content"].endswith("\nthe late reply")
    assert done.answer() is not None


async def test_the_first_pass_after_a_restart_waits_on_the_probe(rig):
    room_id, request_id, tag, gate = await _waiting(rig, "ProbeAgent")
    await rig._stop_process(kill=True)  # noqa: SLF001
    del rig.proxy.requests[:]
    # The first two probes meet no answer.
    probe = rig.proxy.add(Fault("GET", "/health", reset=True, times=2))
    try:
        await rig.restart(kill=True)
        gate.set()
        await rig.ended_turn(room_id, request_id, seconds=INTERRUPT_SECONDS)
    finally:
        rig.proxy.clear()
    done = await finished(rig, room_id, request_id, tag)

    # The pass's first own-port requests are the probe's, before any call.
    assert probe.hits == 2
    assert rig.proxy.own_requests()[:3] == [("GET", "/health")] * 3
    assert done.turn["status"] == "completed"
    # The core went on with the agent's task over the restart.
    (result,) = tool_results(done.requests[-1])
    assert result["content"].endswith("\nthe late reply")
