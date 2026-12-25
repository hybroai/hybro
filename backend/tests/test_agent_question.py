"""An agent's question: the Step waits for its client, and the answer goes on
with the same task, once."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from pymongo.errors import ServerSelectionTimeoutError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from common.a2a_constants import (
    HYBRO_A2A_INTERACTION_ANSWER_METADATA_KEY,
    HYBRO_A2A_INTERACTION_METADATA_KEY,
)
from execution import call as execution_call
from models.session import SessionQuestionAnswer
from tests._step_rig import (
    AGENT_ID,
    AGENT_URL,
    CommitHold,
    HeldAgent,
    RefusedAtConnect,
    StepRig,
    card,
    until,
)
from tests.fakes.a2a_v1 import make_v03_card_json
from tests.fakes.a2a_v1_agent import (
    A2A10AgentStub,
    completed_task_payload,
    input_required_task_payload,
    text_artifact_update,
    text_status_update,
)
from tests.fakes.mongo_collection import transient_error

WORKING = ("working", None)
WAITING = ("waiting_on_client", None)
COMPLETED = ("completed", None)
CANCELED = ("failed", "canceled:client_canceled")
CLOSED = ("closed", None)
EXPIRED = ("failed", "question_expired")
LOST = ("failed", "agent_task_lost")
MODES = ["stream", "send"]
SIGN_IN = "TASK_STATE_AUTH_REQUIRED"
DONE = [{"task": completed_task_payload()}]

DAY = {
    "question_id": "day",
    "interaction_kind": "questionnaire",
    "header": "Day",
    "prompt": "Which day?",
    "answer_kind": "single_choice",
    "choices": [{"value": "fri", "label": "Friday"}, {"value": "sat"}],
    "allow_other": True,
}
EXTRAS = {
    "question_id": "extras",
    "interaction_kind": "questionnaire",
    "prompt": "Extras?",
    "answer_kind": "multi_choice",
    "choices": ["wifi", "meal"],
    "allow_other": True,
    "required": False,
}
NOTE = {
    "question_id": "note",
    "interaction_kind": "questionnaire",
    "prompt": "A note?",
    "answer_kind": "text",
    "required": False,
}
SURE = {
    "question_id": "sure",
    "interaction_kind": "questionnaire",
    "prompt": "Sure?",
    "answer_kind": "confirmation",
    "required": False,
}
DELETE = {
    "question_id": "delete",
    "interaction_kind": "policy_decision",
    "prompt": "Delete the branch?",
    "answer_kind": "policy_decision",
}
PUSH = DELETE | {"question_id": "push", "prompt": "Push it?"}
LOGIN = {
    "question_id": "login",
    "interaction_kind": "auth_challenge",
    "prompt": "Open the link",
    "answer_kind": "authorization_result",
}


def _spec(*questions: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "interaction_id": "i-1",
        "questions": list(questions),
        **changes,
    }


def _ask(text: str = "Which city?", raw: Any = None, **kwargs: Any) -> list[dict]:
    """What a send answers when the agent asks."""
    metadata = None if raw is None else {HYBRO_A2A_INTERACTION_METADATA_KEY: raw}
    task = input_required_task_payload(question=text, metadata=metadata, **kwargs)
    return [{"task": task}]


def _agent(*script: Any, mode: str = "stream", **kwargs: Any) -> A2A10AgentStub:
    """An agent that answers its sends by the script, and then completes."""
    kwargs.setdefault("card", card(capabilities={"streaming": mode == "stream"}))
    kwargs.setdefault(
        "task_payload",
        {"id": "task-1", "contextId": "c", "status": {"state": "TASK_STATE_CANCELED"}},
    )
    return A2A10AgentStub(
        script=list(script), frames=DONE, send_result=DONE[0], **kwargs
    )


async def _held(make_rig, **kwargs: Any) -> tuple[StepRig, HeldAgent]:
    agent = HeldAgent(asks=1)
    rig = await make_rig(stub=agent.stub, transport=agent.transport, **kwargs)
    return rig, agent


def _reads(step: dict) -> tuple[str, str | None]:
    return step["state"], step["reason"]


def _code(response: httpx.Response) -> str:
    return response.json()["detail"]["code"]


def _dropped(caplog) -> list[tuple[str, str]]:
    return [
        (r.change, r.why)
        for r in caplog.records
        if r.getMessage() == "step_write_dropped"
    ]


async def _rows(rig, name: str) -> list[dict]:
    return await rig.mongo.collection(name).find({})


async def _row(rig, name: str) -> dict:
    (row,) = await _rows(rig, name)
    return row


async def _call(rig) -> tuple[str, str | None]:
    call = await _row(rig, "core_agent_calls")
    return call["state"], (call["error"] or {}).get("code")


async def _is_waiting(rig, client, session_id: str, question_id: str) -> None:
    step = await rig.step(client, session_id, "req-1")
    assert _reads(step) == WAITING
    assert step["question"]["question_id"] == question_id
    assert (await _call(rig))[0] == "waiting"
    assert (await _row(rig, "core_questions"))["status"] == "pending"


# -- the exchange --------------------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
async def test_an_answer_goes_on_with_the_same_task(make_rig, mode):
    rig = await make_rig(stub=_agent(_ask(), mode=mode), ask_deadline_hours=1.0)
    skills = [{"id": "fix", "name": "Fix"}]
    rig.stub.card.skills.add(id="fix", name="Fix")
    rig.registry.add(skills=skills)
    async with rig.client() as client:
        receipt = await rig.send(client, skill_id="fix")
        assert receipt.json()["state"] == "working"
        session_id = receipt.json()["session_id"]
        await rig.settle()
        waiting = await rig.step(client, session_id, "req-1")
        question = waiting["question"]
        assert _reads(waiting) == WAITING
        assert (waiting["error"], waiting["reply"]) == (None, None)
        assert question == {
            "question_id": question["question_id"],
            "kind": "information",
            "text": "Which city?",
            "items": [],
            "asked_at": question["asked_at"],
            "expires_at": question["expires_at"],
        }
        assert question["asked_at"].endswith("Z") and question["expires_at"]
        session = (await client.get(f"/sessions/{session_id}")).json()
        assert _reads(session) == WAITING
        assert session["history"][0]["question"] == question
        asked = await _row(rig, "core_agent_calls")
        assert (asked["state"], asked["mode"]) == ("waiting", mode)
        assert (asked["task_id"], asked["context_id"]) == ("task-1", "ctx-1")

        answer = " Oslo,\nplease "
        response = await rig.reply(
            client, session_id, question["question_id"], text=answer
        )
        assert response.status_code == 200, response.text
        assert response.json() == {
            "session_id": session_id,
            "question_id": question["question_id"],
            "status": "accepted",
        }
        await rig.settle()
        ended = await rig.step(client, session_id, "req-1")
        assert (_reads(ended), ended["reply"]) == (COMPLETED, "done")
        assert ended["question"] is None
        session = (await client.get(f"/sessions/{session_id}")).json()
        assert session["history"][0]["question"] is None

        frames = await rig.frames(session_id)
        assert [_reads(f) for f in frames] == [WORKING, WAITING, WORKING, COMPLETED]
        assert [f["question"] for f in frames] == [None, question, None, None]
    call = await _row(rig, "core_agent_calls")
    assert (call["call_id"], call["state"]) == (asked["call_id"], "done")
    assert call["started_at"] == asked["started_at"]
    first, second = rig.stub.messages
    assert "hybro.ai/a2a/selected-skill" in first["metadata"]
    digest = hashlib.sha256(question["question_id"].encode()).hexdigest()
    assert second == {
        "messageId": digest[:32],
        "role": "ROLE_USER",
        "taskId": "task-1",
        "contextId": "ctx-1",
        "parts": [{"text": answer}],
        "metadata": {"agent_id": AGENT_ID},
    }
    assert first["messageId"] != second["messageId"]
    assert rig.stub.canceled_task_ids == []


@pytest.mark.parametrize("mode", MODES)
async def test_a_missing_context_id_is_not_made_up(make_rig, mode):
    ask = _ask()
    del ask[0]["task"]["contextId"]
    rig = await make_rig(stub=_agent(ask, mode=mode))
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        assert (await _row(rig, "core_agent_calls"))["context_id"] is None
        await rig.reply(client, session_id, question["question_id"], text="Oslo")
        await rig.settle()
    message = rig.stub.messages[1]
    assert message["taskId"] == "task-1" and "contextId" not in message


def _typed(*answers: tuple[str, dict[str, Any]]) -> dict[str, Any]:
    listed = [{"question_id": key, "answer": answer} for key, answer in answers]
    canonical = json.dumps(listed, sort_keys=True, separators=(",", ":"))
    return {
        "schema_version": 1,
        "interaction_id": "i-1",
        "interaction_revision": 1,
        "answer_digest": hashlib.sha256(canonical.encode()).hexdigest(),
        "answers": listed,
    }


def _item(item_id: str, value: Any) -> dict[str, Any]:
    return {"item_id": item_id, "value": value}


FRIDAY = ("day", {"kind": "single_choice", "choice": "fri", "other": None})
APPROVED = {"kind": "policy_decision", "decision": "approve", "reason": None}
DENIED = APPROVED | {"decision": "deny"}


@pytest.mark.parametrize(
    ("raw", "state", "body", "text", "typed"),
    [
        # Text goes as written, also to a question with items.
        (_spec(DAY), None, {"text": "Friday"}, "Friday", None),
        (_spec(DELETE), None, {"text": "Only if merged"}, "Only if merged", None),
        (None, SIGN_IN, {"text": "done"}, "done", None),
        (
            _spec(DAY),
            None,
            {"items": [_item("day", {"choice": "fri"})]},
            "day: fri",
            _typed(FRIDAY),
        ),
        (
            _spec(DAY),
            None,
            {"items": [_item("day", {"other": "Never"})]},
            "day: Never",
            _typed(
                ("day", {"kind": "single_choice", "choice": None, "other": "Never"})
            ),
        ),
        # In the questionnaire's order, without the one that was left out.
        (
            _spec(DAY, EXTRAS, NOTE, SURE),
            None,
            {
                "items": [
                    _item("sure", True),
                    _item("extras", {"choices": ["meal", "wifi"], "other": "Tea"}),
                    _item("day", {"choice": "fri"}),
                ]
            },
            "day: fri\nextras: meal, wifi, Tea\nsure: True",
            _typed(
                FRIDAY,
                (
                    "extras",
                    {
                        "kind": "multi_choice",
                        "choices": ["meal", "wifi"],
                        "other": "Tea",
                    },
                ),
                ("sure", {"kind": "confirmation", "confirmed": True}),
            ),
        ),
        (
            _spec(NOTE, SURE),
            None,
            {"items": [_item("note", "By the window"), _item("sure", False)]},
            "note: By the window\nsure: False",
            _typed(
                ("note", {"kind": "text", "text": "By the window"}),
                ("sure", {"kind": "confirmation", "confirmed": False}),
            ),
        ),
        (_spec(NOTE, SURE), None, {"items": []}, "continue", _typed()),
        (
            _spec(DELETE, PUSH),
            None,
            {"answer": "approve"},
            "delete: approve\npush: approve",
            _typed(("delete", APPROVED), ("push", APPROVED)),
        ),
        (
            _spec(DELETE),
            None,
            {"answer": "refuse"},
            "delete: deny",
            _typed(("delete", DENIED)),
        ),
        # An approval beside a question, or in metadata that is not valid.
        (_spec(DELETE, DAY), None, {"answer": "approve"}, "approve", None),
        (_spec(DELETE, surprise=1), None, {"answer": "refuse"}, "refuse", None),
    ],
)
async def test_each_answer_as_the_agent_gets_it(
    make_rig, raw, state, body, text, typed
):
    kwargs = {} if state is None else {"state": state}
    rig = await make_rig(stub=_agent(_ask("Hello", raw, **kwargs)))
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        response = await rig.reply(client, session_id, question["question_id"], **body)
        assert response.status_code == 200, response.text
        assert response.json().get("answer") == body.get("answer")
        await rig.settle()
        assert _reads(await rig.step(client, session_id, "req-1")) == COMPLETED
    message = rig.stub.messages[1]
    assert message["parts"] == [{"text": text}]
    metadata = {"agent_id": AGENT_ID}
    if typed is not None:
        metadata[HYBRO_A2A_INTERACTION_ANSWER_METADATA_KEY] = typed
    assert message["metadata"] == metadata


async def test_the_items_as_the_client_reads_them(make_rig):
    rig = await make_rig(stub=_agent(_ask("Plan it", _spec(DAY, NOTE))))
    async with rig.client() as client:
        _session_id, question = await rig.asked(client)
    assert question["items"] == [
        {
            "item_id": "day",
            "label": "Day",
            "text": "Which day?",
            "answer_kind": "single_choice",
            "choices": [
                {"value": "fri", "label": "Friday", "description": None},
                {"value": "sat", "label": None, "description": None},
            ],
            "allow_other": True,
            "required": True,
        },
        {
            "item_id": "note",
            "label": None,
            "text": "A note?",
            "answer_kind": "text",
            "choices": [],
            "allow_other": False,
            "required": False,
        },
    ]


async def test_a_large_digest_input_is_canonical(make_rig):
    """The digest of an answer that is not ASCII is of its UTF-8 text."""
    rig = await make_rig(stub=_agent(_ask("Plan it", _spec(NOTE))))
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        items = [_item("note", "Zürich")]
        await rig.reply(client, session_id, question["question_id"], items=items)
        await rig.settle()
    typed = rig.stub.messages[1]["metadata"][HYBRO_A2A_INTERACTION_ANSWER_METADATA_KEY]
    canonical = json.dumps(
        typed["answers"], sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    assert typed["answer_digest"] == hashlib.sha256(canonical.encode()).hexdigest()


@pytest.mark.parametrize("mode", MODES)
async def test_an_agent_may_ask_again(make_rig, mode):
    stub = _agent(_ask("Which city?"), _ask("Which day?"), mode=mode)
    rig = await make_rig(stub=stub)
    async with rig.client() as client:
        session_id, first = await rig.asked(client)
        await rig.reply(client, session_id, first["question_id"], text="Oslo")
        await rig.settle()
        second = (await rig.step(client, session_id, "req-1"))["question"]
        assert second["text"] == "Which day?"
        assert second["question_id"] != first["question_id"]
        # The first one is over, and names nothing now.
        late = await rig.reply(client, session_id, first["question_id"], text="Rome")
        assert (late.status_code, _code(late)) == (409, "question_not_pending")
        await rig.reply(client, session_id, second["question_id"], text="Friday")
        await rig.settle()
        assert _reads(await rig.step(client, session_id, "req-1")) == COMPLETED
        frames = await rig.frames(session_id)
        assert [_reads(f) for f in frames] == [
            *[WORKING, WAITING] * 2,
            WORKING,
            COMPLETED,
        ]
    assert [m["parts"][0]["text"] for m in stub.messages] == ["hello", "Oslo", "Friday"]
    assert len({m["messageId"] for m in stub.messages}) == 3
    assert len(await _rows(rig, "core_agent_calls")) == 1


async def test_the_twenty_first_question_ends_the_step(make_rig):
    rig = await make_rig(stub=_agent(*[_ask(f"Question {n}?") for n in range(21)]))
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        for number in range(20):
            assert question["text"] == f"Question {number}?"
            response = await rig.reply(
                client, session_id, question["question_id"], text="Yes"
            )
            assert response.status_code == 200, response.text
            await rig.settle()
            step = await rig.step(client, session_id, "req-1")
            question = step["question"]
        assert _reads(step) == ("failed", "question_limit_reached")
        assert step["error"]["code"] == "question_limit_reached"
        assert step["error"]["message"] == (
            "The agent asked more than 20 questions in one Step."
        )
        assert question is None
        assert _reads((await rig.frames(session_id))[-1]) == _reads(step)
    assert await _call(rig) == ("failed", "question_limit_reached")
    questions = await _rows(rig, "core_questions")
    assert [q["status"] for q in questions] == ["answered"] * 20
    assert rig.stub.canceled_task_ids == ["task-1"]


@pytest.mark.parametrize(
    ("ask", "told"),
    [
        (_ask("", _spec(DAY, surprise=1)), ["task-1"]),
        (_ask("x" * 100_001), ["task-1"]),
        (_ask(" "), ["task-1"]),
    ],
)
async def test_a_question_hybro_cannot_use_fails_the_step(make_rig, ask, told):
    rig = await make_rig(stub=_agent(ask))
    async with rig.client() as client:
        session_id = (await rig.send(client)).json()["session_id"]
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
        assert _reads(step) == ("failed", "agent_question_unusable")
        assert (step["error"]["code"], step["question"]) == (step["reason"], None)
    assert await _rows(rig, "core_questions") == []
    assert await _call(rig) == ("failed", "agent_question_unusable")
    assert rig.stub.canceled_task_ids == told


async def test_a_question_without_a_task_id_fails_the_step(make_rig):
    update = {
        "contextId": "ctx-1",
        "status": _ask()[0]["task"]["status"],
    }
    rig = await make_rig(stub=_agent([{"statusUpdate": update}]))
    async with rig.client() as client:
        session_id = (await rig.send(client)).json()["session_id"]
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
        assert _reads(step) == ("failed", "agent_question_unusable")
    assert rig.stub.canceled_task_ids == []


# -- refusals ------------------------------------------------------------------

ECHO = "do-not-echo-me"


@pytest.mark.parametrize(
    ("raw", "body", "fields"),
    [
        (None, {}, ["body"]),
        (None, {"text": None}, ["body"]),
        (_spec(DELETE), {"text": ECHO, "answer": "approve"}, ["body"]),
        (None, {"text": ECHO, ECHO: 1}, ["body"]),
        (None, {"text": " \n"}, ["text"]),
        (None, {"text": ""}, ["text"]),
        (None, {"text": ECHO + "x" * 10_000}, ["text"]),
        (None, {"text": [ECHO]}, ["text"]),
        (None, {"answer": "approve"}, ["answer"]),
        (_spec(DAY), {"answer": "approve"}, ["answer"]),
        (_spec(DELETE), {"answer": ECHO}, ["answer"]),
        (None, {"items": []}, ["items"]),
        (_spec(DELETE), {"items": [_item("delete", "approve")]}, ["items"]),
        (_spec(DAY), {"items": ECHO}, ["items"]),
        (_spec(DAY), {"items": [{"item_id": "day", ECHO: 1}]}, ["body", "items"]),
        (_spec(DAY), {"items": []}, ["items"]),
        (_spec(DAY), {"items": [_item(ECHO, {"choice": "fri"})]}, ["items"]),
        (_spec(DAY), {"items": [_item("day", {"choice": "fri"})] * 2}, ["items"]),
        (_spec(DAY), {"items": [_item("day", {"choice": ECHO})]}, ["items"]),
        (
            _spec(DAY),
            {"items": [_item("day", {"choice": "fri", "kind": ECHO})]},
            ["items"],
        ),
        (_spec(DAY), {"items": [_item("day", "fri")]}, ["items"]),
        (_spec(DAY), {"items": [_item("day", {})]}, ["items"]),
        (
            _spec(DAY),
            {"items": [_item("day", {"choice": "fri", "other": ECHO})]},
            ["items"],
        ),
        (_spec(EXTRAS), {"items": [_item("extras", {"choices": [ECHO]})]}, ["items"]),
        (_spec(EXTRAS), {"items": [_item("extras", {"choices": []})]}, ["items"]),
        (_spec(NOTE), {"items": [_item("note", 5)]}, ["items"]),
        (_spec(NOTE), {"items": [_item("note", " ")]}, ["items"]),
        (_spec(NOTE), {"items": [_item("note", None)]}, ["items"]),
        (_spec(SURE), {"items": [_item("sure", "yes")]}, ["items"]),
        (_spec(SURE), {"items": [_item("sure", 1)]}, ["items"]),
    ],
)
async def test_an_answer_the_question_does_not_take(make_rig, raw, body, fields):
    rig = await make_rig(stub=_agent(_ask("Hello", raw)))
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        question_id = question["question_id"]
        response = await rig.reply(client, session_id, question_id, **body)
        assert response.status_code == 422, response.text
        detail = response.json()["detail"]
        assert (detail["code"], detail["fields"]) == ("invalid_request", fields)
        assert ECHO not in response.text
        await _is_waiting(rig, client, session_id, question_id)
    assert rig.stub.send_count == 1


async def test_a_body_that_is_no_json_object(make_rig):
    rig = await make_rig(stub=_agent(_ask()))
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        path = f"/sessions/{session_id}/questions/{question['question_id']}/answer"
        headers = {"Content-Type": "application/json"}
        for content in (b"", b"{" + ECHO.encode(), b"[]", b'{"text": "\\ud800"}'):
            response = await client.post(path, content=content, headers=headers)
            assert response.status_code == 422, response.text
            assert response.json()["detail"]["fields"] in (["body"], ["text"])
            assert ECHO not in response.text
        long_id = await rig.reply(client, session_id, "q" * 257, text="Oslo")
        assert long_id.json()["detail"]["fields"] == ["question_id"]
    assert rig.stub.send_count == 1


async def test_an_unknown_question_is_not_found(make_rig):
    rig = await make_rig(stub=_agent(_ask()))
    mine = (await rig.clients.create("Mine")).token
    other = (await rig.clients.create("Other")).token
    async with rig.client(token=mine) as client, rig.client(token=other) as stranger:
        session_id, question = await rig.asked(client)
        question_id = question["question_id"]
        for who, session, asked, code in (
            (client, "nope", question_id, "session_not_found"),
            (stranger, session_id, question_id, "session_not_found"),
            (client, session_id, "nope", "question_not_found"),
        ):
            response = await rig.reply(who, session, asked, text="Oslo")
            assert (response.status_code, _code(response)) == (404, code)
        # Also for a body the question would not take.
        response = await rig.reply(client, session_id, "nope", answer="approve")
        assert (response.status_code, _code(response)) == (404, "question_not_found")
        async with rig.client(token="hybro_client_bogus") as revoked:
            response = await rig.reply(revoked, session_id, question_id, text="Oslo")
            assert response.status_code == 401
        # The owner answers only a check rule's question.
        owner = await rig.answer(client, session_id, "approve", question_id)
        assert (owner.status_code, _code(owner)) == (404, "question_not_found")
        await _is_waiting(rig, client, session_id, question_id)
    assert rig.stub.send_count == 1


async def test_a_client_cannot_answer_a_rules_question(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        await rig.rule(client, "ask")
        session_id = (await rig.send(client)).json()["session_id"]
        waiting = (await rig.record(client, session_id))["waiting_question"]
        for body in ({"text": "yes"}, {"answer": "approve"}):
            response = await rig.reply(
                client, session_id, waiting["question_id"], **body
            )
            assert (response.status_code, _code(response)) == (
                404,
                "question_not_found",
            )
        step = await rig.step(client, session_id, "req-1")
        assert (_reads(step), step["question"]) == (("waiting_on_owner", None), None)
    assert rig.stub.requests == []


@pytest.mark.parametrize("end", ["answer", "cancel", "close", "expiry"])
async def test_a_question_that_ended_is_not_pending(make_rig, end):
    rig = await make_rig(stub=_agent(_ask()))
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        question_id = question["question_id"]
        await _end(rig, client, session_id, question_id, end)
        await rig.settle()
        sends = rig.stub.send_count
        # The same answer again too, and one the question would not take.
        for body in ({"text": "Oslo"}, {"answer": "approve"}):
            response = await rig.reply(client, session_id, question_id, **body)
            assert (response.status_code, _code(response)) == (
                409,
                "question_not_pending",
            )
    assert rig.stub.send_count == sends


async def _end(rig, client, session_id: str, question_id: str, how: str) -> Any:
    if how == "answer":
        response = await rig.reply(client, session_id, question_id, text="Oslo")
    elif how == "cancel":
        response = await client.post(f"/sessions/{session_id}/steps/req-1/cancel")
    elif how == "close":
        response = await client.post(f"/sessions/{session_id}/close")
    elif how == "delete":
        response = await client.delete(f"/sessions/{session_id}")
    else:
        await rig.step_path.sessions.question_expired(
            session_id=session_id, step_id="req-1", question_id=question_id
        )
        return None
    assert response.status_code == 200, response.text
    return response


async def test_a_seventeenth_answer_at_once_is_refused(make_rig):
    """The body of each is not read yet; a bad token takes no place."""
    rig = await make_rig(stub=_agent(_ask()))
    finish = asyncio.Event()
    read: list[str] = []

    async def body(name: str):
        read.append(name)
        await finish.wait()
        yield b'{"text": "Oslo"}'

    json_type = {"Content-Type": "application/json"}
    async with rig.client() as client, rig.client(token="bogus") as bogus:
        session_id, question = await rig.asked(client)
        path = f"/sessions/{session_id}/questions/{question['question_id']}/answer"

        def post(who, name: str):
            return who.post(path, content=body(name), headers=json_type)

        assert (await post(bogus, "bogus")).status_code == 401
        held = [asyncio.create_task(post(client, f"held {n}")) for n in range(16)]
        try:
            await until(lambda: len(read) == 16)
            refused = await post(client, "refused")
            assert refused.status_code == 429
            assert refused.headers["retry-after"] == "1"
            assert (await post(bogus, "bogus")).status_code == 401
            # A send has its own pool.
            assert (await rig.send(client, "req-2")).status_code == 200
        finally:
            finish.set()
            answered = await asyncio.gather(*held)
        assert sorted(read) == sorted(f"held {n}" for n in range(16))
        assert sorted(r.status_code for r in answered) == [200] + [409] * 15
        await rig.settle()
    assert [m["parts"][0]["text"] for m in rig.stub.messages].count("Oslo") == 1


# -- it is the same call -------------------------------------------------------


@pytest.mark.parametrize("change", ["skills", "deny", "inactive", "removed", "moved"])
async def test_what_changed_meanwhile_does_not_stop_the_answer(make_rig, change):
    rig = await make_rig(stub=_agent(_ask()))
    rig.stub.card.skills.add(id="fix", name="Fix")
    rig.registry.add(skills=[{"id": "fix", "name": "Fix"}])
    async with rig.client() as client:
        session_id, question = await rig.asked(client, skill_id="fix")
        if change == "skills":
            del rig.stub.card.skills[:]
        elif change == "deny":
            await rig.rule(client, "deny")
        elif change == "inactive":
            rig.registry.add(status="inactive")
        elif change == "removed":
            rig.registry.agents.clear()
        else:
            rig.registry.add(url="http://elsewhere.test")
        await rig.reply(client, session_id, question["question_id"], text="Oslo")
        await rig.settle()
        assert _reads(await rig.step(client, session_id, "req-1")) == COMPLETED
    assert rig.stub.messages[1]["parts"] == [{"text": "Oslo"}]


async def test_a_card_that_cannot_be_fetched_fails_the_step(make_rig):
    rig = await make_rig(stub=_agent(_ask()))
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        rig.stub.card_failures = [503, 503, 503]
        response = await rig.reply(
            client, session_id, question["question_id"], text="Oslo"
        )
        assert response.status_code == 200
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
        assert _reads(step) == ("failed", "agent_card_transport_unavailable")
    call = await _row(rig, "core_agent_calls")
    # What the first exchange reached is kept.
    assert (call["mode"], call["task_id"], call["context_id"]) == (
        "stream",
        "task-1",
        "ctx-1",
    )
    assert rig.stub.send_count == 1


# -- at most once --------------------------------------------------------------


async def test_a_failed_commit_leaves_the_question_waiting(make_rig, caplog):
    rig = await make_rig(stub=_agent(_ask()))
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        question_id = question["question_id"]
        rig.mongo.fail_commit = ServerSelectionTimeoutError("down")
        failed = await rig.reply(client, session_id, question_id, text="Oslo")
        assert (failed.status_code, _code(failed)) == (503, "step_store_unavailable")
        assert _dropped(caplog) == [("answer", "failed")]
        await _is_waiting(rig, client, session_id, question_id)
        assert not rig.step_path.execution._running
        again = await rig.reply(client, session_id, question_id, text="Oslo")
        assert again.status_code == 200
        await rig.settle()
        assert _reads(await rig.step(client, session_id, "req-1")) == COMPLETED
    assert rig.stub.send_count == 2


async def test_a_restart_keeps_the_question_and_its_answer_works(make_rig):
    rig = await make_rig(stub=_agent(_ask()), ask_deadline_hours=1.0)
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        await rig.restart()
        await _is_waiting(rig, client, session_id, question["question_id"])
        assert len(rig.step_path.approval._timers) == 1
        await rig.reply(client, session_id, question["question_id"], text="Oslo")
        await rig.settle()
        assert _reads(await rig.step(client, session_id, "req-1")) == COMPLETED
    assert rig.stub.send_count == 2 and rig.stub.canceled_task_ids == []


async def test_a_stop_between_the_commit_and_the_send(make_rig):
    """The next start cannot tell, so it reads the task and sends nothing."""
    rig = await make_rig(stub=_agent(_ask()))
    rig.stub.task_answers["task-1"] = [_question()]
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        hold = CommitHold(rig.mongo, at="committed")
        answering = asyncio.create_task(
            rig.reply(client, session_id, question["question_id"], text="Oslo")
        )
        await hold.wait()
        await rig.stop()
        hold.release.set()
        assert (await answering).status_code == 200
        assert _reads(await rig.step(client, session_id, "req-1")) == WORKING
        await rig.restart()
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
        assert _reads(step) == ("failed", "interrupted")
    assert rig.stub.send_count == 1


async def test_a_stop_during_the_send(make_rig):
    rig, agent = await _held(make_rig)
    agent.stub.task_answers["task-1"] = [_question()]
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        await rig.reply(client, session_id, question["question_id"], text="Oslo")
        await until(lambda: agent.held == 1)
        await rig.restart()
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
        assert _reads(step) == ("failed", "interrupted")
        call = await _row(rig, "core_agent_calls")
        assert call["task_id"] == "task-1"
    assert len(agent.messages) == 2


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("url", [AGENT_URL, "http://127.0.0.1:9060"])
async def test_a_connection_that_breaks_during_the_send(make_rig, mode, url):
    """Also for an agent that answers at a second address: it has the message."""
    stub = _asking(_question(), httpx.ReadError("reset"), _question(), mode=mode)
    stub.card = card(url=url, capabilities={"streaming": mode == "stream"})
    rig = await make_rig(stub=stub)
    rig.registry.add(url=url)
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        await rig.reply(client, session_id, question["question_id"], text="Oslo")
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
        assert _reads(step) == ("failed", "delivery_uncertain")
    assert [m["parts"][0]["text"] for m in stub.messages] == ["hello", "Oslo"]


@pytest.mark.parametrize("mode", MODES)
async def test_a_first_send_that_breaks_is_sent_once(make_rig, mode):
    url = "http://127.0.0.1:9060"
    stub = _agent(httpx.ReadError("reset"), mode=mode)
    stub.card = card(url=url, capabilities={"streaming": mode == "stream"})
    rig = await make_rig(stub=stub)
    rig.registry.add(url=url)
    async with rig.client() as client:
        session_id = (await rig.send(client)).json()["session_id"]
        step = await rig.ended(client, session_id, "req-1")
        assert _reads(step) == ("failed", "delivery_uncertain")
    assert len(stub.messages) == 1


class V03AgentThatForgets:
    """An A2A 0.3 agent that asks at the first message and then knows no task."""

    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.methods: list[str] = []
        self.app = Starlette(
            routes=[
                Route("/.well-known/agent-card.json", self._card),
                Route("/{path:path}", self._rpc, methods=["POST"]),
            ]
        )

    async def _card(self, _request: Request) -> JSONResponse:
        streaming = {"streaming": self.mode == "stream"}
        return JSONResponse(make_v03_card_json(url=AGENT_URL, capabilities=streaming))

    async def _rpc(self, request: Request) -> Response:
        body = await request.json()
        self.methods.append(body["method"])
        answer = {"jsonrpc": "2.0", "id": body["id"]}
        if len(self.methods) > 1:
            return JSONResponse(answer | UNKNOWN)
        answer["result"] = {
            "kind": "task",
            "id": "task-1",
            "contextId": "ctx-1",
            "status": {
                "state": "input-required",
                "message": {
                    "kind": "message",
                    "messageId": "asks",
                    "role": "agent",
                    "parts": [{"kind": "text", "text": "Which city?"}],
                },
            },
        }
        if self.mode == "send":
            return JSONResponse(answer)
        frame = f"data: {json.dumps(answer)}\n\n"
        return Response(frame, media_type="text/event-stream")


@pytest.mark.parametrize("mode", MODES)
async def test_a_v03_agent_that_lost_the_task(make_rig, mode):
    agent = V03AgentThatForgets(mode)
    rig = await make_rig(transport=lambda: httpx.ASGITransport(app=agent.app))
    async with rig.client() as client:
        _session_id, step = await _answered(rig, client)
    assert _reads(step) == LOST
    sent = "message/stream" if mode == "stream" else "message/send"
    assert agent.methods == [sent, sent, "tasks/get"]


@pytest.mark.parametrize("mode", MODES)
async def test_an_agent_that_lost_the_task(make_rig, mode):
    rig = await make_rig(stub=_asking(_question(), UNKNOWN, UNKNOWN, mode=mode))
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        await rig.reply(client, session_id, question["question_id"], text="Oslo")
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
        assert _reads(step) == LOST
    assert (rig.stub.send_count, len(rig.stub.reads)) == (2, 1)
    assert rig.stub.canceled_task_ids == []


# -- an old question or a new one -----------------------------------------------

UNKNOWN = {"error": {"code": -32001, "message": "TaskNotFound"}}
AT_WORK = {"id": "task-1", "contextId": "c", "status": {"state": "TASK_STATE_WORKING"}}


def _question(message_id: str | None = "status-msg", text: str = "Which city?") -> dict:
    """A task that asks, as ``GetTask`` answers it."""
    return input_required_task_payload(question=text, message_id=message_id)


def _asking(first: Any, answered: Any, *reads: Any, **kwargs: Any) -> A2A10AgentStub:
    """An agent that asks ``first``, answers the answer with ``answered``, and then
    reads as ``reads``."""
    stub = _agent([{"task": first}], answered, **kwargs)
    stub.task_answers["task-1"] = list(reads)
    return stub


async def _answered(rig, client) -> tuple[str, dict]:
    """The Step once its first question is answered and its call is idle."""
    session_id, question = await rig.asked(client)
    response = await rig.reply(client, session_id, question["question_id"], text="Oslo")
    assert response.status_code == 200, response.text
    await rig.settle()
    return session_id, await rig.step(client, session_id, "req-1")


@pytest.mark.parametrize("mode", MODES)
async def test_an_answer_that_gets_a_401_is_not_followed(make_rig, mode):
    request = httpx.Request("POST", AGENT_URL)
    response = httpx.Response(401, request=request)
    refusal = httpx.HTTPStatusError("401", request=request, response=response)
    rig = await make_rig(stub=_asking(_question(), refusal, _question(), mode=mode))
    async with rig.client() as client:
        _session_id, step = await _answered(rig, client)
    assert _reads(step) == ("failed", "agent_sign_in_required")
    assert rig.stub.reads == []
    assert (rig.stub.send_count, rig.stub.canceled_task_ids) == (2, ["task-1"])


REFUSED = {"error": {"code": -32004, "message": "the task has ended"}}
BROKE = httpx.ReadError("reset")


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    ("reads", "end", "told"),
    [
        ([completed_task_payload()], COMPLETED, []),
        ([AT_WORK, completed_task_payload()], COMPLETED, []),
        ([UNKNOWN], LOST, []),
        ([_question()], ("failed", "agent_error_response"), ["task-1"]),
    ],
    ids=["ended", "at work", "unknown", "still asks"],
)
async def test_an_answer_the_agent_refuses(make_rig, mode, reads, end, told):
    """As a sign-in agent that finished alone refuses the client's ``done``."""
    rig = await make_rig(stub=_asking(_question(), REFUSED, *reads, mode=mode))
    async with rig.client() as client:
        _session_id, step = await _answered(rig, client)
    assert _reads(step) == end
    assert len(rig.stub.reads) == len(reads)
    assert (rig.stub.send_count, rig.stub.canceled_task_ids) == (2, told)


