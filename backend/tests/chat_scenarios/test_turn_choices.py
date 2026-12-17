"""The model's choices on an agent's question, end to end (B5 plan 6:
scenarios 2, 3, 5, 6, 8, 9, 10, 11, 12 (the Inbox cancel of a passed-on
question), 13 (a restart), 14 and 15).

The fake agent asks (``ScenarioAgent(asks=...)``); the scripted model
passes the question on, replies, drops it, or asks the person itself.
"""

from __future__ import annotations

import pytest

from chat.orchestrator.repository.mongo import CHAT_QUESTION_DECISIONS_COLLECTION
from common.a2a_constants import HYBRO_A2A_INTERACTION_METADATA_KEY
from common.utils.time import utcnow
from tests.chat_scenarios.checks import finished, marker, with_message
from tests.chat_scenarios.test_turn_questions import (
    _answer,
    _card,
    _card_frames,
    _cards,
    _order,
    _rule,
    _send,
    _until,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]


async def _decisions(done, decision):
    return [
        event
        for event in done.of_type("model_decision")
        if event.get("decision") == decision
    ]


# -- 2, 3, 15: pass on --------------------------------------------------------------


async def test_a_question_passed_on_is_answered_on_the_card(rig):
    agent_id, agent = await rig.add_agent(
        reply="Paris it is", asks=[{"question": "Which city?"}]
    )
    room_id = await rig.create_room([agent_id])
    tag = marker("surface")
    request_id, _ack = await _send(rig, room_id, f"ask {tag}")
    card = await _card(rig, room_id)
    assert card["prompt"] == "Which city?"
    assert card["interaction_version"] == 1

    response = await _answer(rig, room_id, card, "Paris")
    assert response.status_code == 200, response.text
    done = await finished(rig, room_id, request_id, tag)

    assert agent.follow_ups == ["Paris"]
    assert done.turn["status"] == "completed"
    assert done.snapshot["turns"][-1]["state"] == "completed"
    assert [q["status"] for q in done.turn["questions"]] == ["answered"]
    _request, response_frame = _card_frames(done)
    assert response_frame["status"] == "responded"
    assert response_frame["answer_text"] == "Paris"
    assert await _decisions(done, "forwarded_to_user")
    order = _order(done)
    assert order.index("hitl_response") < order.index("run_resumed")
    assert order.index("run_resumed") < order.index("run_settled")
    # The call, the pass-on (its surface entry), both ended before turn_end.
    assert len(done.of_type("tool_execution_end")) == 2
    assert await _cards(rig, room_id) == []


async def test_a_passed_on_question_answered_in_the_inbox_shows_no_text(rig):
    agent_id, agent = await rig.add_agent(
        reply="Paris it is", asks=[{"question": "Which city?"}]
    )
    room_id = await rig.create_room([agent_id])
    tag = marker("surface")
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
            "answers": [{"request_id": pending["request_id"], "user_input": "Rome"}],
            "client_request_id": pending["client_request_id"],
        },
    )
    assert response.status_code == 200, response.text
    done = await finished(rig, room_id, request_id, tag)

    assert agent.follow_ups == ["Rome"]
    assert done.turn["status"] == "completed"
    _request, response_frame = _card_frames(done)
    assert response_frame["status"] == "responded"
    # The owner answered elsewhere: the card shows no text (4.6).
    assert not response_frame.get("answer_text")


async def test_a_follow_up_after_a_card_answer_is_presented_to_the_model(rig):
    agent_id, agent = await rig.add_agent(
        asks=[{"question": "Which city?"}, {"question": "Which district?"}]
    )
    room_id = await rig.create_room([agent_id])
    tag = marker("surface")
    request_id, _ack = await _send(rig, room_id, f"ask {tag}")
    card = await _card(rig, room_id)
    response = await _answer(rig, room_id, card, "Paris")
    assert response.status_code == 200, response.text
    done = await finished(rig, room_id, request_id, tag)

    # The follow-up reached the model, which answered and so dropped it.
    assert len(done.requests) == 3
    assert len(await _decisions(done, "interaction_received")) == 2
    assert done.turn["status"] == "completed"
    assert done.turn["calls"][0]["result"]["error_code"] == "interaction_abandoned"


