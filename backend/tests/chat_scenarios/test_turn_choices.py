"""The choices on an agent's question, end to end.

The fake agent asks (``ScenarioAgent(asks=...)``); the scripted model shows
the question to the person, replies, drops it, or asks the person itself. A
permission and a sign-in go to the person at once.
"""

from __future__ import annotations

import asyncio
import contextlib

import httpx
import pytest

from chat.orchestrator.repository.mongo import CHAT_QUESTION_DECISIONS_COLLECTION
from common.a2a_constants import HYBRO_A2A_INTERACTION_METADATA_KEY
from common.utils.time import utcnow
from tests.chat_scenarios.checks import (
    finished,
    marker,
    with_message,
)
from tests.chat_scenarios.test_turn_questions import (
    _answer,
    _asked,
    _card,
    _card_frames,
    _cards,
    _order,
    _rule,
    _send,
    _until,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio(loop_scope="module"),
]


def _spec(*questions):
    """Hybro's interaction spec, as an agent sends it."""

    return {
        HYBRO_A2A_INTERACTION_METADATA_KEY: {
            "schema_version": 1,
            "interaction_id": "i-1",
            "questions": list(questions),
        }
    }


CITY = {
    "question_id": "city",
    "interaction_kind": "questionnaire",
    "prompt": "Which city?",
    "answer_kind": "single_choice",
    "choices": [{"value": "Paris"}, {"value": "Rome"}],
}
DELETE = {
    "question": "Delete the branch?",
    "metadata": _spec(
        {
            "question_id": "delete",
            "interaction_kind": "policy_decision",
            "prompt": "Delete the branch?",
            "answer_kind": "policy_decision",
        }
    ),
}


SIGN_IN = {
    "question": "Sign in to continue.",
    "sign_in": True,
    "metadata": _spec(
        {
            "question_id": "auth",
            "interaction_kind": "auth_challenge",
            "prompt": "Sign in to continue.",
            "answer_kind": "authorization_result",
        }
    ),
}


async def _told_to_cancel(agent):
    async def told():
        return agent.cancels

    assert len(await _until(told)) == 1


async def _decisions(done, decision):
    return [
        event
        for event in done.of_type("model_decision")
        if event.get("decision") == decision
    ]


# -- a question shown to the person ---------------------------------------------------


@pytest.mark.parametrize(
    ("ask", "sent"),
    [
        ({"question": "Which city?"}, "Paris"),
        ({"question": "Where to?", "metadata": _spec(CITY)}, "city: Paris"),
    ],
    ids=["text", "items"],
)
async def test_a_surfaced_question_is_answered_on_the_card(rig, ask, sent):
    agent_id, agent = await rig.add_agent(reply="Paris it is", asks=[ask])
    room_id = await rig.create_room([agent_id])
    tag = marker("surface")
    request_id, _ack = await _send(rig, room_id, f"ask {tag}")
    card = await _card(rig, room_id)
    assert card["prompt"] == "Which city?"
    assert card["interaction_version"] == 1

    response = await _answer(rig, room_id, card, "Paris")
    assert response.status_code == 200, response.text
    done = await finished(rig, room_id, request_id, tag)

    assert agent.follow_ups == [sent]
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
    # The call and its surface entry both ended before turn_end.
    assert len(done.of_type("tool_execution_end")) == 2
    assert await _cards(rig, room_id) == []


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


