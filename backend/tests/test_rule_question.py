"""A rule that says ask: the Step waits, and the owner approves or rejects it."""

from __future__ import annotations

import asyncio
import json

import pytest
from pymongo.errors import ServerSelectionTimeoutError

from tests._step_rig import (
    AGENT_ID,
    AGENT_URL,
    CommitHold,
    HeldAgent,
    open_stream,
    streaming_stub,
    until,
)

WAITING = ("waiting_on_owner", None)
REJECTED = ("rejected", None)
CANCELED = ("failed", "canceled:client_canceled")
CLOSED = ("closed", None)


def _reads(step: dict) -> tuple[str, str | None]:
    return step["state"], step["reason"]


def _dropped(caplog) -> list[tuple[str, str]]:
    return [
        (r.change, r.why)
        for r in caplog.records
        if r.getMessage() == "step_write_dropped"
    ]


async def _asking(make_rig, **kwargs):
    """A rig whose rules ask for every agent."""
    rig = await make_rig(**kwargs)
    async with rig.client() as client:
        await rig.rule(client, "ask")
    return rig


async def _held(make_rig):
    agent = HeldAgent()
    rig = await _asking(make_rig, stub=agent.stub, transport=agent.transport)
    return rig, agent


async def _wait(rig, client, step_id: str = "req-1", **body) -> str:
    """Send a Step that waits for the owner; its Session."""
    response = await rig.send(client, step_id, **body)
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "waiting_on_owner"
    return response.json()["session_id"]


async def _questions(rig, client, session_id: str) -> dict[str, list[dict]]:
    """Each Step's Questions as the owner reads them."""
    response = await client.get(f"/sessions/{session_id}/steps")
    assert response.status_code == 200, response.text
    return {s["step_id"]: s["questions"] for s in response.json()["steps"]}


async def _stored(rig) -> list[tuple[str, str | None]]:
    rows = await rig.mongo.collection("core_questions").find({})
    return [(row["status"], row["answer"]) for row in rows]


def _untouched(rig) -> bool:
    return rig.stub.card_requests == [] and rig.stub.requests == []


# -- the ask -------------------------------------------------------------------


async def test_an_ask_waits_and_the_client_sees_only_that(make_rig):
    rig = await _asking(make_rig)
    async with rig.client() as client:
        receipt = await rig.send(client, text="Fix the login bug")
        (rule,) = (await rig.rules.list_rules()).rules
        session_id = receipt.json()["session_id"]
        step = await client.get(f"/sessions/{session_id}/steps/req-1")
        session = await client.get(f"/sessions/{session_id}")
        frames = await rig.frames(session_id)

        assert receipt.json()["state"] == "waiting_on_owner"
        assert _reads(step.json()) == WAITING
        assert step.json()["error"] is None
        assert _reads(session.json()) == WAITING
        assert _reads(session.json()["history"][0]) == WAITING
        (frame,) = frames
        assert _reads(frame) == WAITING
        waiting = (await rig.record(client, session_id))["waiting_question"]
        for read in (receipt.text, step.text, session.text, json.dumps(frames)):
            assert "Allow this call" not in read
            assert waiting["question_id"] not in read
            assert "question" not in read.replace("agent_questions", "")
    assert _untouched(rig)
    assert await rig.mongo.collection("core_agent_calls").find({}) == []
    (stored,) = await rig.mongo.collection("core_steps").find({})
    assert (stored["state"], stored["call_id"]) == ("waiting_on_owner", None)
    assert stored["rule_id"] == rule.rule_id


