"""The rooms routes on a chat turn, end to end.

Stop's route with a card shown and after the turn ended, the room list's badge
and ``active-runs`` while a card waits, and a resend of a stored message that
has no turn (as a message of a release before the bundled orchestrator has
none). Stop while a call runs is ``test_turn_cancel.py``'s.
"""

from __future__ import annotations

import secrets

import pytest

from tests.chat_scenarios.checks import finished, marker
from tests.chat_scenarios.test_turn_questions import (
    _asked,
    _card,
    _card_frames,
    _rule,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio(loop_scope="module"),
]


async def _send(rig, room_id: str, text: str, request_id: str | None = None):
    request_id = request_id or secrets.token_hex(8)
    ack = await rig.send(room_id, text, client_request_id=request_id)
    assert ack["success"] is True, ack
    return request_id, ack


async def test_stop_with_a_rules_ask_waiting_cancels_the_turn_and_the_ask(rig):
    agent_id, agent = await rig.add_agent()
    rule_id = await _rule(rig, agent_id)
    room_id = await rig.create_room([agent_id])
    tag = marker("one_call")
    try:
        request_id, ack = await _send(rig, room_id, f"ask {tag}")
        turn = await _asked(rig, room_id, request_id)
        stopped = await rig.cancel(room_id, ack["message_id"])
        done = await finished(rig, room_id, request_id, tag)
    finally:
        await rig.owner.delete(f"{rig.api_url}/rules/{rule_id}")

    assert (stopped["http_status"], stopped["outcome"]) == (200, "canceled")
    assert done.turn["status"] == "canceled"
    assert agent.received == []
    session = {"session_id": turn["session_id"]}
    (question,) = await rig.find("core_questions", session)
    assert question["status"] == "canceled"
    (step,) = await rig.find("core_steps", session)
    assert (step["state"], step["call_id"]) == ("canceled", None)
    assert await rig.waiting_question(turn["session_id"]) is None


async def test_stop_with_a_card_shown_cancels_the_turn_and_closes_the_card(rig):
    agent_id, _agent = await rig.add_agent()
    room_id = await rig.create_room([agent_id])
    tag = marker("ask_user")
    request_id, ack = await _send(rig, room_id, f"ask {tag}")
    card = await _card(rig, room_id)
    active = await rig.active([room_id])
    badges = await rig.badges()
    stopped = await rig.cancel(room_id, ack["message_id"])
    done = await finished(rig, room_id, request_id, tag)

    # While the card waits, the room reads as waiting on the person.
    assert [(ref["state"], ref["trigger_message_id"]) for ref in active] == [
        ("awaiting_input", ack["message_id"])
    ]
    assert badges[room_id] == "awaiting_input"
    assert (stopped["http_status"], stopped["outcome"]) == (200, "canceled")
    assert done.turn["status"] == "canceled"
    assert done.snapshot["turns"][-1]["state"] == "canceled"
    assert not done.snapshot["turns"][-1].get("active_interaction_id")
    (shown, closed) = _card_frames(done)
    assert shown["interaction_id"] == closed["interaction_id"] == card["interaction_id"]
    assert closed["status"] == "canceled"
    assert await rig.cards(room_id) == []
    assert await rig.active([room_id]) == []
    assert (await rig.badges())[room_id] == "idle"


async def test_stop_after_the_turn_ended_changes_nothing(rig):
    agent_id, _ = await rig.add_agent(name="StopAfterAgent")
    room_id = await rig.create_room([agent_id])
    tag = marker("text")
    request_id, ack = await _send(rig, room_id, f"hi {tag}")
    done = await finished(rig, room_id, request_id, tag)
    rows = len(await rig.rows(room_id))

    stopped = await rig.cancel(room_id, ack["message_id"])

    assert done.turn["status"] == "completed"
    assert stopped == {
        "http_status": 200,
        "success": True,
        "message_id": ack["message_id"],
        "message": "Message processing had already finished",
        "status": "completed",
        "outcome": "already_terminal",
    }
    assert (await rig.turn(room_id, request_id))["status"] == "completed"
    assert len(await rig.rows(room_id)) == rows


async def test_a_resend_of_a_message_with_no_turn_replays_its_ack(rig):
    """A stored user message with the request's fingerprint, and no turn: as
    a message stored by a release before the bundled orchestrator. The resend
    replays its ack and starts nothing."""

    agent_id, _ = await rig.add_agent(name="ReplayAgent")
    room_id = await rig.create_room([agent_id])
    tag = marker("text")
    request_id = secrets.token_hex(8)
    text = f"hi {tag}"
    # The same body twice: the page's message id is part of the fingerprint.
    same = {"message_id": secrets.token_hex(8)}
    first = await rig.send(room_id, text, client_request_id=request_id, extra=same)
    assert first["success"] is True, first
    done = await finished(rig, room_id, request_id, tag)
    requests = len(rig.model_requests(tag))

    async def drop_the_turn() -> None:
        await rig.remove(
            "chat_turns", {"room_id": room_id, "client_request_id": request_id}
        )

    await rig.restart(kill=False, while_down=drop_the_turn)
    replayed = await rig.send(room_id, text, client_request_id=request_id, extra=same)

    assert done.turn["status"] == "completed"
    assert replayed["success"] is True, replayed
    assert replayed["message_id"] == first["message_id"]
    assert await rig.turn(room_id, request_id) is None
    assert await rig.active([room_id]) == []
    assert len(rig.model_requests(tag)) == requests