@pytest.mark.parametrize("restarts", [False, True], ids=["runs", "restarts"])
@pytest.mark.parametrize(
    ("second", "choice", "sent"),
    [
        (DELETE, "Approve", "delete: approve"),
        (SIGN_IN, "Authentication complete", "Authentication complete"),
    ],
    ids=["permission", "sign_in"],
)
async def test_a_card_after_a_surfaced_ones_answer_waits_for_the_step(
    rig, second, choice, sent, restarts
):
    """The person answers both cards; the model is asked again only with what
    the Step ended with, however long the agent works on the second answer."""
    gate = asyncio.Event()
    gate.set()
    agent_id, agent = await rig.add_agent(
        reply="all done",
        asks=[{"question": "Which city?"}, second],
        follow_up_gate=gate,
    )
    room_id = await rig.create_room([agent_id])
    tag = marker("surface")
    request_id, _ack = await _send(rig, room_id, f"ask {tag}")
    first_card = await _card(rig, room_id)
    response = await _answer(rig, room_id, first_card, "Paris")
    assert response.status_code == 200, response.text
    card = await _card(rig, room_id, other_than=first_card["interaction_id"])
    assert card["prompt"] == second["question"]
    if restarts:
        await rig.restart(kill=True)
    gate.clear()
    await _answered_after_restart(rig, room_id, card, choice)

    async def told():
        return len(agent.follow_ups) == 2

    await _until(told)
    # Time for a turn that no longer waits to ask the model.
    await asyncio.sleep(1)
    assert len(rig.model_requests(tag)) == 2
    gate.set()
    done = await finished(rig, room_id, request_id, tag)

    assert agent.follow_ups == ["Paris", sent]
    assert agent.cancels == []
    assert done.turn["status"] == "completed"
    assert [q["status"] for q in done.turn["questions"]] == ["answered", "answered"]
    (call,) = done.turn["calls"]
    assert call["step_state"] == "completed"
    assert len(done.requests) == 3
    assert "all done" in repr(done.requests[-1])
    # The call and its surface entry both ended with the Step.
    assert len(done.of_type("tool_execution_end")) == 2


# -- 5: reply -----------------------------------------------------------------------


async def test_replies_to_an_agent_stop_at_the_hosts_limit(rig):
    agent_id, agent = await rig.add_agent(
        reply="finally",
        asks=[{"question": "Which city?"} for _ in range(8)],
    )
    room_id = await rig.create_room([agent_id])
    tag = marker("reply")
    request_id, _ack = await _send(rig, room_id, f"ask {tag}")
    done = await finished(rig, room_id, request_id, tag)

    assert done.turn["status"] == "completed"
    # Four replies in a row reach the agent, without the label the model
    # copied; the fifth is refused.
    assert agent.follow_ups == ["reply 1", "reply 2", "reply 3", "reply 4"]
    (refused,) = await _decisions(done, "no_progress")
    assert refused["reason"] == "auto_reply_limit_reached"
    joins = [call for call in done.turn["calls"] if call.get("join_of")]
    assert len(joins) == 4
    assert all(call["send_body"] is None for call in joins)


# -- an agent's card and a rule's ask --------------------------------------------------


@pytest.mark.parametrize("first", ["card", "inbox"])
async def test_an_agents_card_and_a_rules_ask_are_answered_in_either_order(rig, first):
    """The agent's question is a card in the chat; the rule's is in the Inbox."""

    asking_id, asking = await rig.add_agent(
        name="Asking", reply="deleted", asks=[DELETE]
    )
    ruled_id, ruled = await rig.add_agent(name="Ruled", reply="sent")
    rule_id = await _rule(rig, ruled_id)
    room_id = await rig.create_room([asking_id, ruled_id])
    tag = marker("call_each")

    async def answer_card():
        response = await _answer(rig, room_id, card, "Approve")
        assert response.status_code == 200, response.text

    async def approve():
        response = await rig.decide(
            turn["session_id"], question["question_id"], "approve"
        )
        assert response.status_code == 200, response.text

    try:
        request_id, _ack = await _send(rig, room_id, f"both {tag}")
        card = await _card(rig, room_id)
        turn = await _asked(rig, room_id, request_id, 2)
        question = await rig.waiting_question(turn["session_id"])
        # Each question is in its own place only.
        assert question["question_id"] != card["interaction_id"]
        assert len(await _cards(rig, room_id)) == 1
        for answer in (
            (answer_card, approve) if first == "card" else (approve, answer_card)
        ):
            await answer()
        done = await finished(rig, room_id, request_id, tag)
    finally:
        await rig.owner.delete(f"{rig.api_url}/rules/{rule_id}")

    assert len(ruled.received) == 1
    assert asking.follow_ups == ["delete: approve"]
    assert done.turn["status"] == "completed"
    assert len(_card_frames(done)) == 2


