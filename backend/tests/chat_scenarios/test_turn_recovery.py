"""Recovery of open chat turns across a restart, on the real app (B4 2.4).

Each scenario leaves a turn open, by a SIGKILL while the model holds, by a
fault that exits the app at a named point (``faults.py``), or by a state
seeded in MongoDB while the app is down, then restarts the app and checks
that the recovery pass ended the turn as the table says, with a room log
that still folds (``checks.finished``).
"""

from __future__ import annotations

import asyncio
import secrets
from datetime import UTC, datetime
from typing import Any

import pytest

from chat.orchestrator.turns import OPEN_TURN_STATUSES
from tests.chat_scenarios.checks import finished, marker
from tests.chat_scenarios.rig import WORKER_INTERVAL_SECONDS

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]


async def _room(rig, name: str, **options: Any) -> tuple[str, Any]:
    agent_id, agent = await rig.add_agent(name=name, **options)
    return await rig.create_room([agent_id]), agent


async def _send(rig, room_id: str, tag: str) -> str:
    request_id = secrets.token_hex(8)
    ack = await rig.send(room_id, f"hi {tag}", client_request_id=request_id)
    assert ack["success"] is True, ack
    return request_id


async def test_no_turn_means_no_request_to_its_own_port(rig):
    # Runs first: the pass runs at start and every interval, and makes no
    # HTTP call until it selects a turn.
    await asyncio.sleep(2 * WORKER_INTERVAL_SECONDS + 1)

    assert rig.proxy.requests == []


async def test_a_turn_killed_mid_model_ends_interrupted(rig):
    room_id, _ = await _room(rig, "MidModelAgent")
    tag = marker("held_text")
    request_id = await _send(rig, room_id, tag)
    await rig.held(tag)

    await rig.restart(kill=True)
    done = await finished(rig, room_id, request_id)

    assert (done.turn["status"], done.turn["reason"]) == ("failed", "interrupted")
    assert done.statuses()[-1] == "failed"
    assert done.types()[-1] == "run_settled"
    assert done.answer() is None


async def test_a_kill_after_the_final_message_end_completes_the_turn(rig):
    room_id, _ = await _room(rig, "FinalEndAgent")
    tag = marker("text")
    rig.arm("final_turn_end")
    request_id = await _send(rig, room_id, tag)
    await rig.exited()

    await rig.restart(kill=True)
    done = await finished(rig, room_id, request_id)

    assert done.turn["status"] == "completed"
    assert done.types().count("message_end") == 1
    assert done.types().count("turn_end") == 1
    assert done.answer() is not None


async def test_a_kill_before_the_settling_write_completes_the_turn(rig):
    room_id, _ = await _room(rig, "SettlingAgent")
    tag = marker("text")
    rig.arm("settling")
    request_id = await _send(rig, room_id, tag)
    await rig.exited()

    await rig.restart(kill=True)
    done = await finished(rig, room_id, request_id)

    assert done.turn["status"] == "completed"
    assert done.answer() is not None


async def test_a_settling_turn_with_its_answer_finishes_its_settlement(rig):
    room_id, _ = await _room(rig, "AnswerAgent")
    tag = marker("text")
    rig.arm("final_answer")
    request_id = await _send(rig, room_id, tag)
    await rig.exited()
    stored = await rig.turn(room_id, request_id)
    assert stored["status"] == "settling"

    await rig.restart(kill=True)
    done = await finished(rig, room_id, request_id)

    assert done.turn["status"] == "completed"
    assert done.answer() is not None
    assert done.statuses()[-1] == "completed"


async def test_a_settling_turn_without_an_answer_writes_its_settlement(rig):
    room_id, _ = await _room(rig, "NoAnswerAgent")
    tag = marker("retry_always")
    rig.arm("settle")
    request_id = await _send(rig, room_id, tag)
    await rig.exited()
    stored = await rig.turn(room_id, request_id)
    assert stored["status"] == "settling"

    await rig.restart(kill=True)
    done = await finished(rig, room_id, request_id)

    assert done.turn["status"] == "failed"
    assert done.turn["reason"] == stored["loop_state"]["terminal_reason"]
    assert done.types()[-1] == "run_settled"


async def test_seeded_canceling_and_pending_termination_turns_end_as_stored(rig):
    canceled_room, _ = await _room(rig, "CancelingAgent")
    decided_room, _ = await _room(rig, "DecidedAgent")
    canceled_tag = marker("held_text")
    decided_tag = marker("held_text")
    canceled = await _send(rig, canceled_room, canceled_tag)
    decided = await _send(rig, decided_room, decided_tag)
    await rig.held(canceled_tag)
    await rig.held(decided_tag)
    await rig._stop_process(kill=True)  # noqa: SLF001

    turn = await rig.turn(canceled_room, canceled)
    await rig.update_turn(
        canceled_room,
        canceled,
        {
            "$set": {
                "status": "canceling",
                "loop_state.status": "canceling",
                "loop_state.cancellation_command_id": f"cancel:{turn['turn_id']}",
                "loop_state.cancellation_requested_at": datetime.now(UTC),
                "loop_state.cancellation_cause": "user_requested",
                "loop_state.recovery_claim.kind": "cancellation",
            }
        },
    )
    await rig.update_turn(
        decided_room,
        decided,
        {
            "$set": {
                "loop_state.pending_termination": {
                    "status": "failed",
                    "reason": "internal_error",
                    "cancellation_cause": None,
                }
            }
        },
    )
    await rig.restart(kill=True)

    done = await finished(rig, canceled_room, canceled)
    assert (done.turn["status"], done.turn["reason"]) == (
        "canceled",
        "cancellation requested",
    )
    assert done.statuses()[-1] == "canceled"
    done = await finished(rig, decided_room, decided)
    assert (done.turn["status"], done.turn["reason"]) == ("failed", "internal_error")