async def test_the_owner_reads_the_pending_question(make_rig):
    rig = await _asking(make_rig)
    rig.registry.add(name="Coder", skills=[{"id": "fix", "name": "Fix"}])
    async with rig.client() as client:
        session_id = await _wait(rig, client, text="Fix the\n\tlogin bug")
        record = await rig.record(client, session_id)
        assert _reads(record) == WAITING
        assert record["paused_agent_id"] == AGENT_ID
        waiting = record["waiting_question"]
        assert waiting == {
            "question_id": waiting["question_id"],
            "step_id": "req-1",
            "asked_at": waiting["asked_at"],
            "text": "Allow this call to Coder - Fix?\n\nFix the\n\tlogin bug",
        }
        assert waiting["asked_at"].endswith("Z")
        assert await _questions(rig, client, session_id) == {
            "req-1": [
                {
                    "question_id": waiting["question_id"],
                    "asked_by": "system",
                    "prompt_type": "approval",
                    "asked_at": waiting["asked_at"],
                    "items": [
                        {"label": None, "text": "Allow this call to Coder - Fix?"}
                    ],
                    "outcome": "pending",
                    "resolved_at": None,
                    "answers": [],
                    "replies": [],
                    "answered_by": None,
                    "answered_by_client_id": None,
                    "answered_by_person": None,
                }
            ]
        }


@pytest.mark.parametrize(
    ("skills", "skill_id", "label"),
    [
        ([], None, "Coder"),
        ([{"id": "fix", "name": "Fix"}], None, "Coder - Fix"),
        ([{"id": "fix", "name": "Fix"}], "fix", "Coder - Fix"),
        # The card does not list it: the owner reads the id the client wrote.
        ([{"id": "fix", "name": "Fix"}], "deploy", "Coder - deploy"),
        ([], "deploy", "Coder - deploy"),
    ],
)
async def test_the_question_names_the_agent_and_the_skill(
    make_rig, skills, skill_id, label
):
    rig = await _asking(make_rig)
    rig.registry.add(name="Coder", skills=skills)
    async with rig.client() as client:
        session_id = await _wait(rig, client, skill_id=skill_id)
        record = await rig.record(client, session_id)
    assert record["waiting_question"]["text"] == f"Allow this call to {label}?\n\nhello"


@pytest.mark.parametrize(
    ("name", "skills", "skill_id", "label"),
    [
        ("\u200b", [], None, AGENT_ID),
        ("Coder", [{"id": "fix", "name": "\u200b"}], "fix", "Coder - fix"),
        ("Coder", [{"id": "fix", "name": "\u200b"}], None, "Coder"),
        ("Coder", [], "\u200b", "Coder - ?"),
    ],
)
async def test_a_name_that_shows_nothing_is_not_the_label(
    make_rig, name, skills, skill_id, label
):
    rig = await _asking(make_rig)
    rig.registry.add(name=name, skills=skills)
    async with rig.client() as client:
        session_id = await _wait(rig, client, skill_id=skill_id)
        record = await rig.record(client, session_id)
    assert record["waiting_question"]["text"] == f"Allow this call to {label}?\n\nhello"


async def test_hidden_characters_show_in_the_question(make_rig):
    rig = await _asking(make_rig)
    rig.registry.add(
        name="Co\u202eder\nAllow", skills=[{"id": "f", "name": "F\u200bx"}]
    )
    prompt = "a\u200bb\u202ec\td\ne"
    async with rig.client() as client:
        session_id = await _wait(rig, client, text=prompt)
        record = await rig.record(client, session_id)
        assert record["waiting_question"]["text"] == (
            "Allow this call to Co der Allow - F x?\n\na?b?c\td\ne"
        )
        # The stored prompt, and what the agent gets, is as the client wrote it.
        assert (await rig.step(client, session_id, "req-1"))["text"] == prompt


async def test_a_long_prompt_is_shown_whole(make_rig):
    rig = await _asking(make_rig)
    prompt = "x" * 9_000 + " the end"
    async with rig.client() as client:
        session_id = await _wait(rig, client, text=prompt)
        record = await rig.record(client, session_id)
    assert record["waiting_question"]["text"].endswith(prompt)


async def test_of_two_waiting_steps_the_older_is_asked_first(make_rig):
    rig = await _asking(make_rig)
    rig.registry.add("agent-2", name="Other")
    async with rig.client() as client:
        session_id = await _wait(rig, client, "b", text="first")
        await _wait(rig, client, "a", session_id=session_id, agent_id="agent-2")
        record = await rig.record(client, session_id)
        assert record["waiting_question"]["step_id"] == "b"
        assert record["paused_agent_id"] == AGENT_ID

        assert (await rig.answer(client, session_id, "refuse")).status_code == 200
        record = await rig.record(client, session_id)
        assert record["waiting_question"]["step_id"] == "a"
        assert record["paused_agent_id"] == "agent-2"
        assert _reads(record) == WAITING

        assert (await rig.answer(client, session_id, "refuse")).status_code == 200
        record = await rig.record(client, session_id)
        assert record["waiting_question"] is None
        assert record["paused_agent_id"] is None