async def test_an_error_after_the_agent_took_the_answer(make_rig):
    """It is no refusal, so the old question is read again."""
    done = completed_task_payload()
    frames = [{"artifactUpdate": text_artifact_update(text="part")}, REFUSED]
    rig = await make_rig(stub=_asking(_question(), frames, _question(), done))
    async with rig.client() as client:
        _session_id, step = await _answered(rig, client)
    assert _reads(step) == COMPLETED
    assert len(rig.stub.reads) == 2 and rig.stub.canceled_task_ids == []


async def test_an_answer_that_fails_before_its_send(make_rig, monkeypatch):
    """The agent has no message, so its task is not read."""
    rig = await make_rig(stub=_asking(_question(), DONE, _question()))
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        monkeypatch.setattr(
            execution_call, "_message", AsyncMock(side_effect=RuntimeError)
        )
        await rig.reply(client, session_id, question["question_id"], text="Oslo")
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
    assert _reads(step) == ("failed", "agent_call_error")
    assert (rig.stub.send_count, rig.stub.reads) == (1, [])


@pytest.mark.parametrize("mode", MODES)
async def test_an_answer_to_a_refused_address_is_not_sent(make_rig, mode):
    stub = _agent(_ask(), mode=mode)
    rig = await make_rig(stub=stub, transport=lambda: RefusedAtConnect(stub, after=1))
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        await rig.reply(client, session_id, question["question_id"], text="Oslo")
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
    assert _reads(step) == ("failed", "agent_address_refused")
    assert (stub.send_count, rig.sleeps) == (1, [])


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("olds", [0, 5])
async def test_a_broken_answer_finds_the_tasks_end(make_rig, mode, olds):
    reads = [*[_question()] * olds, completed_task_payload()]
    rig = await make_rig(stub=_asking(_question(), BROKE, *reads, mode=mode))
    async with rig.client() as client:
        session_id, step = await _answered(rig, client)
        assert _reads(step) == COMPLETED
        frames = await rig.frames(session_id)
        assert [_reads(f) for f in frames] == [WORKING, WAITING, WORKING, COMPLETED]
    assert len(await _rows(rig, "core_questions")) == 1
    assert (rig.stub.send_count, len(rig.stub.reads)) == (2, olds + 1)