# -- a permission ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("choice", "sent"), [("Approve", "delete: approve"), ("Reject", "delete: deny")]
)
async def test_a_permission_is_asked_at_once_and_not_shown_to_the_model(
    rig, choice, sent
):
    agent_id, agent = await rig.add_agent(reply="as you say", asks=[DELETE])
    room_id = await rig.create_room([agent_id])
    tag = marker("one_call")
    request_id, _ack = await _send(rig, room_id, f"ask {tag}")
    card = await _card(rig, room_id)
    assert (card["prompt"], card["prompt_type"]) == ("Delete the branch?", "approval")
    assert len(rig.model_requests(tag)) == 1
    response = await _answer(rig, room_id, card, choice)
    assert response.status_code == 200, response.text
    done = await finished(rig, room_id, request_id, tag)

    assert agent.follow_ups == [sent]
    assert done.turn["status"] == "completed"
    # The call, then the answer: no decision of the model in between.
    assert len(done.requests) == 2
    assert await _decisions(done, "interaction_received") == []
    _request, response_frame = _card_frames(done)
    assert response_frame["status"] == "responded"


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


@pytest.mark.parametrize("first", ["card", "inbox"])
async def test_request_user_input_and_a_rules_ask_of_its_batch(rig, first):
    """The card in the chat and the ask in the Inbox, answered in either order."""

    agent_id, agent = await rig.add_agent(reply="sent")
    rule_id = await _rule(rig, agent_id)
    room_id = await rig.create_room([agent_id])
    tag = marker("ask_and_call")

    async def answer_card():
        response = await _answer(rig, room_id, card, "Paris")
        assert response.status_code == 200, response.text

    async def approve():
        response = await rig.decide(
            turn["session_id"], question["question_id"], "approve"
        )
        assert response.status_code == 200, response.text

    try:
        request_id, _ack = await _send(rig, room_id, f"ask {tag}")
        card = await _card(rig, room_id)
        assert card["prompt_type"] != "approval"
        turn = await _asked(rig, room_id, request_id)
        question = await rig.waiting_question(turn["session_id"])
        for answer in (
            (answer_card, approve) if first == "card" else (approve, answer_card)
        ):
            await answer()
        done = await finished(rig, room_id, request_id, tag)
    finally:
        await rig.owner.delete(f"{rig.api_url}/rules/{rule_id}")

    assert agent.received == [with_message("first task", f"ask {tag}")]
    assert done.turn["status"] == "completed"
    assert len(_card_frames(done)) == 2


# -- 14: drop -----------------------------------------------------------------------


async def test_a_final_answer_with_a_held_question_cancels_its_step(rig):
    agent_id, agent = await rig.add_agent(asks=[{"question": "Which city?"}])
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
    await _told_to_cancel(agent)


# -- a cancel on the card, and a sign-in -------------------------------------------------


async def test_a_cancel_on_the_card_cancels_the_turn(rig):
    agent_id, agent = await rig.add_agent(asks=[{"question": "Which city?"}])
    room_id = await rig.create_room([agent_id])
    tag = marker("surface")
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
    await _told_to_cancel(agent)


async def test_a_sign_in_takes_only_its_two_choices(rig):
    secret = "hunter2-typed-by-mistake"
    link = "https://login.test/start?token=abc"
    login = {
        "question_id": "auth",
        "interaction_kind": "auth_challenge",
        "prompt": "Sign in to continue.",
        "answer_kind": "authorization_result",
    }
    agent_id, agent = await rig.add_agent(
        reply="signed in",
        asks=[
            {
                "question": f"Sign in at {link}",
                "sign_in": True,
                "metadata": _spec(login),
            }
        ],
    )
    room_id = await rig.create_room([agent_id])
    tag = marker("one_call")
    request_id, _ack = await _send(rig, room_id, f"ask {tag}")
    card = await _card(rig, room_id)
    assert card["prompt_type"] == "authentication"
    assert link in card["prompt"]
    # The page offers its two choices for this prompt type, as in v0.4.10.
    assert card["choices"] == []
    refused = await _answer(rig, room_id, card, secret)
    assert refused.status_code == 409, refused.text
    assert agent.follow_ups == []
    response = await _answer(rig, room_id, card, "Authentication complete")
    assert response.status_code == 200, response.text
    done = await finished(rig, room_id, request_id, tag)

    assert agent.follow_ups == ["Authentication complete"]
    assert done.turn["status"] == "completed"
    _request, response_frame = _card_frames(done)
    assert response_frame["status"] == "responded"
    assert not response_frame.get("answer_text")
    stored = [
        await rig.find(name, {"session_id": done.turn["session_id"]})
        for name in ("core_questions", "core_steps", "core_events", "core_agent_calls")
    ]
    assert stored[0] and stored[1]
    kept = [refused.text, done.turn, done.rows, done.snapshot, done.messages]
    assert secret not in repr([*kept, done.requests, stored])
    assert "Authentication complete" not in repr(stored)