@pytest.mark.parametrize(
    ("question", "phase"),
    [("first", "calls"), ("second", "calls"), ("second", "observations")],
)
async def test_a_question_survives_a_recovery_pass_inside_its_park(
    rig, question, phase
):
    """#350: another pass meets the call while it moves to the question. A first
    question's observations pass is left out: it is returned to the Run by the
    pass that asked, so that pass has nothing to lose."""

    agent_id, _agent = await rig.add_agent(
        asks=[{"question": "Which city?"}, {"question": "Which district?"}]
    )
    room_id = await rig.create_room([agent_id])
    tag = marker("surface")
    try:
        if question == "first":
            rig.arm("park", phase)
        request_id, _ack = await _send(rig, room_id, f"ask {tag}")
        card = await _card(rig, room_id)
        if question == "second":
            rig.arm("park", phase)
        response = await _answer(rig, room_id, card, "Paris")
        assert response.status_code == 200, response.text
        done = await finished(rig, room_id, request_id, tag)
        assert not rig.armed("park", phase)
    finally:
        rig.disarm("park")

    assert len(await _decisions(done, "interaction_received")) == 2
    assert done.turn["status"] == "completed"


@pytest.mark.parametrize("write", ["suspend-tool-batch:", "public-tool-suspended:"])
async def test_a_first_question_is_shown_when_the_inbox_delivers_it_too(rig, write):
    """The inbox delivers the question while the pass that got it still holds
    the Run. The card must not wait for the Run's deadline."""

    agent_id, agent = await rig.add_agent(
        reply="Paris it is", asks=[{"question": "Which city?"}]
    )
    room_id = await rig.create_room([agent_id])
    tag = marker("surface")
    try:
        rig.arm("suspended", "write", content=write)
        request_id, _ack = await _send(rig, room_id, f"ask {tag}")
        card = await _card(rig, room_id)
        assert not rig.armed("suspended", "write")
    finally:
        rig.disarm("suspended")
    response = await _answer(rig, room_id, card, "Paris")
    assert response.status_code == 200, response.text
    done = await finished(rig, room_id, request_id, tag)

    assert agent.follow_ups == ["Paris"]
    assert done.turn["status"] == "completed"
    assert len(await _decisions(done, "interaction_received")) == 1


# -- 5: reply -----------------------------------------------------------------------


async def test_replies_to_an_agent_stop_at_the_cores_and_the_hosts_limits(rig):
    agent_id, agent = await rig.add_agent(
        reply="finally",
        # The same question each round: the core takes two replies to it.
        asks=[{"question": "Which city?"} for _ in range(8)],
    )
    room_id = await rig.create_room([agent_id])
    tag = marker("reply")
    request_id, _ack = await _send(rig, room_id, f"ask {tag}")
    done = await finished(rig, room_id, request_id, tag)

    assert done.turn["status"] == "completed"
    # Each re-ask is a new question to the core (its own fingerprint), so
    # the core's two replies per question never refuse here (that is
    # unit-tested); four joins in a row reach the agent and the fifth is
    # refused by the host.
    assert agent.follow_ups == ["reply 1", "reply 2", "reply 3", "reply 4"]
    (refused,) = await _decisions(done, "no_progress")
    assert refused["reason"] == "auto_reply_limit_reached"
    joins = [call for call in done.turn["calls"] if call.get("join_of")]
    assert len(joins) == 4
    assert all(call["send_body"] is None for call in joins)
    assert all(call["reply_id"].endswith(":reply") for call in joins)


# -- 8: a rule's ask with a passed-on question --------------------------------------


async def test_a_rules_ask_and_a_passed_on_question_show_one_card_at_a_time(rig):
    asking_id, _asking = await rig.add_agent(
        name="Asking", reply="Paris it is", asks=[{"question": "Which city?"}]
    )
    ruled_id, ruled = await rig.add_agent(name="Ruled", reply="sent")
    rule_id = await _rule(rig, ruled_id)
    room_id = await rig.create_room([asking_id, ruled_id])
    tag = marker("call_each")
    try:
        request_id, _ack = await _send(rig, room_id, f"both {tag}")
        first = await _card(rig, room_id)
        assert len(await _cards(rig, room_id)) == 1
        response = await _answer(rig, room_id, first, "Approve")
        assert response.status_code == 200, response.text
        done = await finished(rig, room_id, request_id, tag)
    finally:
        await rig.owner.delete(f"{rig.api_url}/rules/{rule_id}")

    assert len(ruled.received) == 1
    assert done.turn["status"] == "completed"
    frames = _card_frames(done)
    shown = [frame["interaction_id"] for frame in frames if "status" not in frame]
    assert len(shown) == len(set(shown))


# -- 9, 10, 11: request_user_input ---------------------------------------------------


async def test_request_user_input_while_a_question_is_presented_is_refused(rig):
    agent_id, _agent = await rig.add_agent(asks=[{"question": "Which city?"}])
    room_id = await rig.create_room([agent_id])
    tag = marker("ask_while_presented")
    request_id, _ack = await _send(rig, room_id, f"ask {tag}")
    done = await finished(rig, room_id, request_id, tag)

    assert done.turn["status"] == "completed"
    assert done.turn["questions"] == []
    # The refusal went back to the model, which answered; the answer
    # dropped the presented question.
    assert len(done.requests) == 3
    (call,) = done.turn["calls"]
    assert call["result"]["error_code"] == "interaction_abandoned"


