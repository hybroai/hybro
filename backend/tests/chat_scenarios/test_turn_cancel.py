"""Cancel of a chat turn on the real app (B4 plan 2.3), through the test
route ``POST /test/chat/messages/{id}/cancel``."""

from __future__ import annotations

import asyncio
import secrets
from typing import Any

import pytest

from tests.chat_scenarios.checks import finished, marker
from tests.chat_scenarios.proxy import Fault, coded
from tests.chat_scenarios.test_turn_recovery import INTERRUPT_SECONDS

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]

CANCELED = {
    "http_status": 200,
    "status": "canceled",
    "cancellation_applied": True,
    "reconciled": True,
}
STEP_CANCEL = r"/api/v1/sessions/[^/]+/steps/[^/]+/cancel"
STEP_READ = r"/api/v1/sessions/[^/]+/steps/[^/]+"
# The cancel's reads of the open Steps share the 30-s cancel deadline; the
# bound leaves room for the restart, the probe and the cancel finish.
CANCEL_READS_SECONDS = 75


async def _room(rig, name: str, **options: Any) -> tuple[str, Any]:
    agent_id, agent = await rig.add_agent(name=name, **options)
    return await rig.create_room([agent_id]), agent


async def _send(rig, room_id: str, tag: str) -> tuple[str, str]:
    request_id = secrets.token_hex(8)
    ack = await rig.send(room_id, f"hi {tag}", client_request_id=request_id)
    assert ack["success"] is True, ack
    return request_id, ack["message_id"]


async def _until(condition, seconds: float = 60.0) -> None:
    for _ in range(int(seconds * 10)):
        if await condition():
            return
        await asyncio.sleep(0.1)
    raise AssertionError("the condition never held")


async def _canceled(rig, room_id: str, request_id: str, tag: str | None = None):
    done = await finished(rig, room_id, request_id, tag)
    assert (done.turn["status"], done.turn["reason"]) == (
        "canceled",
        "cancellation requested",
    )
    assert done.statuses()[-1] == "canceled"
    assert done.snapshot is not None
    return done


async def test_a_cancel_before_the_first_model_turn(rig):
    room_id, _ = await _room(rig, "BeforeModelAgent")
    tag = marker("text")
    fault = rig.proxy.add(
        Fault("GET", "/api/v1/agents/discovery", **coded(503, "busy"))
    )
    try:
        request_id, message_id = await _send(rig, room_id, tag)

        async def retried() -> bool:
            return fault.hits >= 2

        await _until(retried)
        ack = await rig.cancel(room_id, message_id)
    finally:
        rig.proxy.clear()

    assert ack == CANCELED
    await _canceled(rig, room_id, request_id)
    assert rig.model_requests(tag) == []


async def test_a_cancel_mid_model(rig):
    room_id, _ = await _room(rig, "MidModelCancelAgent")
    tag = marker("held_text")
    request_id, message_id = await _send(rig, room_id, tag)
    await rig.held(tag)

    ack = await rig.cancel(room_id, message_id, cause="room_closed")
    rig.release(tag)

    assert ack == CANCELED
    done = await _canceled(rig, room_id, request_id)
    assert done.turn["loop_state"]["cancellation_cause"] == "room_closed"
    assert done.answer() is None


async def test_a_cancel_mid_batch_cancels_its_step(rig):
    gate = asyncio.Event()
    room_id, agent = await _room(rig, "MidBatchCancelAgent", gate=gate)
    cancels = rig.proxy.seen("POST", STEP_CANCEL)
    tag = marker("one_call")
    request_id, message_id = await _send(rig, room_id, tag)

    async def called() -> bool:
        return bool(agent.started)

    try:
        await _until(called)
        active = await rig.active([room_id])
        assert [turn["state"] for turn in active] == ["processing"]
        ack = await rig.cancel(room_id, message_id)
    finally:
        gate.set()

    assert ack == CANCELED
    done = await _canceled(rig, room_id, request_id)
    # The open Step was canceled by id; the call keeps no result.
    assert rig.proxy.seen("POST", STEP_CANCEL) == cancels + 1
    assert done.types().count("tool_execution_end") == 1
    assert await rig.active([room_id]) == []


async def test_a_cancel_during_a_send_retry(rig):
    room_id, _ = await _room(rig, "SendRetryAgent")
    cancels = rig.proxy.seen("POST", STEP_CANCEL)
    tag = marker("one_call")
    fault = rig.proxy.add(
        Fault("POST", "/api/v1/sessions/messages", **coded(503, "busy"))
    )
    try:
        request_id, message_id = await _send(rig, room_id, tag)

        async def retried() -> bool:
            return fault.hits >= 2

        await _until(retried)
        ack = await rig.cancel(room_id, message_id)
    finally:
        rig.proxy.clear()

    assert ack == CANCELED
    await _canceled(rig, room_id, request_id)
    # The send's answer was unknown: its Step is canceled by id anyway.
    assert rig.proxy.seen("POST", STEP_CANCEL) == cancels + 1