@pytest.mark.parametrize("mode", MODES)
async def test_an_answer_the_agent_works_on_in_silence(make_rig, mode):
    """The answer was written and the agent said nothing until the transport gave
    up, so the task that still shows the old question is at work."""
    silent = httpx.ReadTimeout("silent")
    reads = [*[_question()] * 25, completed_task_payload()]
    rig = await make_rig(stub=_asking(_question(), silent, *reads, mode=mode))
    async with rig.client() as client:
        _session_id, step = await _answered(rig, client)
    assert _reads(step) == COMPLETED
    assert (rig.stub.send_count, len(rig.stub.reads)) == (2, 26)
    assert rig.stub.canceled_task_ids == []


async def test_a_question_without_an_id_after_a_silent_answer(make_rig):
    """It could be a new one, which nobody would see: the reads end the Step."""
    bare = _question(message_id=None)
    silent = httpx.ReadTimeout("silent")
    rig = await make_rig(stub=_asking(_question(), silent, bare))
    async with rig.client() as client:
        _session_id, step = await _answered(rig, client)
    assert _reads(step) == ("failed", "delivery_uncertain")
    assert len(rig.stub.reads) == 20


async def test_a_broken_answer_whose_question_stays(make_rig):
    rig = await make_rig(stub=_asking(_question(), BROKE, _question()))
    async with rig.client() as client:
        session_id, step = await _answered(rig, client)
        assert _reads(step) == ("failed", "delivery_uncertain")
        frames = await rig.frames(session_id)
        assert [_reads(f) for f in frames] == [
            WORKING,
            WAITING,
            WORKING,
            ("failed", "delivery_uncertain"),
        ]
    assert (rig.stub.send_count, len(rig.stub.reads)) == (2, 20)
    assert rig.stub.canceled_task_ids == ["task-1"]