async def test_request_user_input_is_answered_on_its_card(rig):
    agent_id, _agent = await rig.add_agent()
    room_id = await rig.create_room([agent_id])
    tag = marker("ask_user")
    request_id, _ack = await _send(rig, room_id, f"ask {tag}")
    card = await _card(rig, room_id)
    assert card["choices"] == ["Paris", "Rome"]
    response = await _answer(rig, room_id, card, "Rome")
    assert response.status_code == 200, response.text
    replay = await _answer(rig, room_id, card, "Paris")
    assert replay.status_code == 409, replay.text
    done = await finished(rig, room_id, request_id, tag)

    assert done.turn["status"] == "completed"
    assert [q["status"] for q in done.turn["questions"]] == ["answered"]
    _request, response_frame = _card_frames(done)
    assert response_frame["status"] == "responded"
    order = _order(done)
    assert order.index("hitl_response") < order.index("run_resumed")
    assert order.index("run_resumed") < order.index("run_settled")


async def test_request_user_input_canceled_cancels_the_turn(rig):
    agent_id, _agent = await rig.add_agent()
    room_id = await rig.create_room([agent_id])
    tag = marker("ask_user")
    request_id, _ack = await _send(rig, room_id, f"ask {tag}")
    card = await _card(rig, room_id)
    response = await rig.cancel_card(
        room_id, card["interaction_id"], card["interaction_version"]
    )
    assert response.status_code == 200, response.text
    done = await finished(rig, room_id, request_id, tag)

    assert done.turn["status"] == "canceled"
    _request, response_frame = _card_frames(done)
    assert response_frame["status"] == "canceled"
    order = _order(done)
    assert order.index("hitl_response") < order.index("run_settled")
    assert "run_resumed" not in order


async def test_request_user_input_expired_fails_the_turn(rig):
    agent_id, _agent = await rig.add_agent()
    room_id = await rig.create_room([agent_id])
    tag = marker("ask_user")
    request_id, _ack = await _send(rig, room_id, f"ask {tag}")
    card = await _card(rig, room_id)
    response = await rig.owner.post(
        f"{rig.api_url}/test/chat/rooms/{room_id}/questions/"
        f"{card['interaction_id']}/expire-ask"
    )
    assert response.status_code == 200, response.text
    done = await finished(rig, room_id, request_id, tag)

    assert done.turn["status"] == "failed"
    assert done.turn["reason"] == "Human input deadline expired"
    _request, response_frame = _card_frames(done)
    assert response_frame["status"] == "expired"


async def test_request_user_input_shows_before_a_rules_ask_of_its_batch(rig):
    agent_id, agent = await rig.add_agent(reply="sent")
    rule_id = await _rule(rig, agent_id)
    room_id = await rig.create_room([agent_id])
    tag = marker("ask_and_call")
    try:
        request_id, _ack = await _send(rig, room_id, f"ask {tag}")
        first = await _card(rig, room_id)
        assert first["prompt_type"] != "approval"

        async def queued():
            turn = await rig.turn(room_id, request_id)
            cards = (turn or {}).get("questions") or []
            return len(cards) == 2 and cards

        cards = await _until(queued)
        assert [card["status"] for card in cards] == ["shown", "queued"]
        response = await _answer(rig, room_id, first, "Paris")
        assert response.status_code == 200, response.text
        second = await _card(rig, room_id, other_than=first["interaction_id"])
        assert second["prompt_type"] == "approval"
        response = await _answer(rig, room_id, second, "Approve")
        assert response.status_code == 200, response.text
        done = await finished(rig, room_id, request_id, tag)
    finally:
        await rig.owner.delete(f"{rig.api_url}/rules/{rule_id}")

    assert agent.received == [with_message("first task", f"ask {tag}")]
    assert done.turn["status"] == "completed"


# -- 14: drop -----------------------------------------------------------------------


async def test_a_final_answer_with_a_held_question_cancels_its_step(rig):
    agent_id, _agent = await rig.add_agent(asks=[{"question": "Which city?"}])
    room_id = await rig.create_room([agent_id])
    tag = marker("one_call")
    request_id, _ack = await _send(rig, room_id, f"ask {tag}")
    done = await finished(rig, room_id, request_id, tag)

    assert done.turn["status"] == "completed"
    assert len(done.of_type("tool_execution_end")) == 1
    (call,) = done.turn["calls"]
    assert call["step_state"] == "canceled"
    assert call["result"]["error_code"] == "interaction_abandoned"
    assert len(await _decisions(done, "interaction_received")) == 1


# -- 6 and 12: a sign-in on the card; a passed-on question that ends in the Inbox --