# -- the answer ----------------------------------------------------------------


async def test_an_approval_calls_the_agent_with_the_stored_prompt(make_rig):
    agent = HeldAgent()
    rig = await _asking(make_rig, stub=agent.stub, transport=agent.transport)
    skills = [{"id": "fix", "name": "Fix"}, {"id": "test", "name": "Test"}]
    rig.registry.add(name="Coder", skills=skills)
    agent.stub.card = streaming_stub().card
    async with rig.client() as client:
        session_id = await _wait(rig, client, text="Fix it")
        question_id = (await rig.record(client, session_id))["waiting_question"][
            "question_id"
        ]
        # The wait is long enough to see that nothing counts it.
        await asyncio.sleep(0.05)
        response = await rig.answer(client, session_id, "approve")
        assert response.status_code == 200, response.text
        assert response.json() == {
            "session_id": session_id,
            "question_id": question_id,
            "answer": "approve",
            "status": "accepted",
        }
        await until(lambda: agent.held == 1)
        assert _reads(await rig.step(client, session_id, "req-1")) == ("working", None)
        active = (await rig.record(client, session_id))["last_activity_at"]
        agent.release.set()
        await rig.settle()

        waiting, working, completed = await rig.frames(session_id)
        assert [f["state"] for f in (waiting, working, completed)] == [
            "waiting_on_owner",
            "working",
            "completed",
        ]
        assert waiting["at"] < working["at"] <= completed["at"]
        assert completed["sent_at"] == waiting["at"]
        ((question,),) = (await _questions(rig, client, session_id)).values()
        assert question["outcome"] == "answered"
        assert question["answers"] == [{"label": None, "text": "Approve"}]
        assert question["answered_by"] == "owner"
        assert question["resolved_at"] is not None
        (step,) = (await client.get(f"/sessions/{session_id}/steps")).json()["steps"]
        assert step["started_at"] == working["at"]
        assert active == working["at"]
    (call,) = await rig.mongo.collection("core_agent_calls").find({})
    assert (call["state"], call["agent_url"]) == ("done", AGENT_URL)
    assert not rig.step_path.execution._running


async def test_the_agent_gets_the_prompt_and_the_skill_of_the_step(make_rig):
    from tests._step_rig import card

    skills = [
        {"id": "fix", "name": "Fix", "description": "", "tags": []},
        {"id": "test", "name": "Test", "description": "", "tags": []},
    ]
    stub = streaming_stub(card=card(capabilities={"streaming": True}, skills=skills))
    rig = await _asking(make_rig, stub=stub)
    rig.registry.add(skills=skills)
    async with rig.client() as client:
        session_id = await _wait(rig, client, text="Fix it", skill_id="test")
        await rig.answer(client, session_id)
        assert (await rig.ended(client, session_id, "req-1"))["state"] == "completed"
    (sent,) = [r for r in stub.requests if r["method"] == "SendStreamingMessage"]
    assert sent["params"]["message"]["parts"][0]["text"] == "Fix it"
    assert "test" in json.dumps(sent["params"])


async def test_the_owners_wait_does_not_count_for_the_time_limit(make_rig):
    rig = await _asking(make_rig, time_limit=0.2)
    async with rig.client() as client:
        session_id = await _wait(rig, client, time_limit_seconds=1)
        await asyncio.sleep(0.3)
        await rig.answer(client, session_id)
        assert (await rig.ended(client, session_id, "req-1"))["state"] == "completed"
        (step,) = (await client.get(f"/sessions/{session_id}/steps")).json()["steps"]
        assert step["duration_ms"] < 300