async def test_the_same_words_with_another_id_are_a_new_question(make_rig):
    rig = await make_rig(stub=_asking(_question("q-1"), BROKE, _question("q-2")))
    async with rig.client() as client:
        session_id, step = await _answered(rig, client)
        assert _reads(step) == WAITING
        assert len(await _rows(rig, "core_questions")) == 2
        await rig.reply(
            client, session_id, step["question"]["question_id"], text="Rome"
        )
        await rig.settle()
        assert _reads(await rig.step(client, session_id, "req-1")) == COMPLETED
    assert [m["parts"][0]["text"] for m in rig.stub.messages] == [
        "hello",
        "Oslo",
        "Rome",
    ]


@pytest.mark.parametrize("read", [_question(), _question(None)], ids=["old id", "none"])
@pytest.mark.parametrize(
    "frame",
    [
        {"statusUpdate": text_status_update()},
        {"artifactUpdate": text_artifact_update(text="part")},
    ],
    ids=["status", "artifact"],
)
async def test_the_old_question_after_a_frame_is_not_new(make_rig, frame, read):
    """The agent took the answer, and shows no new message."""
    done = completed_task_payload()
    rig = await make_rig(stub=_asking(_question(), [frame], read, read, done))
    async with rig.client() as client:
        _session_id, step = await _answered(rig, client)
        assert _reads(step) == COMPLETED
    assert len(await _rows(rig, "core_questions")) == 1