async def test_a_cancel_after_a_restart_with_no_live_task(rig):
    gate = asyncio.Event()
    room_id, agent = await _room(rig, "RestartCancelAgent", gate=gate)
    tag = marker("one_call")
    request_id, message_id = await _send(rig, room_id, tag)

    async def called() -> bool:
        return bool(agent.started)

    try:
        await _until(called)
        await rig.restart(kill=True)
        ack = await rig.cancel(room_id, message_id)
        await rig.ended_turn(room_id, request_id, seconds=INTERRUPT_SECONDS)
    finally:
        gate.set()

    assert ack["status"] in {"canceled", "cancellation_pending"}, ack
    await _canceled(rig, room_id, request_id)


async def test_a_cancel_of_a_settling_turn_changes_nothing(rig):
    room_id, _ = await _room(rig, "SettlingCancelAgent")
    tag = marker("retry_always")
    rig.arm("settle", "raise")
    try:
        request_id, message_id = await _send(rig, room_id, tag)

        async def settling() -> bool:
            stored = await rig.turn(room_id, request_id)
            return stored is not None and stored["status"] == "settling"

        await _until(settling)
        before = await rig.turn(room_id, request_id)
        ack = await rig.cancel(room_id, message_id)
        after = await rig.turn(room_id, request_id)
    finally:
        rig.disarm("settle")

    assert ack == {
        "http_status": 200,
        "status": before["loop_state"]["status"],
        "cancellation_applied": False,
        "reconciled": True,
    }
    assert after["status"] == "settling"
    assert after["loop_state"]["cancellation_cause"] is None
    done = await finished(rig, room_id, request_id)
    assert done.turn["status"] == before["loop_state"]["status"]


async def test_a_cancel_stored_before_a_restart_ends_the_turn_canceled(rig):
    """R1 (cancel redesign): a ``waiting`` turn with a stored cancel request
    is canceled by the next start's pass, not resumed."""

    gate = asyncio.Event()
    room_id, agent = await _room(rig, "StoredCancelAgent", gate=gate)
    tag = marker("one_call")
    request_id, _message_id = await _send(rig, room_id, tag)

    async def waiting() -> bool:
        stored = await rig.turn(room_id, request_id)
        return (
            bool(agent.started)
            and stored is not None
            and (stored["status"] == "waiting")
        )

    try:
        await _until(waiting)
        await rig._stop_process(kill=True)  # noqa: SLF001
        assert (await rig.turn(room_id, request_id))["status"] == "waiting"
        await rig.update_turn(
            room_id, request_id, {"$set": {"cancel_requested": "user_requested"}}
        )
        calls = len(agent.received)
        requests = len(rig.model_requests(tag))
        await rig.restart(kill=True)
        await rig.ended_turn(room_id, request_id, seconds=INTERRUPT_SECONDS)
    finally:
        gate.set()

    await _canceled(rig, room_id, request_id)
    assert len(agent.received) == calls
    assert len(rig.model_requests(tag)) == requests


async def test_a_stored_cancel_whose_step_reads_fail_ends_within_the_cancel_deadline(
    rig,
):
    """PR 330 comment 1: the cancel reads the open Step after it has begun,
    so no cancel ends that read. Every read answers 503: the cancel finishes
    after the 30-s deadline the reads share, not after 600 s."""

    gate = asyncio.Event()
    room_id, agent = await _room(rig, "ReadOutageCancelAgent", gate=gate)
    tag = marker("one_call")
    request_id, _message_id = await _send(rig, room_id, tag)

    async def waiting() -> bool:
        stored = await rig.turn(room_id, request_id)
        return (
            bool(agent.started)
            and stored is not None
            and (stored["status"] == "waiting")
        )

    try:
        await _until(waiting)
        await rig._stop_process(kill=True)  # noqa: SLF001
        await rig.update_turn(
            room_id, request_id, {"$set": {"cancel_requested": "user_requested"}}
        )
        fault = rig.proxy.add(Fault("GET", STEP_READ, **coded(503, "busy")))
        await rig.restart(kill=True)
        await rig.ended_turn(room_id, request_id, seconds=CANCEL_READS_SECONDS)
    finally:
        rig.proxy.clear()
        gate.set()

    assert fault.hits >= 2
    await _canceled(rig, room_id, request_id)