async def test_the_steps_own_time_limit_bounds_the_approved_call(make_rig):
    rig, _agent = await _held(make_rig)
    async with rig.client() as client:
        session_id = await _wait(rig, client, time_limit_seconds=1)
        await rig.answer(client, session_id)
        step = await rig.ended(client, session_id, "req-1")
        assert _reads(step) == ("failed", "time_limit_exceeded")
        await rig.settle()


async def test_a_rejection_ends_the_step_and_the_session_goes_on(make_rig):
    rig = await _asking(make_rig)
    async with rig.client() as client:
        session_id = await _wait(rig, client)
        response = await rig.answer(client, session_id, "refuse")
        assert response.status_code == 200, response.text
        assert response.json()["answer"] == "refuse"
        step = await rig.step(client, session_id, "req-1")
        assert _reads(step) == REJECTED
        assert step["error"] is None and step["reply"] is None
        waiting, rejected = await rig.frames(session_id)
        assert _reads(rejected) == REJECTED and rejected["error"] is None
        ((question,),) = (await _questions(rig, client, session_id)).values()
        assert question["outcome"] == "answered"
        assert question["answers"] == [{"label": None, "text": "Reject"}]
        assert _untouched(rig)

        second = await _wait(rig, client, "req-2", session_id=session_id)
        assert second == session_id
        await rig.answer(client, session_id)
        assert (await rig.ended(client, session_id, "req-2"))["state"] == "completed"
    assert rig.stub.send_count == 1


@pytest.mark.parametrize("second", ["approve", "refuse"])
@pytest.mark.parametrize("first", ["approve", "refuse"])
async def test_of_two_answers_at_once_one_commits(make_rig, caplog, first, second):
    rig, agent = await _held(make_rig)
    async with rig.client() as client:
        session_id = await _wait(rig, client)
        question_id = (await rig.record(client, session_id))["waiting_question"][
            "question_id"
        ]
        late = CommitHold(rig.mongo, at="start")
        losing = asyncio.create_task(
            rig.answer(client, session_id, second, question_id)
        )
        await late.wait()
        assert (
            await rig.answer(client, session_id, first, question_id)
        ).status_code == 200
        late.release.set()
        lost = await losing
        assert lost.status_code == 409, lost.text
        assert lost.json()["detail"]["code"] == "question_not_pending"
        # A repeated answer is refused too, also the one that won.
        for answer in (first, second):
            again = await rig.answer(client, session_id, answer, question_id)
            assert again.status_code == 409
            assert again.json()["detail"]["code"] == "question_not_pending"
        agent.release.set()
        await rig.settle()
        state = (await rig.step(client, session_id, "req-1"))["state"]
        assert state == ("completed" if first == "approve" else "rejected")
    assert _dropped(caplog) == [("answer", "lost")]
    assert agent.stub.send_count == (1 if first == "approve" else 0)
    assert await _stored(rig) == [("answered", first)]
    assert not rig.step_path.execution._running


# -- the agent at the approval ---------------------------------------------------


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ("gone", "agent_not_found"),
        ("inactive", "agent_unavailable"),
        ("out_of_subnet", "agent_unavailable"),
        ("no_subnet", "subnet_not_found"),
    ],
)
async def test_an_agent_that_a_send_would_refuse_fails_the_step(make_rig, change, code):
    from types import SimpleNamespace

    from tests.conftest import LOCAL_TEST_USER

    rig = await _asking(make_rig)
    group = SimpleNamespace(owner_id=LOCAL_TEST_USER.user_id, agents=[AGENT_ID])
    rig.groups.groups["net"] = group
    async with rig.client() as client:
        session_id = await _wait(rig, client, subnet_id="net")
        if change == "gone":
            rig.registry.agents.clear()
        elif change == "inactive":
            rig.registry.add(status="inactive")
        elif change == "out_of_subnet":
            group.agents = []
        else:
            rig.groups.groups.clear()
        response = await rig.answer(client, session_id)
        assert response.status_code == 200, response.text
        step = await rig.step(client, session_id, "req-1")
        assert _reads(step) == ("failed", code)
        assert step["error"]["code"] == code and step["error"]["message"]
        waiting, failed = await rig.frames(session_id)
        assert failed["error"] == step["error"]
        ((question,),) = (await _questions(rig, client, session_id)).values()
        assert question["answers"] == [{"label": None, "text": "Approve"}]
    assert _untouched(rig)
    assert await _stored(rig) == [("answered", "approve")]
    assert await rig.mongo.collection("core_agent_calls").find({}) == []