@pytest.mark.parametrize("state", ["TASK_STATE_INPUT_REQUIRED", SIGN_IN])
async def test_a_first_question_without_an_id_is_new_and_then_old(make_rig, state):
    """A sign-in may come with no message at all."""
    if state == SIGN_IN:
        first = {"id": "task-1", "contextId": "c", "status": {"state": state}}
    else:
        first = _question(None)
    stub = _agent([{"task": AT_WORK}], BROKE, mode="send")
    stub.task_answers["task-1"] = [first]
    rig = await make_rig(stub=stub)
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        assert (await _row(rig, "core_agent_calls"))["asked_message_id"] == ""
        stub.task_answers["task-1"] = [first, _question("q-2"), DONE[0]["task"]]
        await rig.reply(client, session_id, question["question_id"], text="done")
        await rig.settle()
        assert _reads(await rig.step(client, session_id, "req-1")) == COMPLETED
    assert len(await _rows(rig, "core_questions")) == 1


@pytest.mark.parametrize("mode", MODES)
async def test_the_call_keeps_the_id_of_the_last_question(make_rig, caplog, mode):
    caplog.set_level(logging.DEBUG)
    asks = [[{"task": _question(f"the-asking-{n}")}] for n in (1, 2)]
    rig = await make_rig(stub=_agent(*asks, mode=mode))

    async def kept() -> str | None:
        return (await _row(rig, "core_agent_calls"))["asked_message_id"]

    async with rig.client() as client:
        hold = CommitHold(rig.mongo, at="start", skip=1)
        session_id = (await rig.send(client)).json()["session_id"]
        await hold.wait()
        assert await kept() is None
        hold.release.set()
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
        assert await kept() == "the-asking-1"
        hold = CommitHold(rig.mongo, at="start", skip=1)
        await rig.reply(
            client, session_id, step["question"]["question_id"], text="Oslo"
        )
        await hold.wait()
        # ``resume`` keeps it.
        assert await kept() == "the-asking-1"
        hold.release.set()
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
        assert await kept() == "the-asking-2"
        await rig.reply(
            client, session_id, step["question"]["question_id"], text="Rome"
        )
        await rig.settle()
        assert await kept() == "the-asking-2"
        for path in ("", "/record", "/steps", "/steps/req-1"):
            read = await client.get(f"/sessions/{session_id}{path}")
            assert read.status_code == 200 and "the-asking-" not in read.text
        assert "the-asking-" not in json.dumps(await rig.frames(session_id))
    assert "the-asking-" not in repr(await _rows(rig, "core_events"))
    ours = [r for r in caplog.records if not r.name.startswith(("a2a", "httpx"))]
    assert "the-asking-" not in "".join(f"{r.getMessage()}{r.__dict__}" for r in ours)


