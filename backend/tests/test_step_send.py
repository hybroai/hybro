"""Send and open through the routes: receipts, request ids and refusals."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pymongo.errors import AutoReconnect

from agent.repository import AgentRuntimeStore
from tests._step_rig import AGENT_ID, StepRig, streaming_stub


async def test_a_send_without_a_session_opens_one_and_answers_at_once(make_rig):
    gate = asyncio.Event()
    rig = await make_rig(stub=streaming_stub(gate=gate))
    async with rig.client() as client:
        response = await rig.send(client, "req-1", text="hello")
        assert response.status_code == 200, response.text
        receipt = response.json()
        assert receipt["status"] == "created"
        assert receipt["state"] == "working"
        assert receipt["step_id"] == receipt["client_request_id"] == "req-1"
        assert receipt["agent_id"] == AGENT_ID
        assert receipt["message"].startswith("Created. Use session_id")
        assert len(receipt["session_id"]) >= 32
        assert receipt["created_at"].endswith("Z")
        # The agent has not answered: the receipt did not wait for it.
        assert (await rig.step(client, receipt["session_id"], "req-1"))[
            "state"
        ] == "working"
        gate.set()
        ended = await rig.ended(client, receipt["session_id"], "req-1")
        assert ended["state"] == "completed"
        assert ended["reply"] == "done"


async def test_a_second_send_is_accepted_and_many_run_at_once(make_rig):
    gate = asyncio.Event()
    rig = await make_rig(stub=streaming_stub(gate=gate))
    async with rig.client() as client:
        opened = (await rig.send(client, "req-1")).json()
        session_id = opened["session_id"]
        receipts = await asyncio.gather(
            *(rig.send(client, f"req-{n}", session_id=session_id) for n in range(2, 7))
        )
        assert {r.json()["status"] for r in receipts} == {"accepted"}
        assert {r.json()["message"].split(" ")[0] for r in receipts} == {"Received."}
        for _ in range(50):
            if rig.stub.send_count == 6:
                break
            await asyncio.sleep(0.01)
        # Every Step called its agent while the others still ran.
        assert rig.stub.send_count == 6
        gate.set()
        for n in range(1, 7):
            assert (await rig.ended(client, session_id, f"req-{n}"))[
                "state"
            ] == "completed"


async def test_a_retry_returns_the_stored_receipt_and_calls_the_agent_once(
    make_rig,
):
    gate = asyncio.Event()
    rig = await make_rig(stub=streaming_stub(gate=gate))
    async with rig.client() as client:
        first = (await rig.send(client, "req-1", text="hi")).json()
        while_running = (await rig.send(client, "req-1", text="hi")).json()
        assert while_running == first
        gate.set()
        await rig.ended(client, first["session_id"], "req-1")
        after = (await rig.send(client, "req-1", text="hi")).json()
        assert after["state"] == "completed"
        assert after["session_id"] == first["session_id"]
        assert after["status"] == "created"
        assert rig.stub.send_count == 1


async def test_a_retry_after_a_failed_step_reads_failed(make_rig):
    rig = await make_rig(stub=streaming_stub(stream_error={"code": -32603}))
    async with rig.client() as client:
        first = (await rig.send(client, "req-1")).json()
        await rig.ended(client, first["session_id"], "req-1")
        again = (await rig.send(client, "req-1")).json()
        assert again["state"] == "failed"
        assert rig.stub.send_count == 1


class _Barrier:
    """Holds the first ``parties`` calls until all of them arrive."""

    def __init__(self, parties: int = 2) -> None:
        self.parties = parties
        self.arrived = 0
        self.all_in = asyncio.Event()

    async def wait(self) -> None:
        if self.arrived >= self.parties:
            return
        self.arrived += 1
        if self.arrived == self.parties:
            self.all_in.set()
        await asyncio.wait_for(self.all_in.wait(), timeout=5)


def _count_duplicates(rig: StepRig) -> list[str]:
    """Each commit that a unique key aborted."""
    from pymongo.errors import DuplicateKeyError

    events = rig.step_path.events
    commit = events.commit
    duplicates: list[str] = []

    async def counted(session_id, write):
        try:
            return await commit(session_id, write)
        except DuplicateKeyError:
            duplicates.append(session_id)
            raise

    events.commit = counted
    return duplicates


async def test_two_racing_sends_with_one_request_id_make_one_step(make_rig):
    gate = asyncio.Event()
    rig = await make_rig(stub=streaming_stub(gate=gate))
    duplicates = _count_duplicates(rig)
    # Both sends pass the stored-Step read before either commits.
    barrier = _Barrier()
    listed = rig.registry.list_visible_agents

    async def held(**kwargs):
        await barrier.wait()
        return await listed(**kwargs)

    rig.registry.list_visible_agents = held
    async with rig.client() as client:
        a, b = await asyncio.gather(
            rig.send(client, "req-1"), rig.send(client, "req-1")
        )
        assert a.status_code == b.status_code == 200, (a.text, b.text)
        assert a.json() == b.json()
        assert len(duplicates) == 1
        gate.set()
        await rig.ended(client, a.json()["session_id"], "req-1")
        await rig.settle()
        assert rig.stub.send_count == 1
        assert len(await rig.mongo.collection("core_sessions").find({})) == 1
        assert len(await rig.mongo.collection("core_steps").find({})) == 1
        assert len(await rig.mongo.collection("core_agent_calls").find({})) == 1


async def test_two_racing_opens_with_one_request_id_make_one_session(make_rig):
    rig = await make_rig()
    duplicates = _count_duplicates(rig)
    barrier = _Barrier()
    sessions = rig.step_path.sessions._sessions
    get_opened = sessions.get_opened

    async def held(client_id, request_id):
        found = await get_opened(client_id, request_id)
        await barrier.wait()
        return found

    sessions.get_opened = held
    async with rig.client() as client:
        a, b = await asyncio.gather(
            client.post(
                "/sessions", json={"client_request_id": "open-1", "client_label": "t"}
            ),
            client.post(
                "/sessions", json={"client_request_id": "open-1", "client_label": "t"}
            ),
        )
    assert a.status_code == b.status_code == 200, (a.text, b.text)
    assert a.json() == b.json()
    assert len(duplicates) == 1
    assert len(await rig.mongo.collection("core_sessions").find({})) == 1
    assert len(await rig.mongo.collection("core_events").find({})) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"text": "other"},
        {"agent_id": "agent-2"},
        {"skill_id": "summarize"},
        {"time_limit_seconds": 30},
    ],
)
async def test_the_same_id_with_another_body_is_a_conflict(make_rig, change):
    rig = await make_rig()
    rig.registry.add("agent-2", name="Other")
    async with rig.client() as client:
        first = (await rig.send(client, "req-1")).json()
        await rig.ended(client, first["session_id"], "req-1")
        response = await rig.send(client, "req-1", **change)
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "request_conflict"
        assert rig.stub.send_count == 1


async def _is_conflict(response) -> None:
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "request_conflict"


async def test_a_retry_of_an_opening_send_may_name_the_session_it_opened(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        first = (await rig.send(client, "req-1")).json()
        session_id = first["session_id"]
        await rig.ended(client, session_id, "req-1")
        other = await rig.open(client)

        unnamed = await rig.send(client, "req-1")
        named = await rig.send(client, "req-1", session_id=session_id)
        assert named.status_code == 200, named.text
        assert named.json() == unnamed.json()
        assert named.json()["status"] == "created"
        # Another body or another Session is another request.
        await _is_conflict(
            await rig.send(client, "req-1", session_id=session_id, text="other")
        )
        await _is_conflict(await rig.send(client, "req-1", session_id=other))
        assert rig.stub.send_count == 1


async def test_a_retry_of_a_later_send_names_its_session(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = await rig.open(client, "one")
        other = await rig.open(client, "two")
        await rig.send(client, "req-1", session_id=session_id)
        await rig.ended(client, session_id, "req-1")

        named = await rig.send(client, "req-1", session_id=session_id)
        assert named.status_code == 200, named.text
        assert named.json()["session_id"] == session_id
        assert named.json()["status"] == "accepted"
        await _is_conflict(await rig.send(client, "req-1"))
        await _is_conflict(await rig.send(client, "req-1", session_id=other))
        assert rig.stub.send_count == 1


async def test_racing_sends_with_one_request_id_and_two_sessions_conflict(make_rig):
    """The one that commits second compares the Sessions too."""
    rig = await make_rig()
    duplicates = _count_duplicates(rig)
    barrier = _Barrier()
    listed = rig.registry.list_visible_agents

    async def held(**kwargs):
        await barrier.wait()
        return await listed(**kwargs)

    async with rig.client() as client:
        session_id = await rig.open(client)
        rig.registry.list_visible_agents = held
        responses = await asyncio.gather(
            rig.send(client, "req-1"),
            rig.send(client, "req-1", session_id=session_id),
        )
        await rig.settle()
        assert sorted(r.status_code for r in responses) == [200, 409]
        await _is_conflict(max(responses, key=lambda r: r.status_code))
        assert len(duplicates) == 1
        assert rig.stub.send_count == 1


async def test_another_client_with_the_same_request_id_gets_its_own_session(
    make_rig,
):
    rig = await make_rig()
    a = await rig.clients.create("A")
    b = await rig.clients.create("B")
    async with rig.client(token=a.token) as ca, rig.client(token=b.token) as cb:
        first = (await rig.send(ca, "req-1")).json()
        second = (await rig.send(cb, "req-1")).json()
        assert first["session_id"] != second["session_id"]
        assert second["status"] == "created"
        # A Session of another client is not found.
        response = await cb.get(f"/sessions/{first['session_id']}")
        assert response.status_code == 404
        assert response.json()["detail"]["code"] == "session_not_found"
        refused = await rig.send(cb, "req-2", session_id=first["session_id"])
        assert refused.status_code == 404
        assert refused.json()["detail"]["code"] == "session_not_found"


async def _nothing_stored(rig: StepRig) -> None:
    for name in ("core_sessions", "core_steps", "core_agent_calls", "core_events"):
        assert await rig.mongo.collection(name).find({}) == []


async def test_an_unknown_agent_is_refused_and_nothing_is_stored(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        response = await rig.send(client, agent_id="nobody")
        assert response.status_code == 404
        assert response.json()["detail"]["code"] == "agent_not_found"
    await _nothing_stored(rig)


async def test_an_unknown_subnet_is_refused(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        response = await rig.send(client, subnet_id="group-x")
        assert response.status_code == 404
        assert response.json()["detail"]["code"] == "subnet_not_found"
    await _nothing_stored(rig)


async def test_a_subnet_that_cannot_be_read_is_a_503(make_rig):
    rig = await make_rig()
    broken = MagicMock(find_one=AsyncMock(side_effect=AutoReconnect("down")))
    store = AgentRuntimeStore(agent_groups=broken, agent_repository=MagicMock())
    rig.groups.get_agent_group_by_id = store.get_agent_group_by_id
    async with rig.client() as client:
        response = await rig.send(client, subnet_id="group-1")
        assert response.status_code == 503
        assert response.json()["detail"]["code"] == "step_store_unavailable"
    await _nothing_stored(rig)


async def test_an_inactive_agent_is_unavailable(make_rig):
    rig = await make_rig()
    rig.registry.add(status="inactive")
    async with rig.client() as client:
        response = await rig.send(client)
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "agent_unavailable"
    await _nothing_stored(rig)


async def test_an_agent_outside_the_subnet_is_unavailable(make_rig):
    rig = await make_rig()
    rig.groups.groups["group-1"] = SimpleNamespace(
        owner_id="user_local_developer", agents=["agent-9"], type="custom"
    )
    async with rig.client() as client:
        response = await rig.send(client, subnet_id="group-1")
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "agent_unavailable"


async def test_a_first_send_without_a_token_needs_a_label(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        response = await rig.send(client, client_label=None)
        assert response.status_code == 422
        assert response.json()["detail"]["code"] == "invalid_request"
        assert "client_label" in response.json()["detail"]["message"]
    await _nothing_stored(rig)
    token = (await rig.clients.create("A")).token
    async with rig.client(token=token) as client:
        response = await rig.send(client, client_label=None)
        assert response.status_code == 200, response.text


async def test_the_title_is_the_first_prompt_on_one_line(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        short = (await rig.send(client, "a", text="Plan\n  my   trip")).json()
        long = (await rig.send(client, "b", text="x" * 300)).json()
        listed = (await client.get("/sessions")).json()["sessions"]
        titles = {row["session_id"]: row["title"] for row in listed}
        assert titles[short["session_id"]] == "Plan my trip"
        assert titles[long["session_id"]] == "x" * 119 + "…"


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({"skill_id": "   "}, "skill_id"),
        ({"time_limit_seconds": 0}, "time_limit_seconds"),
        ({"time_limit_seconds": "10"}, "time_limit_seconds"),
        # A rule across the body's fields.
        ({"text": "  "}, "body"),
        # An unknown key: its name is the caller's text, not a field.
        ({"private key name": 1}, "body"),
    ],
)
async def test_bad_skill_or_time_limit_is_422_without_echo(make_rig, body, field):
    rig = await make_rig()
    async with rig.client() as client:
        response = await rig.send(client, client_label="private label", **body)
        assert response.status_code == 422
        detail = response.json()["detail"]
        assert detail["code"] == "invalid_request"
        assert detail["fields"] == [field]
        # Neither the value at fault nor the rest of the body comes back.
        assert "input" not in response.text
        assert "private label" not in response.text
        assert "agent-1" not in response.text
    await _nothing_stored(rig)


@pytest.mark.parametrize("char", ["\n", "\t", "\x00", "\x1f", "\x7f"])
async def test_a_request_id_with_a_control_character_is_refused(make_rig, char):
    # It would be the step's id, and no path may hold a control character: the
    # step could be neither read alone nor canceled.
    rig = await make_rig()
    async with rig.client() as client:
        response = await rig.send(client, f"private{char}id")
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "invalid_request"
    assert detail["fields"] == ["client_request_id"]
    assert "client_request_id" in detail["message"]
    assert "control character" in detail["message"]
    assert "private" not in response.text
    await _nothing_stored(rig)


@pytest.mark.parametrize("request_id", ["a b/c?d#e%0A", "Schritt-ä-一", "..", "a\x85b"])
async def test_every_other_character_of_a_request_id_is_taken(make_rig, request_id):
    rig = await make_rig()
    async with rig.client() as client:
        response = await rig.send(client, request_id)
        assert response.status_code == 200, response.text
        assert response.json()["step_id"] == request_id


async def test_an_open_takes_a_request_id_with_a_control_character(make_rig):
    # An open's id is never part of an address.
    rig = await make_rig()
    async with rig.client() as client:
        response = await client.post(
            "/sessions", json={"client_request_id": "a\nb", "client_label": "tester"}
        )
    assert response.status_code == 200, response.text


async def test_white_space_around_a_request_id_is_still_dropped(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        response = await rig.send(client, " req-1\n")
        assert response.status_code == 200, response.text
        assert response.json()["step_id"] == "req-1"


async def test_a_body_that_is_not_json_is_422_naming_the_body(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        response = await client.post(
            "/sessions/messages",
            content=b'{"client_request_id": "req-1", "text": "secret prompt"',
            headers={"Content-Type": "application/json"},
        )
    assert response.status_code == 422
    assert response.json()["detail"]["fields"] == ["body"]
    assert "secret prompt" not in response.text
    await _nothing_stored(rig)


async def test_a_bad_open_is_422_without_echo(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        bad_label = await client.post(
            "/sessions",
            json={"client_request_id": "open-1", "client_label": "private " * 50},
        )
        not_json = await client.post("/sessions", content=b'{"title": "private"')
    assert (bad_label.status_code, not_json.status_code) == (422, 422)
    detail = bad_label.json()["detail"]
    assert (detail["code"], detail["fields"]) == ("invalid_request", ["client_label"])
    assert not_json.json()["detail"]["fields"] == ["body"]
    assert "private" not in bad_label.text + not_json.text
    await _nothing_stored(rig)


async def test_agent_questions_is_an_unknown_field(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        sent = await rig.send(client, "req-1", agent_questions="client")
        opened = await client.post(
            "/sessions",
            json={
                "client_request_id": "open-1",
                "client_label": "tester",
                "agent_questions": "client",
            },
        )
        assert (sent.status_code, opened.status_code) == (422, 422)
    assert await rig.mongo.collection("core_sessions").find({}) == []


async def test_open_reads_open_and_a_retry_returns_it(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        body = {
            "client_request_id": "open-1",
            "client_label": "tester",
        }
        first = await client.post("/sessions", json=body)
        assert first.status_code == 200, first.text
        opened = first.json()
        assert opened["state"] == "open"
        assert opened["status"] == "created"
        again = await client.post("/sessions", json=body)
        assert again.json() == opened
        status = (await client.get(f"/sessions/{opened['session_id']}")).json()
        assert status["state"] == "open"
        assert status["history"] == []
        # The open's request id and a Step's are separate keys.
        sent = await rig.send(
            client, "open-1", session_id=opened["session_id"], text="Name me"
        )
        assert sent.status_code == 200
        assert sent.json()["status"] == "accepted"
        listed = (await client.get("/sessions")).json()["sessions"]
        assert listed[0]["title"] == "Name me"


async def test_an_open_with_a_title_keeps_it(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        opened = (
            await client.post(
                "/sessions",
                json={
                    "client_request_id": "open-1",
                    "client_label": "tester",
                    "title": "My\nwork",
                },
            )
        ).json()
        await rig.send(client, "req-1", session_id=opened["session_id"], text="x")
        listed = (await client.get("/sessions")).json()["sessions"]
        assert listed[0]["title"] == "My work"


async def test_an_open_without_a_token_needs_a_label(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        response = await client.post("/sessions", json={"client_request_id": "o"})
        assert response.status_code == 422
        assert response.json()["detail"]["code"] == "invalid_request"


async def test_a_send_rerun_by_the_transaction_calls_the_agent_once(make_rig):
    rig = await make_rig()
    rig.mongo.fail_next_commits = 1
    async with rig.client() as client:
        receipt = (await rig.send(client, "req-1")).json()
        assert (await rig.ended(client, receipt["session_id"], "req-1"))[
            "state"
        ] == "completed"
        await rig.settle()
        assert rig.stub.send_count == 1
        assert len(await rig.mongo.collection("core_steps").find({})) == 1


async def test_a_send_commit_that_fails_answers_503_and_calls_no_agent(
    make_rig, caplog
):
    rig = await make_rig()
    rig.mongo.fail_commit = RuntimeError("store down")
    async with rig.client() as client:
        response = await rig.send(client, "req-1")
        assert response.status_code == 503
        assert response.json()["detail"]["code"] == "step_store_unavailable"
        assert "store down" not in response.text
        await rig.settle()
        assert rig.stub.send_count == 0
    await _nothing_stored(rig)
    assert "step_write_dropped" in caplog.text
    assert "store down" not in caplog.text