async def test_a_changed_address_is_the_one_called(make_rig):
    from tests._step_rig import card

    moved = "http://moved.test"
    stub = streaming_stub(card=card(url=moved, capabilities={"streaming": True}))
    rig = await _asking(make_rig, stub=stub)
    async with rig.client() as client:
        session_id = await _wait(rig, client)
        rig.registry.add(url=moved)
        await rig.answer(client, session_id)
        await rig.settle()
    (call,) = await rig.mongo.collection("core_agent_calls").find({})
    assert call["agent_url"] == moved


async def test_a_failed_lookup_read_is_503_and_the_step_waits(make_rig):
    rig = await _asking(make_rig)
    async with rig.client() as client:
        session_id = await _wait(rig, client)
        listed = rig.registry.list_visible_agents

        async def down(**kwargs):
            raise ServerSelectionTimeoutError("store down at mongo.internal")

        rig.registry.list_visible_agents = down
        response = await rig.answer(client, session_id)
        assert response.status_code == 503, response.text
        assert response.json()["detail"]["code"] == "step_store_unavailable"
        assert "mongo.internal" not in response.text
        assert _reads(await rig.step(client, session_id, "req-1")) == WAITING
        rig.registry.list_visible_agents = listed
        assert (await rig.answer(client, session_id)).status_code == 200
        assert (await rig.ended(client, session_id, "req-1"))["state"] == "completed"


@pytest.mark.parametrize("answer", ["approve", "refuse"])
async def test_a_failed_answer_commit_is_503_and_the_step_waits(
    make_rig, caplog, answer
):
    rig = await _asking(make_rig)
    async with rig.client() as client:
        session_id = await _wait(rig, client)
        rig.mongo.fail_commit = RuntimeError("store down at mongo.internal")
        response = await rig.answer(client, session_id, answer)
        assert response.status_code == 503, response.text
        assert response.json()["detail"]["code"] == "step_store_unavailable"
        assert "mongo.internal" not in response.text + caplog.text
        assert _reads(await rig.step(client, session_id, "req-1")) == WAITING
        assert not rig.step_path.execution._running
        assert len(await rig.frames(session_id)) == 1
    assert _dropped(caplog) == [("answer", "failed")]
    assert _untouched(rig)
    assert await _stored(rig) == [("pending", None)]


@pytest.mark.parametrize("change", ["deny", "deleted"])
async def test_a_rule_changed_during_the_wait_changes_nothing(make_rig, change):
    rig = await make_rig()
    async with rig.client() as client:
        rule_id = await rig.rule(client, "ask")
        session_id = await _wait(rig, client)
        if change == "deny":
            body = {"agent_id": None, "answer": "deny", "enabled": True}
            changed = await client.put(f"/rules/{rule_id}", json=body)
            assert changed.status_code == 200
        else:
            await client.delete(f"/rules/{rule_id}")
        assert _reads(await rig.step(client, session_id, "req-1")) == WAITING
        await rig.answer(client, session_id)
        assert (await rig.ended(client, session_id, "req-1"))["state"] == "completed"


# -- the route -------------------------------------------------------------------


async def test_only_the_signed_in_owner_answers(make_rig, monkeypatch):
    from tests.fakes.account import sign_out

    rig = await _asking(make_rig)
    robot = await rig.clients.create("Robot")
    async with rig.client(token=robot.token) as other:
        session_id = await _wait(rig, other)
        question_id = (await rig.record(other, session_id))["waiting_question"][
            "question_id"
        ]
        sign_out(rig.app, monkeypatch)
        async with rig.client() as nobody:
            for caller in (nobody, other):
                response = await rig.answer(caller, session_id, "approve", question_id)
                assert response.status_code == 401, response.text
    assert _untouched(rig)