async def test_an_answer_whose_card_cannot_be_fetched_reads_nothing(make_rig):
    rig = await make_rig(stub=_agent(_ask()))
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        rig.stub.card_failures = [503] * 3
        await rig.reply(client, session_id, question["question_id"], text="Oslo")
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
        assert _reads(step) == ("failed", "agent_card_transport_unavailable")
    assert rig.stub.reads == [] and rig.stub.send_count == 1


@pytest.mark.parametrize("reruns", [False, True])
async def test_the_answer_that_loses_leaves_the_winners_call(make_rig, reruns):
    """The winner has committed and not started its call when the loser ends. With
    ``reruns`` the loser first resumed the call, in an attempt that the store then
    rolled back: it must forget its own call, not the winner's."""
    rig, agent = await _held(make_rig)
    sessions, execution = rig.step_path.sessions, rig.step_path.execution
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        question_id = question["question_id"]

        def answer(text: str):
            return asyncio.create_task(
                rig.reply(client, session_id, question_id, text=text)
            )

        reached, go_on = asyncio.Event(), asyncio.Event()
        call_event = sessions._call_event

        async def rolled_back(*args):
            sessions._call_event = call_event
            await call_event(*args)
            reached.set()
            await go_on.wait()
            raise transient_error()

        # The winner has read the question as pending; its commit comes next.
        hold = CommitHold(rig.mongo, at="committed")
        ready = CommitHold(rig.mongo, at="start")
        winning = answer("Oslo")
        await ready.wait()
        if reruns:
            sessions._call_event = rolled_back
            losing = answer("Rome")
            await asyncio.wait_for(reached.wait(), 5)
            ready.release.set()
            await until(lambda: bool(rig.mongo._commit_lock._waiters))
            go_on.set()
        else:
            late = CommitHold(rig.mongo, at="start")
            go_on = late.release
            losing = answer("Rome")
            await late.wait()
            ready.release.set()
        await hold.wait()
        go_on.set()
        lost = await losing
        assert (lost.status_code, _code(lost)) == (409, "question_not_pending")
        assert len(execution._running) == 1
        hold.release.set()
        assert (await winning).status_code == 200
        await until(lambda: agent.held == 1)
        # A cancel still finds the call, and stops it.
        await _end(rig, client, session_id, question_id, "cancel")
        await rig.settle()
        assert _reads(await rig.step(client, session_id, "req-1")) == CANCELED
    assert agent.log == ["stream_closed", "stream_closed", "CancelTask task-1"]
    assert [m["parts"][0]["text"] for m in agent.messages] == ["hello", "Oslo"]
    assert not execution._running


