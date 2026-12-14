"""Agent questions on a chat turn, end to end (B5).

The fake agent asks (``ScenarioAgent(asks=...)``); the Step is read as the
bundled orchestrator's client reads it, through the rig's test route.
"""

from __future__ import annotations

import asyncio
import secrets
import time

import pytest

from tests.chat_scenarios.checks import marker, with_message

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


# -- the rule's ask on a card (plan 6: scenarios 1, 3, 4, 7, 12) ---------------------


async def _rule(rig, agent_id):
    response = await rig.owner.post(
        f"{rig.api_url}/rules", json={"agent_id": agent_id, "answer": "ask"}
    )
    assert response.status_code == 201, response.text
    return response.json()["rule_id"]


async def _cards(rig, room_id):
    response = await rig.owner.get(f"{rig.api_url}/test/chat/rooms/{room_id}/questions")
    response.raise_for_status()
    return response.json()["requests"]


async def _card(rig, room_id, *, other_than=None):
    async def shown():
        cards = await _cards(rig, room_id)
        return next(
            (card for card in cards if card["interaction_id"] != other_than), None
        )

    return await _until(shown)


async def _answer(rig, room_id, card, text):
    return await rig.owner.post(
        f"{rig.api_url}/test/chat/rooms/{room_id}/questions/answer",
        json={
            "interaction_id": card["interaction_id"],
            "answers": [{"request_id": card["request_id"], "user_input": text}],
            "client_request_id": card["client_request_id"],
        },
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


@pytest.mark.parametrize(
    ("text", "outcome"), [("Approve", "sent"), ("Reject", "refused")]
)
async def test_a_rules_ask_is_answered_on_the_card(rig, text, outcome):
    from tests.chat_scenarios.checks import finished

    agent_id, agent = await rig.add_agent(reply="approved reply")
    rule_id = await _rule(rig, agent_id)
    room_id = await rig.create_room([agent_id])
    tag = marker("one_call")
    try:
        request_id, _ack = await _send(rig, room_id, f"ask {tag}")
        card = await _card(rig, room_id)
        assert card["prompt_type"] == "approval"
        assert card["choices"] == ["Approve", "Reject"]
        assert card["source"] == "supervisor"
        assert card["interaction_version"] == 1
        response = await _answer(rig, room_id, card, text)
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "accepted"
        done = await finished(rig, room_id, request_id, tag)
    finally:
        await rig.owner.delete(f"{rig.api_url}/rules/{rule_id}")

    assert done.turn["status"] == "completed"
    assert done.snapshot["turns"][-1]["state"] == "completed"
    request_frame, response_frame = _card_frames(done)
    assert request_frame["prompt_type"] == "approval"
    assert response_frame["status"] == "responded"
    assert response_frame["answer_text"] == text
    order = _order(done)
    assert order.index("hitl_request") < order.index("run_waiting_input")
    assert order.index("hitl_response") < order.index("run_resumed")
    assert order.index("run_resumed") < order.index("run_settled")
    if outcome == "sent":
        assert agent.received == [with_message("first task", f"ask {tag}")]
        assert done.turn["calls"][0]["step_state"] == "completed"
    else:
        assert agent.received == []
        (end,) = done.of_type("tool_execution_end")
        # execution/orchestrator/run_state.py's AGENT_CALL_REFUSED (D25).
        assert end["error_code"] == "agent_call_refused"
    assert await _cards(rig, room_id) == []


async def test_a_rules_ask_answered_in_the_inbox_first_shows_its_decision(rig):
    from tests.chat_scenarios.checks import finished

    agent_id, agent = await rig.add_agent(reply="approved reply")
    rule_id = await _rule(rig, agent_id)
    room_id = await rig.create_room([agent_id])
    tag = marker("one_call")
    try:
        request_id, _ack = await _send(rig, room_id, f"ask {tag}")
        card = await _card(rig, room_id)
        turn = await rig.turn(room_id, request_id)
        response = await rig.owner.get(
            f"{rig.api_url}/sessions/{turn['session_id']}/record"
        )
        hitl = f"{rig.api_url}/rooms/{response.json()['conversation_id']}/hitl"
        response = await rig.owner.get(f"{hitl}/pending")
        (pending,) = response.json()["requests"]
        assert pending["interaction_id"] == card["interaction_id"]
        response = await rig.owner.post(
            f"{hitl}/respond-batch",
            json={
                "interaction_id": pending["interaction_id"],
                "answers": [
                    {"request_id": pending["request_id"], "user_input": "Approve"}
                ],
                "client_request_id": pending["client_request_id"],
            },
        )
        assert response.status_code == 200, response.text
        done = await finished(rig, room_id, request_id, tag)
        # The card's own answer after the Inbox's is no longer pending.
        late = await _answer(rig, room_id, card, "Reject")
        assert late.status_code == 409, late.text
    finally:
        await rig.owner.delete(f"{rig.api_url}/rules/{rule_id}")

    assert agent.received == [with_message("first task", f"ask {tag}")]
    assert done.turn["status"] == "completed"
    _request, response_frame = _card_frames(done)
    assert response_frame["status"] == "responded"
    # A rule's ask shows its decision, as the Inbox gave it (4.6).
    assert response_frame["answer_text"] == "Approve"
    order = _order(done)
    assert order.index("run_resumed") < order.index("run_settled")


async def test_a_card_canceled_cancels_the_turn(rig):
    from tests.chat_scenarios.checks import finished

    agent_id, agent = await rig.add_agent()
    rule_id = await _rule(rig, agent_id)
    room_id = await rig.create_room([agent_id])
    tag = marker("one_call")
    try:
        request_id, _ack = await _send(rig, room_id, f"ask {tag}")
        card = await _card(rig, room_id)
        cancel = (
            f"{rig.api_url}/test/chat/rooms/{room_id}/questions/"
            f"{card['interaction_id']}/cancel"
        )
        stale = await rig.owner.post(cancel, json={"expected_interaction_version": 9})
        assert stale.status_code == 409, stale.text
        response = await rig.owner.post(
            cancel, json={"expected_interaction_version": card["interaction_version"]}
        )
        assert response.status_code == 200, response.text
        assert response.json() == {
            "status": "canceled",
            "interaction_id": card["interaction_id"],
            "interaction_version": card["interaction_version"] + 1,
        }
        done = await finished(rig, room_id, request_id, tag)
    finally:
        await rig.owner.delete(f"{rig.api_url}/rules/{rule_id}")

    assert agent.received == []
    assert done.turn["status"] == "canceled"
    assert done.snapshot["turns"][-1]["state"] == "canceled"
    _request, response_frame = _card_frames(done)
    assert response_frame["status"] == "canceled"
    order = _order(done)
    assert order.index("hitl_response") < order.index("run_settled")
    assert "run_resumed" not in order


async def test_two_rule_asks_in_one_batch_show_one_card_at_a_time(rig):
    from tests.chat_scenarios.checks import finished

    agent_id, agent = await rig.add_agent(reply="approved reply")
    rule_id = await _rule(rig, agent_id)
    room_id = await rig.create_room([agent_id])
    tag = marker("two_calls")
    try:
        request_id, _ack = await _send(rig, room_id, f"ask twice {tag}")
        first = await _card(rig, room_id)

        async def both_asked():
            turn = await rig.turn(room_id, request_id)
            questions = (turn or {}).get("questions") or []
            return len(questions) == 2 and questions

        questions = await _until(both_asked)
        assert sorted(q["status"] for q in questions) == ["queued", "shown"]
        assert len(await _cards(rig, room_id)) == 1
        response = await _answer(rig, room_id, first, "Approve")
        assert response.status_code == 200, response.text
        second = await _card(rig, room_id, other_than=first["interaction_id"])
        response = await _answer(rig, room_id, second, "Approve")
        assert response.status_code == 200, response.text
        done = await finished(rig, room_id, request_id, tag)
    finally:
        await rig.owner.delete(f"{rig.api_url}/rules/{rule_id}")

    assert sorted(agent.received) == [
        with_message("task 0", f"ask twice {tag}"),
        with_message("task 1", f"ask twice {tag}"),
    ]
    assert done.turn["status"] == "completed"
    frames = _card_frames(done)
    assert [(f.get("status"), f["interaction_id"]) for f in frames] == [
        (None, first["interaction_id"]),
        ("responded", first["interaction_id"]),
        (None, second["interaction_id"]),
        ("responded", second["interaction_id"]),
    ]


async def test_a_rules_ask_that_expires_fails_the_turn(rig):
    from tests.chat_scenarios.checks import finished

    agent_id, agent = await rig.add_agent()
    rule_id = await _rule(rig, agent_id)
    room_id = await rig.create_room([agent_id])
    tag = marker("one_call")
    try:
        request_id, _ack = await _send(rig, room_id, f"ask {tag}")
        card = await _card(rig, room_id)
        response = await rig.owner.post(
            f"{rig.api_url}/test/chat/questions/{card['interaction_id']}/expire"
        )
        assert response.status_code == 200, response.text
        done = await finished(rig, room_id, request_id, tag)
    finally:
        await rig.owner.delete(f"{rig.api_url}/rules/{rule_id}")

    assert agent.received == []
    assert done.turn["status"] == "failed"
    # chat/orchestrator/questions.py's EXPIRED_REASON.
    assert done.turn["reason"] == "Human input deadline expired"
    _request, response_frame = _card_frames(done)
    assert response_frame["status"] == "expired"
    order = _order(done)
    assert order.index("hitl_response") < order.index("run_settled")


async def test_an_inbox_cancel_of_a_shown_rules_ask_is_a_reject(rig):
    from tests.chat_scenarios.checks import finished

    agent_id, agent = await rig.add_agent()
    rule_id = await _rule(rig, agent_id)
    room_id = await rig.create_room([agent_id])
    tag = marker("one_call")
    try:
        request_id, _ack = await _send(rig, room_id, f"ask {tag}")
        card = await _card(rig, room_id)
        turn = await rig.turn(room_id, request_id)
        response = await rig.owner.get(
            f"{rig.api_url}/sessions/{turn['session_id']}/record"
        )
        hitl = f"{rig.api_url}/rooms/{response.json()['conversation_id']}/hitl"
        response = await rig.owner.get(f"{hitl}/pending")
        (pending,) = response.json()["requests"]
        response = await rig.owner.post(
            f"{hitl}/interactions/{pending['interaction_id']}/cancel",
            json={
                "interaction_id": pending["interaction_id"],
                "expected_interaction_version": pending["interaction_version"],
                "client_request_id": pending["client_request_id"],
            },
        )
        assert response.status_code == 200, response.text
        done = await finished(rig, room_id, request_id, tag)
    finally:
        await rig.owner.delete(f"{rig.api_url}/rules/{rule_id}")

    assert card["interaction_id"] == pending["interaction_id"]
    assert agent.received == []
    # Q12 (a): the owner's cancel of a rule's ask is a Reject; the turn goes on.
    assert done.turn["status"] == "completed"
    (end,) = done.of_type("tool_execution_end")
    assert end["error_code"] == "agent_call_refused"
    _request, response_frame = _card_frames(done)
    assert response_frame["status"] == "responded"
    assert response_frame["answer_text"] == "Reject"
    order = _order(done)
    assert order.index("run_resumed") < order.index("run_settled")


# -- #332: a re-ask of an answered question ------------------------------------------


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
