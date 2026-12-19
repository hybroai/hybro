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
import time
from datetime import UTC, datetime
from typing import Any

import pytest

from chat.orchestrator.turns import OPEN_TURN_STATUSES
from tests.chat_scenarios.checks import NEEDS_STEP, finished, marker, tool_results
from tests.chat_scenarios.rig import WORKER_INTERVAL_SECONDS

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]

# The core fails a Step whose driver died once its execution lease (60 s)
# lapses and its recovery cycle runs.
INTERRUPT_SECONDS = 150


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

    assert rig.proxy.own_requests() == []


@NEEDS_STEP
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


@NEEDS_STEP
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


@NEEDS_STEP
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


@NEEDS_STEP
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


@NEEDS_STEP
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


@NEEDS_STEP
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


@NEEDS_STEP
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


@NEEDS_STEP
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


@NEEDS_STEP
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


@NEEDS_STEP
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


# -- the resume (commit 4) -------------------------------------------------------------


@NEEDS_STEP
async def test_a_waiting_turn_killed_before_its_batch_end_resumes(rig):
    room_id, _ = await _room(rig, "BatchEndAgent")
    tag = marker("one_call")
    rig.arm("batch_end")
    request_id = await _send(rig, room_id, tag)
    await rig.exited()
    stored = await rig.turn(room_id, request_id)
    assert stored["status"] == "waiting"
    assert stored["calls"][0]["result"] is not None

    await rig.restart(kill=True)
    done = await finished(rig, room_id, request_id, tag)

    assert done.turn["status"] == "completed"
    types = done.types()
    assert types.count("tool_execution_end") == 1
    assert types.index("tool_execution_end") < types.index("turn_end")
    assert types.count("turn_end") == 2
    assert done.answer()["message_content"]["message_text"] == "All done."


@NEEDS_STEP
async def test_a_step_mid_call_at_the_kill_reaches_the_model_failed(rig):
    gate = asyncio.Event()
    room_id, agent = await _room(rig, "MidCallAgent", gate=gate)
    tag = marker("one_call")
    request_id = await _send(rig, room_id, tag)
    for _ in range(300):
        if agent.started:
            break
        await asyncio.sleep(0.1)
    assert agent.started

    await rig.restart(kill=True)
    try:
        # The core fails the Step once its 60-s execution lease lapses.
        await rig.ended_turn(room_id, request_id, seconds=INTERRUPT_SECONDS)
        done = await finished(rig, room_id, request_id, tag)
    finally:
        gate.set()

    assert done.turn["status"] == "completed"
    (call,) = done.turn["calls"]
    assert call["step_state"] == "failed"
    (result,) = tool_results(done.requests[-1])
    assert result["is_error"] is True
    assert len(agent.started) == 1


@NEEDS_STEP
async def test_a_step_ended_but_not_applied_is_read_once_and_applied_once(rig):
    room_id, _ = await _room(rig, "UnappliedAgent", reply="the reply")
    tag = marker("one_call")
    rig.arm("step_end")
    request_id = await _send(rig, room_id, tag)
    await rig.exited()
    before = rig.log_path.read_text(errors="replace").count(
        "event=chat_step_read_by_id"
    )

    await rig.restart(kill=True)
    done = await finished(rig, room_id, request_id, tag)

    assert done.turn["status"] == "completed"
    assert done.types().count("tool_execution_end") == 1
    after = rig.log_path.read_text(errors="replace").count("event=chat_step_read_by_id")
    assert after - before == 1
    (result,) = tool_results(done.requests[-1])
    assert result["content"].endswith("\nthe reply")


@NEEDS_STEP
async def test_queued_calls_are_sent_after_the_restart_within_the_limit(rig):
    gate = asyncio.Event()
    room_id, agent = await _room(rig, "QueueAgent", gate=gate)
    tag = marker("five_calls")
    request_id = await _send(rig, room_id, tag)
    for _ in range(300):
        if len(agent.started) >= 3:
            break
        await asyncio.sleep(0.1)
    await asyncio.sleep(1)
    assert len(agent.started) == 3

    await rig.restart(kill=True)
    try:
        # The three open Steps fail once their 60-s execution lease lapses
        # (``execution/orchestrator/session.py``); the resume's reads or the
        # stream see it, and the two queued calls are sent.
        for _ in range(INTERRUPT_SECONDS * 10):
            if len(agent.started) >= 5:
                break
            await asyncio.sleep(0.1)
        await asyncio.sleep(1)
        assert len(agent.started) == 5
        stored = await rig.turn(room_id, request_id)
        open_calls = [
            call
            for call in stored["calls"]
            if call.get("receipt_at") is not None and call.get("result") is None
        ]
        assert len(open_calls) <= 3
    finally:
        gate.set()
    done = await finished(rig, room_id, request_id, tag)

    assert done.turn["status"] == "completed"
    assert len(done.turn["calls"]) == 5
    assert len(agent.started) == 5


# The longest a room may wait for a transaction the killed app left open.
# The rig limits a transaction's life to a few seconds (``Rig.start``); with
# MongoDB's default of 60 s the room waits 60 to 90 s.
ORPHAN_TRANSACTION_SECONDS = 30


@NEEDS_STEP
async def test_a_kill_inside_a_frame_append_does_not_hold_the_turn(rig):
    room_id, _ = await _room(rig, "CommitKillAgent")
    tag = marker("held_call")
    request_id = await _send(rig, room_id, tag)
    await rig.held(tag)
    # The next frame's transaction holds the room's sequence counter when
    # the app exits; the restarted app's appends wait for it to end.
    rig.arm("event_commit", content=room_id)
    rig.release(tag)
    await rig.exited()
    killed = time.monotonic()

    await rig.restart(kill=True)
    await rig.ended_turn(room_id, request_id, seconds=ORPHAN_TRANSACTION_SECONDS)
    waited = time.monotonic() - killed

    assert waited < ORPHAN_TRANSACTION_SECONDS, waited
    await finished(rig, room_id, request_id)


async def test_no_turn_is_left_open_after_the_pass(rig):
    await asyncio.sleep(WORKER_INTERVAL_SECONDS + 1)

    open_turns = await rig.find(
        "chat_turns", {"status": {"$in": list(OPEN_TURN_STATUSES)}}
    )
    assert open_turns == []