# -- ends while waiting --------------------------------------------------------

ENDS = {"cancel": CANCELED, "close": CLOSED, "expiry": EXPIRED}


@pytest.mark.parametrize("end", [*ENDS, "delete"])
async def test_an_end_while_waiting_tells_the_agent_once(make_rig, end):
    rig = await make_rig(stub=_agent(_ask()))
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        cards = len(rig.stub.card_requests)
        await _end(rig, client, session_id, question["question_id"], end)
        await rig.settle()
        assert rig.stub.canceled_task_ids == ["task-1"]
        assert len(rig.stub.card_requests) == cards + 1
        if end == "delete":
            for name in ("sessions", "steps", "questions", "agent_calls", "events"):
                assert await _rows(rig, f"core_{name}") == []
            return
        step = await rig.step(client, session_id, "req-1")
        assert (_reads(step), step["question"]) == (ENDS[end], None)
        frames = await rig.frames(session_id)
        assert [_reads(f) for f in frames] == [WORKING, WAITING, ENDS[end]]
        assert frames[-1]["question"] is None
    stored = await _row(rig, "core_questions")
    assert stored["status"] == ("expired" if end == "expiry" else "canceled")
    if end == "expiry":
        assert await _call(rig) == ("failed", "question_expired")
    else:
        assert (await _call(rig))[0] == "canceled"
    assert rig.stub.send_count == 1


async def test_the_timer_ends_the_step(make_rig, pass_the_limit):
    rig = await make_rig(stub=_agent(_ask()), ask_deadline_hours=1.0)
    async with rig.client() as client:
        session_id, _question = await rig.asked(client)
        pass_the_limit()
        async with asyncio.timeout(5):
            while _reads(await rig.step(client, session_id, "req-1")) == WAITING:
                await asyncio.sleep(0.005)
        step = await rig.step(client, session_id, "req-1")
        assert _reads(step) == EXPIRED
        assert step["error"]["message"] == "The client did not answer in time."
        await rig.settle()
    assert rig.stub.canceled_task_ids == ["task-1"]


async def test_a_card_that_fails_is_logged_and_the_cancel_does_not_wait(
    make_rig, caplog
):
    stub = _agent(_ask())
    rig = await make_rig(stub=stub)
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        stub.card_failures = [503] * 5
        await _end(rig, client, session_id, question["question_id"], "cancel")
        assert len(rig.step_path.execution._tasks) == 1
        await rig.settle()
    (logged,) = [r for r in caplog.records if r.getMessage() == "step_agent_not_told"]
    assert (logged.step_id, logged.error_class) == ("req-1", "CardUnavailable")
    assert stub.canceled_task_ids == []


async def test_a_cancel_before_the_pause_drops_it(make_rig, caplog):
    rig = await make_rig(stub=_agent(_ask()))
    pause = CommitHold(rig.mongo, at="start", skip=1)
    async with rig.client() as client:
        session_id = (await rig.send(client)).json()["session_id"]
        await pause.wait()
        await _end(rig, client, session_id, "", "cancel")
        assert rig.stub.canceled_task_ids == []
        pause.release.set()
        await rig.settle()
        assert _reads(await rig.step(client, session_id, "req-1")) == CANCELED
    assert _dropped(caplog) == [("pause", "lost")]
    assert await _rows(rig, "core_questions") == []
    assert rig.stub.canceled_task_ids == ["task-1"]


@pytest.mark.parametrize("point", ["committed", "started", "card", "stream"])
async def test_a_cancel_after_the_answer_tells_the_agent_once(make_rig, point):
    rig, agent = await _held(make_rig)
    execution = rig.step_path.execution
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        question_id = question["question_id"]
        hold = card_gate = None
        if point == "committed":
            hold = CommitHold(rig.mongo, at="committed")
        elif point == "started":
            start = execution.start

            def start_and_stop(call, *args, **kwargs):
                # As a cancel whose commit ended just before: nothing ran between.
                start(call, *args, **kwargs)
                execution.stop_call(call.call_id)

            execution.start = start_and_stop
        elif point == "card":
            card_gate = agent.stub.card_gate = asyncio.Event()
        cards = len(agent.stub.card_requests)
        answering = asyncio.create_task(
            rig.reply(client, session_id, question_id, text="Oslo")
        )
        if hold is not None:
            await hold.wait()
            await _end(rig, client, session_id, question_id, "cancel")
            hold.release.set()
        assert (await answering).status_code == 200
        if card_gate is not None:
            await until(lambda: len(agent.stub.card_requests) > cards)
            await _end(rig, client, session_id, question_id, "cancel")
            card_gate.set()
        elif point == "stream":
            await until(lambda: agent.held == 1)
            await _end(rig, client, session_id, question_id, "cancel")
        elif point == "started":
            await _end(rig, client, session_id, question_id, "cancel")
        await rig.settle()
        assert _reads(await rig.step(client, session_id, "req-1")) == CANCELED
        assert (await _call(rig))[0] == "canceled"
    assert [line for line in agent.log if line.startswith("CancelTask")] == [
        "CancelTask task-1"
    ]
    assert len(agent.messages) == (2 if point == "stream" else 1)
    assert not execution._running


async def test_a_cancel_after_the_answers_result_is_not_told(make_rig, caplog):
    rig = await make_rig(stub=_agent(_ask()))
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        end = CommitHold(rig.mongo, at="start", skip=1)
        await rig.reply(client, session_id, question["question_id"], text="Oslo")
        await end.wait()
        await _end(rig, client, session_id, question["question_id"], "cancel")
        end.release.set()
        await rig.settle()
        assert _reads(await rig.step(client, session_id, "req-1")) == CANCELED
    assert _dropped(caplog) == [("end", "lost")]
    assert rig.stub.canceled_task_ids == []


async def test_an_answer_waits_for_its_reply(make_rig):
    """Its task is known, and a reply at once could still show the old question."""
    rig = await make_rig(stub=_agent(_ask(), mode="send"))
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        await rig.reply(client, session_id, question["question_id"], text="Oslo")
        await rig.settle()
        assert _reads(await rig.step(client, session_id, "req-1")) == COMPLETED
    opening, answer = rig.stub.requests
    assert opening["params"]["configuration"] == {"returnImmediately": True}
    assert not answer["params"].get("configuration")


async def test_a_delete_leaves_the_tasks_of_ended_steps(make_rig):
    rig = await make_rig(stub=_agent(_ask()))
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        await rig.reply(client, session_id, question["question_id"], text="Oslo")
        await rig.settle()
        await _end(rig, client, session_id, question["question_id"], "delete")
        await rig.settle()
    assert rig.stub.canceled_task_ids == []


# -- time ----------------------------------------------------------------------


class _Clock(datetime):
    """The clock of the commits, which the test moves."""

    offset = timedelta()

    @classmethod
    def now(cls, tz=None):
        return datetime.now(tz) + cls.offset


@pytest.fixture
def clock(monkeypatch):
    _Clock.offset = timedelta()
    monkeypatch.setattr("events.log.datetime", _Clock)
    return _Clock


async def test_the_wait_does_not_use_the_time_limit(make_rig):
    rig = await make_rig(stub=_agent(_ask()))
    async with rig.client() as client:
        session_id, question = await rig.asked(client, time_limit_seconds=1)
        await asyncio.sleep(1.2)
        await rig.reply(client, session_id, question["question_id"], text="Oslo")
        await rig.settle()
        assert _reads(await rig.step(client, session_id, "req-1")) == COMPLETED
        (step,) = (await client.get(f"/sessions/{session_id}/steps")).json()["steps"]
        assert 0 <= step["duration_ms"] < 1000


