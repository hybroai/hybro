"""Agent questions on a chat turn, end to end (B5).

The fake agent asks (``ScenarioAgent(asks=...)``); the Step is read as the
bundled orchestrator's client reads it, through the rig's test route.
"""

from __future__ import annotations

import asyncio
import secrets
import time

import pytest

from tests.chat_scenarios.checks import NEEDS_QUESTIONS, marker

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


@NEEDS_QUESTIONS
async def test_a_held_question_never_expires(rig):
    """Characterization (plan 4.9): a question held for the orchestrator's
    client has no HITL interaction until it is published, so the HITL
    reconciler's expiry never reaches it and its Step stays held. Only a
    published question (passed on, or a rule's ask) can expire."""

    agent_id, agent = await rig.add_agent(asks=[{"question": "Which city?"}])
    room_id = await rig.create_room([agent_id])
    # The model's turn after the question is held: the question stays held.
    tag = marker("held_call")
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
            f"{rig.api_url}/test/chat/sessions/{turn['session_id']}/questions/"
            f"{state['question_id']}/expire"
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
    from tests.chat_scenarios.checks import finished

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
    from tests.chat_scenarios.checks import finished, tool_results

    agent_id, agent = await rig.add_agent()
    rule_id = await _rule(rig, agent_id)
    room_id = await rig.create_room([agent_id])
    tag = marker("one_call")
    try:
        request_id, _ack = await _send(rig, room_id, f"ask {tag}")
        turn = await _asked(rig, room_id, request_id)
        question = await rig.waiting_question(turn["session_id"])
        response = await rig.owner.post(
            f"{rig.api_url}/test/chat/sessions/{turn['session_id']}/questions/"
            f"{question['question_id']}/expire"
        )
        assert response.status_code == 200, response.text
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


# -- #332: a re-ask of an answered question ------------------------------------------


@NEEDS_QUESTIONS
async def test_a_re_ask_of_an_answered_question_ends_the_turn_s_step(rig):
    """The agent asks X, then Y, then X again (the same message id and text,
    so the same interaction and fingerprint). X was moved past when Y came:
    the Step fails ``agent_question_repeated`` and the turn goes on."""
    from tests.chat_scenarios.checks import finished, tool_results

    x = {"question": "Which city?", "message_id": "ask-x"}
    agent_id, agent = await rig.add_agent(
        asks=[x, {"question": "Which date?"}, dict(x)]
    )
    room_id = await rig.create_room([agent_id])
    tag = marker("surface_then_reply")
    request_id, _ack = await _send(rig, room_id, f"ask {tag}")
    card = await _card(rig, room_id)
    assert card["prompt"] == "Which city?"
    response = await _answer(rig, room_id, card, "Paris")
    assert response.status_code == 200, response.text
    # One worker interval plus the turn: the rig's turn bound.
    done = await finished(rig, room_id, request_id, tag)

    # The card's answer and the reply to Y; nothing after the re-ask.
    assert agent.follow_ups == ["Paris", "reply 2"]
    assert done.turn["status"] == "completed"
    # The call and its join (the reply to Y) read the one ended Step.
    call, join = done.turn["calls"]
    assert join["join_of"] == call["call_id"]
    for row in (call, join):
        assert row["step_state"] == "failed"
        assert row["result"]["error_code"] == "agent_question_repeated"
    # The model's last request ends with the failed reply's row.
    result = tool_results(done.requests[-1])[-1]
    assert result["is_error"] is True
    assert "asked again a question" in result["content"]
    # No second card: X's request and its answer only.
    frames = _card_frames(done)
    assert [(f.get("status"), f["interaction_id"]) for f in frames] == [
        (None, card["interaction_id"]),
        ("responded", card["interaction_id"]),
    ]
    assert await _cards(rig, room_id) == []
