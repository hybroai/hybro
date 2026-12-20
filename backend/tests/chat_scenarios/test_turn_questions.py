"""Agent questions on a chat turn, end to end (B5).

The fake agent asks (``ScenarioAgent(asks=...)``); the Step is read as the
bundled orchestrator's client reads it, through the rig's test route.
"""

from __future__ import annotations

import asyncio
import secrets
import time

import pytest

from tests.chat_scenarios.checks import finished, marker, tool_results

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio(loop_scope="module"),
]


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


async def _expire(rig, session_id, question_id):
    response = await rig.owner.post(
        f"{rig.api_url}/test/chat/sessions/{session_id}/questions/{question_id}/expire"
    )
    assert response.status_code == 200, response.text


async def test_a_held_question_that_expires_fails_its_call(rig):
    agent_id, agent = await rig.add_agent(asks=[{"question": "Which city?"}])
    room_id = await rig.create_room([agent_id])
    # The model is still deciding when the question expires.
    tag = marker("held_call")
    request_id, _ack = await _send(rig, room_id, f"ask {tag}")
    turn, step = await _held_step(rig, room_id, request_id)
    question = step["question"]
    assert (question["kind"], question["text"]) == ("information", "Which city?")
    await rig.held(tag)

    await _expire(rig, turn["session_id"], question["question_id"])
    rig.release(tag)
    done = await finished(rig, room_id, request_id, tag)

    assert done.turn["status"] == "completed"
    assert done.turn["questions"] == []
    (call,) = done.turn["calls"]
    assert call["step_state"] == "failed"
    assert call["result"]["error_code"] == "question_expired"
    assert agent.follow_ups == []


async def test_a_question_that_expires_on_its_card_fails_the_turn(rig):
    agent_id, _agent = await rig.add_agent(asks=[{"question": "Which city?"}])
    room_id = await rig.create_room([agent_id])
    tag = marker("surface")
    request_id, _ack = await _send(rig, room_id, f"ask {tag}")
    card = await _card(rig, room_id)
    turn = await rig.turn(room_id, request_id)

    await _expire(rig, turn["session_id"], card["interaction_id"])
    done = await finished(rig, room_id, request_id, tag)

    assert done.turn["status"] == "failed"
    assert done.turn["reason"] == "Human input deadline expired"
    _request, response_frame = _card_frames(done)
    assert response_frame["status"] == "expired"
    assert await _cards(rig, room_id) == []


# -- a rule's ask, answered in the Inbox ---------------------------------------------


async def _rule(rig, agent_id):
    response = await rig.owner.post(
        f"{rig.api_url}/rules", json={"agent_id": agent_id, "answer": "ask"}
    )
    assert response.status_code == 201, response.text
    return response.json()["rule_id"]


async def _cards(rig, room_id):
    return await rig.cards(room_id)


async def _card(rig, room_id, *, other_than=None):
    async def shown():
        cards = await _cards(rig, room_id)
        return next(
            (card for card in cards if card["interaction_id"] != other_than), None
        )

    return await _until(shown)


async def _answer(rig, room_id, card, text):
    return await rig.answer_card(
        room_id,
        card["interaction_id"],
        [{"request_id": card["request_id"], "user_input": text}],
        card["client_request_id"],
    )


def _card_frames(done):
    """The turn's card rows in room order: requests and responses."""

    return [
        row["payload_public"]
        for row in done.rows
        if row["kind"] in ("hitl_request", "hitl_response")
        and row.get("run_id") == done.turn["turn_id"]
    ]


def _order(done) -> list[str]:
    kinds = []
    for row in done.rows:
        if row.get("run_id") != done.turn["turn_id"]:
            continue
        if row["kind"] == "run_event":
            kinds.append(row["payload_public"]["type"])
        else:
            kinds.append(row["kind"])
    return kinds