async def test_the_duration_does_not_count_the_waits(make_rig, clock):
    """Two calls of 10 and 20 seconds, with waits before and between."""
    rig = await make_rig(stub=_agent(_ask()))
    call_ended = rig.step_path.sessions.call_ended
    worked = iter([10, 20])

    async def after_work(call, outcome):
        clock.offset += timedelta(seconds=next(worked))
        await call_ended(call, outcome)

    rig.step_path.sessions.call_ended = after_work
    async with rig.client() as client:
        await rig.rule(client, "ask")
        session_id = (await rig.send(client)).json()["session_id"]
        clock.offset += timedelta(seconds=1000)
        await rig.answer(client, session_id, "approve")
        await rig.settle()
        clock.offset += timedelta(seconds=2000)
        step = await rig.step(client, session_id, "req-1")
        await rig.reply(client, session_id, step["question"]["question_id"], text="Yes")
        await rig.settle()
        (step,) = (await client.get(f"/sessions/{session_id}/steps")).json()["steps"]
        assert step["duration_ms"] == pytest.approx(30_000, abs=2000)


async def test_nothing_left_ends_the_step(make_rig):
    rig = await make_rig(stub=_agent(_ask()))
    async with rig.client() as client:
        session_id, question = await rig.asked(client, time_limit_seconds=100)
        await rig.set_call(session_id, used_seconds=101)
        response = await rig.reply(
            client, session_id, question["question_id"], text="Oslo"
        )
        assert response.status_code == 200
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
        assert _reads(step) == ("failed", "time_limit_exceeded")
    assert rig.stub.send_count == 1
    assert rig.stub.canceled_task_ids == ["task-1"]


async def test_a_call_that_runs_over_after_the_answer(make_rig):
    rig, agent = await _held(make_rig)
    async with rig.client() as client:
        session_id, question = await rig.asked(client, time_limit_seconds=1)
        await rig.reply(client, session_id, question["question_id"], text="Oslo")
        await rig.settle()
        step = await rig.step(client, session_id, "req-1")
        assert _reads(step) == ("failed", "time_limit_exceeded")
    assert agent.log[-1] == "CancelTask task-1"
    assert len(agent.messages) == 2


async def test_an_old_timer_ends_nothing_of_a_later_question(make_rig, caplog):
    rig = await make_rig(stub=_agent(_ask("One?"), _ask("Two?")))
    async with rig.client() as client:
        session_id, first = await rig.asked(client)
        await rig.reply(client, session_id, first["question_id"], text="Yes")
        await rig.settle()
        await _end(rig, client, session_id, first["question_id"], "expiry")
        step = await rig.step(client, session_id, "req-1")
        assert (_reads(step), step["question"]["text"]) == (WAITING, "Two?")
    assert _dropped(caplog) == [] and rig.stub.canceled_task_ids == []


# -- a sign-in -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "state"),
    [
        (_spec(LOGIN), None),
        (_spec(LOGIN, DELETE), None),
        (_spec(LOGIN | {"prompt": 5}), None),
        (_spec(LOGIN, surprise=1), None),
        (_spec(LOGIN | {"interaction_kind": "questionnaire"}), None),
        (
            _spec(LOGIN | {"interaction_kind": "authChallenge", "answer_kind": "text"}),
            None,
        ),
        (None, SIGN_IN),
    ],
)
async def test_a_sign_ins_answer_is_kept_nowhere(make_rig, caplog, raw, state):
    caplog.set_level(logging.DEBUG)
    marker = "one-time-code-4711"
    kwargs = {} if state is None else {"state": state}
    ask = _ask("Open https://login.test/?token=abc", raw, **kwargs)
    rig = await make_rig(stub=_agent(ask))
    async with rig.client() as client:
        session_id, question = await rig.asked(client)
        question_id = question["question_id"]
        assert question["kind"] == "sign_in"
        assert "https://login.test/?token=abc" in question["text"]
        for body in (
            {"text": marker, "answer": "approve"},
            {"answer": marker},
            {"items": [{"item_id": "login", "value": marker}]},
            {"text": marker, marker: 1},
        ):
            refused = await rig.reply(client, session_id, question_id, **body)
            assert refused.status_code == 422 and marker not in refused.text
        response = await rig.reply(client, session_id, question_id, text=marker)
        assert response.status_code == 200 and marker not in response.text
        await rig.settle()
        late = await rig.reply(client, session_id, question_id, text=marker)
        assert late.status_code == 409 and marker not in late.text
        for path in ("", "/record", "/steps", "/steps/req-1"):
            read = await client.get(f"/sessions/{session_id}{path}")
            assert read.status_code == 200 and marker not in read.text
        (step,) = (await client.get(f"/sessions/{session_id}/steps")).json()["steps"]
        (asked,) = step["questions"]
        assert (asked["prompt_type"], asked["outcome"]) == ("sign_in", "answered")
        assert (asked["answers"], asked["answered_by"]) == ([], "client")
        assert marker not in json.dumps(await rig.frames(session_id))
    assert rig.stub.messages[1]["parts"] == [{"text": marker}]
    for name in rig.mongo.collections:
        assert marker not in repr(await _rows(rig, name)), name
    for record in caplog.records:
        # httpx and asyncio log no body either.
        assert marker not in repr(record.__dict__), record.name
        assert marker not in record.getMessage(), record.name


def test_the_repr_of_a_body_does_not_show_the_answer():
    for body in (
        SessionQuestionAnswer(text=ECHO),
        SessionQuestionAnswer(items=[{"item_id": "a", "value": ECHO}]),
    ):
        assert ECHO not in repr(body) and ECHO not in str(body)


# -- the owner's reads ---------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "body", "kind", "asked", "answers"),
    [
        (None, {"text": "Oslo"}, "information", [(None, "Hello")], [(None, "Oslo")]),
        (
            _spec(DAY, EXTRAS, SURE),
            {
                "items": [
                    _item("day", {"choice": "fri"}),
                    _item("extras", {"choices": ["wifi"], "other": "Tea"}),
                    _item("sure", False),
                ]
            },
            "information",
            [
                (None, "Hello"),
                ("Day", "Which day?"),
                (None, "Extras?"),
                (None, "Sure?"),
            ],
            [("Day", "fri"), ("Extras?", "wifi, Tea"), ("Sure?", "No")],
        ),
        (
            _spec(NOTE),
            {"items": []},
            "information",
            [(None, "Hello"), (None, "A note?")],
            [],
        ),
        (
            _spec(DELETE),
            {"answer": "approve"},
            "permission",
            [(None, "Hello\n\nDelete the branch?")],
            [(None, "Approve")],
        ),
        (
            _spec(DELETE),
            {"answer": "refuse"},
            "permission",
            [(None, "Hello\n\nDelete the branch?")],
            [(None, "Reject")],
        ),
    ],
)
async def test_the_owner_reads_the_question_and_its_answer(
    make_rig, raw, body, kind, asked, answers
):
    rig = await make_rig(stub=_agent(_ask("Hello", raw)))
    async with rig.client() as client:

        async def read() -> dict:
            path = f"/sessions/{session_id}/steps"
            (step,) = (await client.get(path)).json()["steps"]
            (question,) = step["questions"]
            return question

        session_id, question = await rig.asked(client)
        pending = await read()
        assert (pending["asked_by"], pending["prompt_type"]) == ("agent", kind)
        assert (pending["outcome"], pending["answers"]) == ("pending", [])
        assert (pending["resolved_at"], pending["answered_by"]) == (None, None)
        assert [(item["label"], item["text"]) for item in pending["items"]] == asked
        record = await rig.record(client, session_id)
        assert _reads(record) == WAITING
        assert (record["waiting_question"], record["paused_agent_id"]) == (None, None)
        (listed,) = (await client.get("/sessions")).json()["sessions"]
        assert listed["state"] == "waiting_on_client"

        await rig.reply(client, session_id, question["question_id"], **body)
        await rig.settle()
        ended = await read()
        assert (ended["outcome"], ended["answered_by"]) == ("answered", "client")
        assert ended["answered_by_client_id"] == record["client"]["client_id"]
        assert ended["resolved_at"] is not None
        assert [(a["label"], a["text"]) for a in ended["answers"]] == answers