async def test_unknown_sessions_and_questions_are_404(make_rig):
    rig = await _asking(make_rig)
    async with rig.client() as client:
        first = await _wait(rig, client, "a")
        second = await _wait(rig, client, "b")
        theirs = (await rig.record(client, second))["waiting_question"]["question_id"]
        for session_id, question_id, code in (
            ("nope", theirs, "session_not_found"),
            (first, "nope", "question_not_found"),
            (first, theirs, "question_not_found"),
        ):
            response = await rig.answer(client, session_id, "approve", question_id)
            assert response.status_code == 404, response.text
            detail = response.json()["detail"]
            assert detail["code"] == code
            assert (detail["session_id"], detail["question_id"]) == (
                session_id,
                question_id,
            )
    assert await _stored(rig) == [("pending", None)] * 2


@pytest.mark.parametrize(
    ("body", "fields"),
    [
        ({"answer": "secret-word"}, ["answer"]),
        ({"answer": True}, ["answer"]),
        ({}, ["answer"]),
        ({"answer": "approve", "secret-word": 1}, ["body"]),
        ({"answer": "approve", "items": []}, ["body"]),
        (["secret-word"], ["body"]),
    ],
)
async def test_a_bad_answer_is_422_without_an_echo(make_rig, body, fields):
    rig = await _asking(make_rig)
    async with rig.client() as client:
        session_id = await _wait(rig, client)
        question_id = (await rig.record(client, session_id))["waiting_question"][
            "question_id"
        ]
        response = await client.post(
            f"/sessions/{session_id}/record/questions/{question_id}/answer", json=body
        )
        assert response.status_code == 422, response.text
        assert response.json()["detail"]["code"] == "invalid_request"
        assert response.json()["detail"]["fields"] == fields
        assert "secret-word" not in response.text
        assert _reads(await rig.step(client, session_id, "req-1")) == WAITING


# -- a restart ---------------------------------------------------------------------


async def test_a_waiting_step_survives_a_restart(make_rig):
    rig = await _asking(make_rig)
    async with rig.client() as client:
        session_id = await _wait(rig, client)
        waiting = (await rig.record(client, session_id))["waiting_question"]
        await rig.restart()
        assert _reads(await rig.step(client, session_id, "req-1")) == WAITING
        assert (await rig.record(client, session_id))["waiting_question"] == waiting
        assert (await rig.answer(client, session_id)).status_code == 200
        assert (await rig.ended(client, session_id, "req-1"))["state"] == "completed"
    assert rig.stub.send_count == 1


async def test_a_stop_after_the_approvals_commit_fails_the_step_at_the_start(make_rig):
    rig = await _asking(make_rig)
    async with rig.client() as client:
        session_id = await _wait(rig, client)
        approval = CommitHold(rig.mongo, at="committed")
        answering = asyncio.create_task(rig.answer(client, session_id))
        await approval.wait()
        await rig.step_path.execution.stop()
        approval.release.set()
        assert (await answering).status_code == 200
        await rig.restart()
        step = await rig.step(client, session_id, "req-1")
        assert _reads(step) == ("failed", "interrupted")
    assert _untouched(rig)


# -- the owner's list ---------------------------------------------------------------


async def test_the_list_shows_waiting_sessions_past_the_newest(make_rig, monkeypatch):
    from session import service as session_service

    monkeypatch.setattr(session_service, "LIST_LIMIT", 2)
    rig = await _asking(make_rig)
    robot = await rig.clients.create("Robot")
    async with rig.client() as client, rig.client(token=robot.token) as other:
        oldest = await _wait(rig, other, "a")
        older = await _wait(rig, client, "b")
        idle = [await rig.open(client, f"idle-{n}") for n in range(2)]
        listed = (await client.get("/sessions")).json()
        rows = [row["session_id"] for row in listed["sessions"]]
        assert rows == [oldest, older, idle[1], idle[0]]
        assert listed["has_more"] is True
        assert listed["sessions"][0]["state"] == "waiting_on_owner"
        assert listed["sessions"][0]["paused_agent_id"] == AGENT_ID
        assert listed["sessions"][2]["paused_agent_id"] is None

        # Through the client filter, and once when it is among the newest.
        theirs = await client.get("/sessions", params={"client_id": robot.client_id})
        assert [r["session_id"] for r in theirs.json()["sessions"]] == [oldest]
        mine = await client.get("/sessions", params={"client_id": "no_token"})
        assert [r["session_id"] for r in mine.json()["sessions"]] == [
            older,
            idle[1],
            idle[0],
        ]