async def _asked(rig, room_id, request_id, count=1):
    """The turn, once ``count`` of its calls wait for the owner."""

    async def waiting():
        turn = await rig.turn(room_id, request_id)
        if not turn or not turn.get("session_id"):
            return None
        stored = await rig.find(
            "core_questions", {"session_id": turn["session_id"], "status": "pending"}
        )
        return turn if len(stored) == count else None

    return await _until(waiting)


async def test_two_rule_asks_in_one_batch_wait_in_the_inbox(rig):
    agent_id, agent = await rig.add_agent(reply="approved reply")
    rule_id = await _rule(rig, agent_id)
    room_id = await rig.create_room([agent_id])
    tag = marker("two_calls")
    try:
        request_id, _ack = await _send(rig, room_id, f"ask twice {tag}")
        turn = await _asked(rig, room_id, request_id, 2)
        assert await _cards(rig, room_id) == []
        first = await rig.waiting_question(turn["session_id"])
        response = await rig.decide(turn["session_id"], first["question_id"], "approve")
        assert response.status_code == 200, response.text
        second = await rig.waiting_question(turn["session_id"])
        assert second["question_id"] != first["question_id"]
        response = await rig.decide(turn["session_id"], second["question_id"], "refuse")
        assert response.status_code == 200, response.text
        done = await finished(rig, room_id, request_id, tag)
    finally:
        await rig.owner.delete(f"{rig.api_url}/rules/{rule_id}")

    (received,) = agent.received
    assert first["text"].endswith(received)
    assert done.turn["status"] == "completed"
    states = {call["step_id"]: call["step_state"] for call in done.turn["calls"]}
    assert states == {first["step_id"]: "completed", second["step_id"]: "rejected"}
    assert _card_frames(done) == []


async def test_a_rules_ask_that_expires_fails_its_call(rig):
    agent_id, agent = await rig.add_agent()
    rule_id = await _rule(rig, agent_id)
    room_id = await rig.create_room([agent_id])
    tag = marker("one_call")
    try:
        request_id, _ack = await _send(rig, room_id, f"ask {tag}")
        turn = await _asked(rig, room_id, request_id)
        question = await rig.waiting_question(turn["session_id"])
        await _expire(rig, turn["session_id"], question["question_id"])
        done = await finished(rig, room_id, request_id, tag)
    finally:
        await rig.owner.delete(f"{rig.api_url}/rules/{rule_id}")

    assert agent.received == []
    assert done.turn["status"] == "completed"
    (end,) = done.of_type("tool_execution_end")
    assert (end["outcome"], end["error_code"]) == ("failed", "question_expired")
    (result,) = tool_results(done.requests[1])
    assert result["is_error"] is True
    assert "The owner did not answer in time." in result["content"]


# -- the same question, asked again ---------------------------------------------------


async def test_a_question_asked_again_is_a_new_question(rig):
    """The agent asks X, then Y, then X again, with the same message id and text."""

    x = {"question": "Which city?", "message_id": "ask-x"}
    agent_id, agent = await rig.add_agent(
        asks=[x, {"question": "Which date?"}, dict(x)]
    )
    room_id = await rig.create_room([agent_id])
    tag = marker("surface_then_reply")
    request_id, _ack = await _send(rig, room_id, f"ask {tag}")
    first = await _card(rig, room_id)
    response = await _answer(rig, room_id, first, "Paris")
    assert response.status_code == 200, response.text
    again = await _card(rig, room_id, other_than=first["interaction_id"])
    assert again["prompt"] == first["prompt"] == "Which city?"
    response = await _answer(rig, room_id, again, "Lyon")
    assert response.status_code == 200, response.text
    done = await finished(rig, room_id, request_id, tag)

    assert agent.follow_ups == ["Paris", "reply 2", "Lyon"]
    assert done.turn["status"] == "completed"
    assert {call["step_state"] for call in done.turn["calls"]} == {"completed"}
    assert [(f.get("status"), f["interaction_id"]) for f in _card_frames(done)] == [
        (None, first["interaction_id"]),
        ("responded", first["interaction_id"]),
        (None, again["interaction_id"]),
        ("responded", again["interaction_id"]),
    ]
    assert await _cards(rig, room_id) == []