# -- a restart ------------------------------------------------------------------------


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


async def test_a_restart_with_a_card_shown_and_a_question_held_keeps_both(rig):
    """One agent's permission is a card, another's question is held for the
    model, which is not asked while the card is open. A restart then has no
    call in flight."""

    deleting_id, deleting = await rig.add_agent(name="Deleting", asks=[DELETE])
    asking_id, asking = await rig.add_agent(
        name="Asking", reply="Paris it is", asks=[{"question": "Which city?"}]
    )
    room_id = await rig.create_room([deleting_id, asking_id])
    tag = marker("each_twice")
    request_id, _ack = await _send(rig, room_id, f"both {tag}")
    card = await _card(rig, room_id)
    await _asked(rig, room_id, request_id, 2)
    assert len(rig.model_requests(tag)) == 1

    await rig.restart(kill=True)
    await _answered_after_restart(rig, room_id, card, "Approve")
    done = await finished(rig, room_id, request_id, tag)

    assert deleting.follow_ups == ["delete: approve"]
    # The model's "Paris" answered the held question, and was a new call to
    # the agent whose question was answered on the card.
    assert asking.follow_ups == ["Paris"]
    assert deleting.received[-1].startswith("Paris")
    assert done.turn["status"] == "completed"
    assert {call["step_state"] for call in done.turn["calls"]} == {"completed"}
    assert len(done.requests) == 3


async def test_a_restart_with_an_agents_card_shown_takes_its_answer(rig):
    agent_id, agent = await rig.add_agent(reply="deleted", asks=[DELETE])
    room_id = await rig.create_room([agent_id])
    tag = marker("one_call")
    request_id, _ack = await _send(rig, room_id, f"ask {tag}")
    card = await _card(rig, room_id)

    await rig.restart(kill=True)
    shown = await _card(rig, room_id)
    assert shown["interaction_id"] == card["interaction_id"]
    await _answered_after_restart(rig, room_id, card, "Approve")
    done = await finished(rig, room_id, request_id, tag)

    assert agent.follow_ups == ["delete: approve"]
    assert done.turn["status"] == "completed"
    assert [q["status"] for q in done.turn["questions"]] == ["answered"]
    assert len(_card_frames(done)) == 2


async def test_a_restart_after_the_core_took_the_answer_closes_the_card(rig):
    """The app stops after the answer's commit, before the turn writes it."""

    gate = asyncio.Event()
    agent_id, agent = await rig.add_agent(
        asks=[DELETE], follow_up_gate=gate, loses_tasks=True
    )
    room_id = await rig.create_room([agent_id])
    tag = marker("one_call")
    request_id, _ack = await _send(rig, room_id, f"ask {tag}")
    card = await _card(rig, room_id)
    rig.arm("answer_taken")
    try:
        with contextlib.suppress(httpx.TransportError):
            await _answer(rig, room_id, card, "Approve")
        await rig.exited()
        turn = await rig.turn(room_id, request_id)
        assert [q["status"] for q in turn["questions"]] == ["shown"]

        await rig.restart(kill=True)
        done = await finished(rig, room_id, request_id, tag)
    finally:
        gate.set()

    # The call was cut: the agent may have got the answer, and never twice.
    assert len(agent.follow_ups) <= 1
    (call,) = done.turn["calls"]
    assert call["step_state"] == "failed"
    assert done.turn["status"] == "completed"
    assert [q["status"] for q in done.turn["questions"]] == ["answered"]
    _request, response_frame = _card_frames(done)
    assert response_frame["status"] == "responded"
    assert await _cards(rig, room_id) == []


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