async def _inbox(rig, room_id, request_id):
    turn = await rig.turn(room_id, request_id)
    response = await rig.owner.get(
        f"{rig.api_url}/sessions/{turn['session_id']}/record"
    )
    hitl = f"{rig.api_url}/rooms/{response.json()['conversation_id']}/hitl"
    response = await rig.owner.get(f"{hitl}/pending")
    (pending,) = response.json()["requests"]
    return hitl, pending


async def test_an_inbox_cancel_of_a_passed_on_question_cancels_the_turn(rig):
    agent_id, _agent = await rig.add_agent(asks=[{"question": "Which city?"}])
    room_id = await rig.create_room([agent_id])
    tag = marker("surface")
    request_id, _ack = await _send(rig, room_id, f"ask {tag}")
    card = await _card(rig, room_id)
    hitl, pending = await _inbox(rig, room_id, request_id)
    assert pending["interaction_id"] == card["interaction_id"]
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

    assert done.turn["status"] == "canceled"
    _request, response_frame = _card_frames(done)
    assert response_frame["status"] == "canceled"
    order = _order(done)
    assert order.index("hitl_response") < order.index("run_settled")
    assert "run_resumed" not in order


async def test_a_sign_in_passed_on_cannot_be_answered_on_the_card(rig):
    spec = {
        "schema_version": 1,
        "interaction_id": "sign-in-1",
        "questions": [
            {
                "question_id": "auth",
                "interaction_kind": "auth_challenge",
                "prompt": "Sign in to continue.",
                "answer_kind": "authorization_result",
            }
        ],
    }
    agent_id, _agent = await rig.add_agent(
        asks=[
            {
                "question": "Sign in to continue.",
                "sign_in": True,
                "metadata": {HYBRO_A2A_INTERACTION_METADATA_KEY: spec},
            }
        ]
    )
    room_id = await rig.create_room([agent_id])
    tag = marker("surface")
    request_id, _ack = await _send(rig, room_id, f"ask {tag}")
    card = await _card(rig, room_id)
    assert card["prompt_type"] == "authentication"
    response = await _answer(rig, room_id, card, "done")
    assert response.status_code == 409, response.text
    response = await rig.cancel_card(
        room_id, card["interaction_id"], card["interaction_version"]
    )
    assert response.status_code == 200, response.text
    done = await finished(rig, room_id, request_id, tag)

    assert done.turn["status"] == "canceled"
    _request, response_frame = _card_frames(done)
    assert response_frame["status"] == "canceled"


# -- 13: a restart -------------------------------------------------------------------


async def _answered_after_restart(rig, room_id, card, text):
    """The card's answer once the recovered turn takes it: until then the
    port finds no task (or a task not yet waiting) and refuses."""

    async def answered():
        response = await _answer(rig, room_id, card, text)
        return response if response.status_code == 200 else None

    return await _until(answered, seconds=60.0)


async def test_a_restart_with_a_card_shown_keeps_it_and_takes_its_answer(rig):
    agent_id, _agent = await rig.add_agent()
    room_id = await rig.create_room([agent_id])
    tag = marker("ask_user")
    request_id, _ack = await _send(rig, room_id, f"ask {tag}")
    card = await _card(rig, room_id)

    await rig.restart(kill=True)
    shown = await _card(rig, room_id)
    assert shown["interaction_id"] == card["interaction_id"]
    await _answered_after_restart(rig, room_id, card, "Paris")
    done = await finished(rig, room_id, request_id, tag)

    assert done.turn["status"] == "completed"
    assert [q["status"] for q in done.turn["questions"]] == ["answered"]
    request_frame, response_frame = _card_frames(done)
    assert request_frame["interaction_id"] == card["interaction_id"]
    assert response_frame["status"] == "responded"


async def test_a_restart_with_a_decision_stored_applies_it(rig):
    agent_id, _agent = await rig.add_agent()
    room_id = await rig.create_room([agent_id])
    tag = marker("ask_user")
    request_id, _ack = await _send(rig, room_id, f"ask {tag}")
    card = await _card(rig, room_id)
    turn = await rig.turn(room_id, request_id)

    async def decide():
        await rig.insert(
            CHAT_QUESTION_DECISIONS_COLLECTION,
            {
                "interaction_id": card["interaction_id"],
                "room_id": room_id,
                "turn_id": turn["turn_id"],
                "kind": "answer",
                "answers": {card["request_id"]: "Rome"},
                "digest": None,
                "created_at": utcnow(),
            },
        )

    await rig.restart(kill=True, while_down=decide)
    done = await finished(rig, room_id, request_id, tag)

    assert done.turn["status"] == "completed"
    assert [q["status"] for q in done.turn["questions"]] == ["answered"]
    _request, response_frame = _card_frames(done)
    assert response_frame["status"] == "responded"
