"""The owner's check rules on a send: allow calls the agent, deny stores a
``denied`` Step. ``ask`` is in ``test_rule_question.py``."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from pymongo.errors import ServerSelectionTimeoutError

from tests._step_rig import AGENT_ID

BACKEND = Path(__file__).resolve().parents[1]
CORE = ("core_sessions", "core_steps", "core_agent_calls", "core_events")


def denied_by(rule_id: str) -> str:
    return f"The owner's check rule {rule_id} denied this agent call."


async def _count(rig, name: str) -> int:
    return len(await rig.mongo.collection(name).find({}))


@pytest.mark.parametrize("rules", ["none", "no_match", "off", "allow"])
async def test_an_allowed_send_is_called_and_asks_nothing(make_rig, rules):
    rig = await make_rig()
    async with rig.client() as client:
        if rules == "no_match":
            await rig.rule(client, "deny", agent_id="another")
        elif rules == "off":
            await rig.rule(client, "deny", enabled=False)
            await rig.rule(client, "ask", agent_id=AGENT_ID, enabled=False)
        elif rules == "allow":
            await rig.rule(client, "allow", agent_id=AGENT_ID)
            await rig.rule(client, "deny")
        receipt = (await rig.send(client)).json()
        assert receipt["state"] == "working"
        step = await rig.ended(client, receipt["session_id"], "req-1")
        assert (step["state"], step["reply"]) == ("completed", "done")
        frames = await rig.frames(receipt["session_id"])
        assert [f["state"] for f in frames] == ["working", "completed"]
    assert rig.stub.send_count == 1
    assert await _count(rig, "core_questions") == 0
    (stored,) = await rig.mongo.collection("core_steps").find({})
    assert stored["rule_id"] is None


@pytest.mark.parametrize("opens", [True, False])
async def test_a_denied_send_stores_a_denied_step_and_no_call(make_rig, opens):
    rig = await make_rig()
    async with rig.client() as client:
        rule_id = await rig.rule(client, "deny", agent_id=AGENT_ID)
        body = {} if opens else {"session_id": await rig.open(client)}
        response = await rig.send(client, **body)
        assert response.status_code == 200, response.text
        receipt = response.json()
        session_id = receipt["session_id"]
        assert receipt["state"] == "denied"
        status, taken = ("created", "Created.") if opens else ("accepted", "Received.")
        assert receipt["status"] == status
        # No answer will come, so the receipt does not say to look for one.
        assert receipt["message"] == f"{taken} A check rule denied the agent call."

        step = await rig.step(client, session_id, "req-1")
        assert (step["state"], step["reason"]) == ("denied", denied_by(rule_id))
        assert step["error"] is None and step["reply"] is None
        assert step["replied_at"] is None
        (frame,) = await rig.frames(session_id)
        assert (frame["state"], frame["reason"]) == ("denied", denied_by(rule_id))
        assert frame["client_request_id"] == frame["step_id"] == "req-1"
        assert frame["text"] == "hello" and frame["error"] is None

        session = (await client.get(f"/sessions/{session_id}")).json()
        assert (session["state"], session["reason"]) == ("denied", denied_by(rule_id))
        (entry,) = session["history"]
        assert (entry["state"], entry["reason"]) == ("denied", denied_by(rule_id))
        record = await rig.record(client, session_id)
        assert (record["state"], record["reason"]) == ("denied", denied_by(rule_id))
        assert record["waiting_question"] is None
        (listed,) = (await client.get("/sessions")).json()["sessions"]
        assert listed["state"] == "denied" and listed["paused_agent_id"] is None

        steps = (await client.get(f"/sessions/{session_id}/steps")).json()["steps"]
        assert steps[0]["state"] == "denied"
        assert steps[0]["reason"] == denied_by(rule_id)
        assert steps[0]["questions"] == []
        assert steps[0]["finished_at"] == frame["at"] == steps[0]["sent_at"]
        assert steps[0]["started_at"] is None and steps[0]["duration_ms"] is None

        # A cancel returns the ended Step as it reads.
        canceled = await client.post(f"/sessions/{session_id}/steps/req-1/cancel")
        assert canceled.json() == step

        # The next Step, to an agent the rules allow, runs.
        rig.registry.add("agent-2", name="Other")
        await rig.send(client, "req-2", session_id=session_id, agent_id="agent-2")
        assert (await rig.ended(client, session_id, "req-2"))["state"] == "completed"
    assert rig.stub.send_count == 1 and len(rig.stub.card_requests) == 1
    assert await _count(rig, "core_agent_calls") == 1
    assert await _count(rig, "core_questions") == 0


async def test_unreadable_rules_store_and_send_nothing(make_rig, caplog):
    rig = await make_rig()
    async with rig.client() as client:
        rules = rig.mongo.collection("rules")
        find = rules.find

        async def down(*args, **kwargs):
            raise ServerSelectionTimeoutError("store down at mongo.internal")

        rules.find = down
        response = await rig.send(client)
        assert response.status_code == 503, response.text
        assert response.json()["detail"]["code"] == "step_store_unavailable"
        assert "mongo.internal" not in response.text + caplog.text
        assert "step_read_failed" in caplog.text
        for name in (*CORE, "core_questions"):
            assert await _count(rig, name) == 0, name
        assert rig.stub.card_requests == []

        rules.find = find
        receipt = (await rig.send(client)).json()
        assert receipt["status"] == "created"
        step = await rig.ended(client, receipt["session_id"], "req-1")
        assert step["state"] == "completed"


async def test_a_damaged_rule_stores_and_sends_nothing(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        await rig.rule(client, "deny")
        rig.mongo.collection("rules").rows[0]["answer"] = "maybe"
        response = await rig.send(client)
        assert response.status_code == 500
    for name in CORE:
        assert await _count(rig, name) == 0, name
    assert rig.stub.card_requests == []


async def test_a_refused_lookup_is_answered_before_the_rules(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        await rig.rule(client, "deny")
        response = await rig.send(client, agent_id="unknown")
        assert response.status_code == 404
        assert response.json()["detail"]["code"] == "agent_not_found"


@pytest.mark.parametrize("first", ["deny", "ask", "refused"])
async def test_a_repeated_request_id_does_not_read_the_rules_again(make_rig, first):
    rig = await make_rig()
    state = {"deny": "denied", "ask": "waiting_on_owner", "refused": "rejected"}[first]
    async with rig.client() as client:
        rule_id = await rig.rule(client, "deny" if first == "deny" else "ask")
        receipt = (await rig.send(client)).json()
        if first == "refused":
            await rig.answer(client, receipt["session_id"], "refuse")
        assert (await client.delete(f"/rules/{rule_id}")).status_code == 204

        async def unread(_agent_id):
            raise AssertionError("the rules were read again")

        rig.rules.check_agent_call = unread
        again = await rig.send(client)
        assert again.status_code == 200, again.text
        assert again.json()["session_id"] == receipt["session_id"]
        assert again.json()["state"] == state
        assert len(await rig.frames(receipt["session_id"])) == (
            2 if first == "refused" else 1
        )
    assert rig.stub.card_requests == []


def test_only_the_send_the_approval_and_the_answer_start_a_call():
    """Every Agent call starts where the rules were asked, or the owner was. The
    client's answer goes on with a call that one of them started."""
    callers = set()
    for path in BACKEND.rglob("*.py"):
        relative = path.relative_to(BACKEND)
        if relative.parts[0] in {"tests", "scripts", "build", ".venv"}:
            continue
        for function in ast.walk(ast.parse(path.read_text())):
            if not isinstance(function, ast.AsyncFunctionDef | ast.FunctionDef):
                continue
            for node in ast.walk(function):
                if (
                    isinstance(node, ast.Attribute)
                    and node.attr == "start"
                    and ast.unparse(node.value).rsplit(".", 1)[-1].endswith("execution")
                ):
                    callers.add((relative.as_posix(), function.name))
    assert callers == {
        ("session/service.py", "send"),
        ("session/service.py", "_approve"),
        ("session/service.py", "answer"),
    }