# -- cancel, close and delete of a waiting Step ---------------------------------------


async def _cancel(client, session_id: str, step_id: str = "req-1"):
    return await client.post(f"/sessions/{session_id}/steps/{step_id}/cancel")


async def test_a_cancel_ends_a_waiting_step_and_its_question(make_rig, caplog):
    rig = await _asking(make_rig)
    async with rig.client() as client:
        session_id = await _wait(rig, client)
        step = (await _cancel(client, session_id)).json()
        assert _reads(step) == CANCELED and step["error"] is None
        assert await rig.step(client, session_id, "req-1") == step
        assert [_reads(f) for f in await rig.frames(session_id)] == [WAITING, CANCELED]
        ((question,),) = (await _questions(rig, client, session_id)).values()
        assert (question["outcome"], question["answers"]) == ("canceled", [])
        assert question["answered_by"] is None
        assert question["resolved_at"] is not None
        assert (await rig.record(client, session_id))["waiting_question"] is None
    assert _untouched(rig)
    assert await _stored(rig) == [("canceled", None)]
    assert _dropped(caplog) == []


async def test_a_close_ends_running_and_waiting_steps(make_rig, caplog):
    rig, agent = await _held(make_rig)
    async with rig.client() as client:
        session_id = await _wait(rig, client, "a")
        await rig.answer(client, session_id)
        await until(lambda: agent.held == 1)
        await _wait(rig, client, "b", session_id=session_id)
        assert (await client.post(f"/sessions/{session_id}/close")).status_code == 200
        await rig.settle()
        for step_id in ("a", "b"):
            assert _reads(await rig.step(client, session_id, step_id)) == CLOSED
        record = await rig.record(client, session_id)
        assert record["status"] == "closed" and record["waiting_question"] is None
    assert agent.log == ["stream_closed", "CancelTask task-1"]
    assert await _stored(rig) == [("answered", "approve"), ("canceled", None)]
    assert _dropped(caplog) == []


async def test_a_delete_leaves_no_question(make_rig):
    rig = await _asking(make_rig)
    async with rig.client() as client:
        session_id = await _wait(rig, client, "a")
        await rig.answer(client, session_id, "refuse")
        await _wait(rig, client, "b", session_id=session_id)
        other = await _wait(rig, client, "c")
        assert (await client.delete(f"/sessions/{session_id}")).status_code == 200
        rows = await rig.mongo.collection("core_questions").find({})
        assert [row["session_id"] for row in rows] == [other]


def _stops(client, session_id: str, stop: str):
    """The request that stops the waiting Step, and what its Step then reads."""
    path = f"/sessions/{session_id}"
    return {
        "cancel": lambda: _cancel(client, session_id),
        "close": lambda: client.post(f"{path}/close"),
        "delete": lambda: client.delete(path),
    }[stop]


@pytest.mark.parametrize("stop", ["cancel", "close", "delete"])
async def test_a_stop_before_the_approval_commits_wins(make_rig, caplog, stop):
    rig = await _asking(make_rig)
    async with rig.client() as client:
        session_id = await _wait(rig, client)
        question_id = (await rig.record(client, session_id))["waiting_question"][
            "question_id"
        ]
        approval = CommitHold(rig.mongo, at="start")
        answering = asyncio.create_task(rig.answer(client, session_id))
        await approval.wait()
        assert (await _stops(client, session_id, stop)()).status_code == 200
        approval.release.set()
        response = await answering
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == "question_not_pending"
        assert _dropped(caplog) == [("answer", "lost")]
        assert not rig.step_path.execution._running
        late = await rig.answer(client, session_id, "approve", question_id)
        if stop == "delete":
            assert late.status_code == 404
            assert late.json()["detail"]["code"] == "session_not_found"
            for name in ("core_sessions", "core_steps", "core_questions"):
                assert await rig.mongo.collection(name).find({}) == []
            for name in ("core_agent_calls", "core_events", "core_event_seq"):
                assert await rig.mongo.collection(name).find({}) == []
        else:
            assert late.status_code == 409
            step = await rig.step(client, session_id, "req-1")
            assert _reads(step) == (CANCELED if stop == "cancel" else CLOSED)
            assert await _stored(rig) == [("canceled", None)]
    assert _untouched(rig)


