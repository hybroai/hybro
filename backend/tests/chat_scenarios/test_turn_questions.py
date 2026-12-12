"""Agent questions on a chat turn, end to end (B5).

The fake agent asks (``ScenarioAgent(asks=...)``); the Step is read as the
bundled orchestrator's client reads it, through the rig's test route.
"""

from __future__ import annotations

import asyncio
import secrets
import time

import pytest

from tests.chat_scenarios.checks import marker

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]


async def _send(rig, room_id, text, **options):
    request_id = options.pop("client_request_id", None) or secrets.token_hex(8)
    ack = await rig.send(room_id, text, client_request_id=request_id, **options)
    assert ack["success"] is True, ack
    return request_id, ack


async def _until(predicate, seconds=30.0):
    deadline = time.monotonic() + seconds
    while True:
        value = await predicate()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError("the condition did not hold in time")
        await asyncio.sleep(0.1)


async def orchestrator_step(rig, session_id, step_id):
    response = await rig.owner.get(
        f"{rig.api_url}/test/chat/sessions/{session_id}/steps/{step_id}"
    )
    if response.status_code == 404:
        return None
    response.raise_for_status()
    return response.json()


async def _held_step(rig, room_id, request_id):
    async def held():
        turn = await rig.turn(room_id, request_id)
        if not turn or not turn.get("calls") or not turn.get("session_id"):
            return None
        step = await orchestrator_step(
            rig, turn["session_id"], turn["calls"][0]["step_id"]
        )
        if step is None or step["state"] != "waiting_on_client":
            return None
        return turn, step

    return await _until(held)


async def test_a_held_question_never_expires(rig):
    """Characterization (plan 4.9): a question held for the orchestrator's
    client has no HITL interaction until it is published, so the HITL
    reconciler's expiry never reaches it and its Step stays held. Only a
    published question (passed on, or a rule's ask) can expire."""

    agent_id, agent = await rig.add_agent(asks=[{"question": "Which city?"}])
    room_id = await rig.create_room([agent_id])
    tag = marker("one_call")
    request_id, ack = await _send(rig, room_id, f"ask {tag}")
    turn, step = await _held_step(rig, room_id, request_id)
    (state,) = step["question_states"]
    assert (state["status"], state["asked_by"], state["round"]) == ("held", "agent", 0)
    (question,) = step["questions"]
    assert question["kind"] == "information"
    assert question["status"] == "held"
    try:
        assert (
            await rig.find(
                "hitl_interactions", {"interaction_id": state["question_id"]}
            )
            == []
        )
        response = await rig.owner.post(
            f"{rig.api_url}/test/chat/questions/{state['question_id']}/expire"
        )
        assert response.status_code == 404, response.text
        response = await rig.owner.post(f"{rig.api_url}/test/chat/hitl/reconcile")
        assert response.status_code == 200, response.text

        after = await orchestrator_step(
            rig, turn["session_id"], turn["calls"][0]["step_id"]
        )
        assert after["state"] == "waiting_on_client"
        assert [s["status"] for s in after["question_states"]] == ["held"]
    finally:
        await rig.cancel(room_id, ack["message_id"])
    ended = await rig.ended_turn(room_id, request_id)
    assert ended["status"] == "canceled"