async def test_seeded_accepted_turns_end_as_the_table_says(rig):
    room_id, _ = await _room(rig, "TemplateAgent")
    tag = marker("text")
    template_request = await _send(rig, room_id, tag)
    template = (await finished(rig, room_id, template_request)).turn
    (message,) = [
        doc
        for doc in await rig.find("room_user_messages", {"room_id": room_id})
        if doc.get("client_request_id") == template_request
    ]
    orphan_room, _ = await _room(rig, "OrphanAgent")
    adopted_room, _ = await _room(rig, "AdoptedAgent")
    await rig._stop_process(kill=True)  # noqa: SLF001

    now = datetime.now(UTC)

    def accepted(room: str, request_id: str, message_id: str | None) -> dict:
        return {
            **template,
            "turn_id": "turn_" + secrets.token_hex(16),
            "room_id": room,
            "client_request_id": request_id,
            "user_message_id": message_id,
            "status": "accepted",
            "reason": None,
            "session_id": None,
            "calls": [],
            "memory_answer_text": None,
            "driver_id": "driver_earlier",
            "loop_state": None,
            "tool_targets": [],
            "settlement": None,
            "left_open_at": None,
            "state_version": 0,
            "created_at": now,
            "updated_at": now,
        }

    orphan_request = secrets.token_hex(8)
    await rig.insert("chat_turns", accepted(orphan_room, orphan_request, None))
    adopted_request = secrets.token_hex(8)
    adopted_message = secrets.token_hex(8)
    await rig.insert(
        "room_user_messages",
        {
            **message,
            "room_id": adopted_room,
            "message_id": adopted_message,
            "client_request_id": adopted_request,
        },
    )
    await rig.insert("chat_turns", accepted(adopted_room, adopted_request, None))
    await rig.restart(kill=True)

    # No message under its request id: the turn is deleted.
    for _ in range(100):
        if await rig.turn(orphan_room, orphan_request) is None:
            break
        await asyncio.sleep(0.1)
    assert await rig.turn(orphan_room, orphan_request) is None
    # Its message found: adopted, then a failed start.
    done = await finished(rig, adopted_room, adopted_request)
    assert (done.turn["status"], done.turn["reason"]) == ("failed", "start_failed")
    assert done.turn["user_message_id"] == adopted_message
    assert done.statuses() == ["failed"]

    # A status already in the log is kept: no second one follows.
    await rig._stop_process(kill=True)  # noqa: SLF001
    await rig.update_turn(
        adopted_room,
        adopted_request,
        {"$set": {"status": "accepted", "reason": None, "driver_id": "driver_x"}},
    )
    await rig.restart(kill=True)
    done = await finished(rig, adopted_room, adopted_request)
    assert (done.turn["status"], done.turn["reason"]) == ("failed", None)
    assert done.statuses() == ["failed"]


async def test_a_lost_write_is_closed_by_the_done_callback(rig):
    room_id, _ = await _room(rig, "LostWriteAgent")
    tag = marker("held_text")
    request_id = await _send(rig, room_id, tag)
    await rig.held(tag)
    await rig.update_turn(room_id, request_id, {"$inc": {"state_version": 1}})

    rig.release(tag)
    done = await finished(rig, room_id, request_id)

    assert (done.turn["status"], done.turn["reason"]) == ("failed", "interrupted")
    assert done.turn["left_open_at"] is not None


async def test_a_task_that_raises_is_recovered_at_once(rig):
    gate = asyncio.Event()
    room_id, _ = await _room(rig, "RaisingAgent", gate=gate)
    tag = marker("one_call")
    rig.arm("read_due", "raise")
    try:
        request_id = await _send(rig, room_id, tag)
        done = await finished(rig, room_id, request_id)
    finally:
        rig.disarm("read_due")
        gate.set()

    assert (done.turn["status"], done.turn["reason"]) == ("failed", "interrupted")
    assert done.turn["left_open_at"] is not None


async def test_a_waiting_turn_its_task_left_open_is_closed_after_a_restart(rig):
    gate = asyncio.Event()
    room_id, _ = await _room(rig, "LeftOpenAgent", gate=gate)
    tag = marker("one_call")
    rig.arm("read_due", "raise")
    rig.arm("settle", "raise")
    try:
        request_id = await _send(rig, room_id, tag)
        for _ in range(300):
            stored = await rig.turn(room_id, request_id)
            if stored is not None and stored.get("left_open_at") is not None:
                break
            await asyncio.sleep(0.1)
        assert stored is not None and stored["left_open_at"] is not None
        await rig._stop_process(kill=True)  # noqa: SLF001
    finally:
        rig.disarm("read_due")
        rig.disarm("settle")
    requests = len(rig.model_requests(tag))

    await rig.restart(kill=True)
    done = await finished(rig, room_id, request_id)
    gate.set()

    assert (done.turn["status"], done.turn["reason"]) == ("failed", "interrupted")
    # Closed, not resumed: the model was not asked again.
    assert len(rig.model_requests(tag)) == requests


async def test_no_turn_is_left_open_after_the_pass(rig):
    await asyncio.sleep(WORKER_INTERVAL_SECONDS + 1)

    open_turns = await rig.find(
        "chat_turns", {"status": {"$in": list(OPEN_TURN_STATUSES)}}
    )
    assert open_turns == []