@pytest.mark.parametrize("stop", ["cancel", "close", "delete"])
async def test_a_stop_after_the_approval_committed_stops_the_call(
    make_rig, caplog, stop
):
    """The stop read a waiting Step; the approval then started its call."""
    rig, agent = await _held(make_rig)
    async with rig.client() as client:
        session_id = await _wait(rig, client)
        late = CommitHold(rig.mongo, at="start")
        stopping = asyncio.create_task(_stops(client, session_id, stop)())
        await late.wait()
        assert (await rig.answer(client, session_id)).status_code == 200
        await until(lambda: agent.held == 1)
        late.release.set()
        response = await stopping
        assert response.status_code == 200, response.text
        await rig.settle()
        if stop != "delete":
            step = await rig.step(client, session_id, "req-1")
            assert _reads(step) == (CANCELED if stop == "cancel" else CLOSED)
            assert len(await rig.frames(session_id)) == 3
            assert await _stored(rig) == [("answered", "approve")]
    assert agent.log == ["stream_closed", "CancelTask task-1"]
    assert _dropped(caplog) == []


async def test_a_rejection_that_commits_before_the_cancel_wins(make_rig, caplog):
    rig = await _asking(make_rig)
    async with rig.client() as client:
        session_id = await _wait(rig, client)
        late = CommitHold(rig.mongo, at="start")
        canceling = asyncio.create_task(_cancel(client, session_id))
        await late.wait()
        await rig.answer(client, session_id, "refuse")
        late.release.set()
        assert _reads((await canceling).json()) == REJECTED
        assert len(await rig.frames(session_id)) == 2
    assert _dropped(caplog) == [("cancel", "lost")]


async def test_a_cancel_between_the_approvals_commit_and_its_start(make_rig, caplog):
    rig = await _asking(make_rig)
    async with rig.client() as client:
        session_id = await _wait(rig, client)
        approval = CommitHold(rig.mongo, at="committed")
        answering = asyncio.create_task(rig.answer(client, session_id))
        await approval.wait()
        step = (await _cancel(client, session_id)).json()
        assert _reads(step) == CANCELED
        approval.release.set()
        assert (await answering).status_code == 200
        await rig.settle()
        assert await rig.step(client, session_id, "req-1") == step
    assert _untouched(rig)
    (line,) = [r for r in caplog.records if r.getMessage() == "step_call_not_started"]
    assert line.reason == "stopped"


async def test_a_cancel_that_a_delete_beats_creates_nothing(make_rig, caplog):
    rig = await _asking(make_rig)
    async with rig.client() as client:
        session_id = await _wait(rig, client)
        late = CommitHold(rig.mongo, at="start")
        canceling = asyncio.create_task(_cancel(client, session_id))
        await late.wait()
        assert (await client.delete(f"/sessions/{session_id}")).status_code == 200
        late.release.set()
        response = await canceling
        assert response.status_code == 404
        assert response.json()["detail"]["code"] == "session_not_found"
    for name, collection in rig.mongo.collections.items():
        if name.startswith("core_"):
            assert collection.rows == [], name
    assert _dropped(caplog) == [("cancel", "lost")]


async def test_a_stream_open_during_the_wait_gets_the_approval(make_rig):
    rig = await _asking(make_rig)
    async with rig.client() as client:
        session_id = await _wait(rig, client)
        reader = await open_stream(rig, session_id)
        assert (await reader.event())["data"]["state"] == "waiting_on_owner"
        await rig.answer(client, session_id)
        assert (await reader.event())["data"]["state"] == "working"
        assert (await reader.event())["data"]["state"] == "completed"
        await reader.close()
