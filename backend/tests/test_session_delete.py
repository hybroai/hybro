"""Delete a Session: every record of it goes in one commit."""

from __future__ import annotations

import asyncio

import pytest

from tests._step_rig import CommitHold, HeldAgent, until

# The path a delete adds to ``/sessions/{session_id}``. The owner's reaches any
# client's Session and does the same.
BY = pytest.mark.parametrize("by", ["", "/record"], ids=["client", "owner"])

CORE = (
    "core_sessions",
    "core_steps",
    "core_agent_calls",
    "core_questions",
    "core_events",
    "core_event_seq",
)


def _dropped(caplog) -> list[tuple[str, str]]:
    return [
        (r.change, r.why)
        for r in caplog.records
        if r.getMessage() == "step_write_dropped"
    ]


async def _rows(rig) -> dict[str, list[dict]]:
    return {name: await rig.mongo.collection(name).find({}) for name in CORE}


def _empty() -> dict[str, list[dict]]:
    return {name: [] for name in CORE}


async def _held_rig(make_rig):
    agent = HeldAgent()
    rig = await make_rig(stub=agent.stub, transport=agent.transport)
    return rig, agent


async def _working(rig, agent: HeldAgent, client, step_id: str, **body) -> str:
    held = agent.held
    receipt = await rig.send(client, step_id, **body)
    assert receipt.status_code == 200, receipt.text
    await until(lambda: agent.held == held + 1)
    return receipt.json()["session_id"]


@BY
async def test_a_delete_leaves_no_record_and_tells_the_agent_once(make_rig, caplog, by):
    rig, agent = await _held_rig(make_rig)
    async with rig.client() as client:
        agent.release.set()
        session_id = (await rig.send(client, "done")).json()["session_id"]
        await rig.settle()
        agent.release.clear()
        await _working(rig, agent, client, "a", session_id=session_id)
        agent.log.clear()

        response = await client.delete(f"/sessions/{session_id}{by}")
        assert response.status_code == 200, response.text
        assert response.json() == {"session_id": session_id, "status": "deleted"}
        await rig.settle()
        assert await _rows(rig) == _empty()
        assert agent.log == ["stream_closed", "CancelTask task-2"]
        assert _dropped(caplog) == []

        path = f"/sessions/{session_id}"
        answers = [
            await client.get(path),
            await client.get(f"{path}/steps/done"),
            await client.get(f"{path}/events"),
            await rig.send(client, "late", session_id=session_id),
            await client.post(f"{path}/steps/a/cancel"),
            await client.post(f"{path}/close"),
            await client.post(f"{path}/record/close"),
            await client.get(f"{path}/record"),
            await client.get(f"{path}/steps"),
            await client.delete(path),
            await client.delete(f"{path}/record"),
        ]
        for answer in answers:
            assert answer.status_code == 404, answer.text
            assert answer.json()["detail"]["code"] == "session_not_found"
        assert (await client.get("/sessions")).json()["sessions"] == []
        assert await _rows(rig) == _empty()

        # The request ids are forgotten with the Session.
        agent.release.set()
        again = (await rig.send(client, "done")).json()
        assert again["status"] == "created"
        assert again["session_id"] != session_id


async def test_only_the_sessions_client_deletes_it_and_others_stay(make_rig):
    rig = await make_rig()
    robot = await rig.clients.create("Robot")
    async with rig.client() as client, rig.client(token=robot.token) as other:
        mine = (await rig.send(client, "a")).json()["session_id"]
        theirs = (await rig.send(other, "b")).json()["session_id"]
        await rig.settle()
        await rig.rule(client, "ask")
        await rig.send(client, "waits", session_id=mine)
        await rig.send(other, "waits", session_id=theirs)
        before = await _rows(rig)

        refused = await other.delete(f"/sessions/{mine}")
        assert refused.status_code == 404
        assert refused.json()["detail"]["code"] == "session_not_found"
        assert await _rows(rig) == before

        assert (await other.delete(f"/sessions/{theirs}")).status_code == 200
        after = await _rows(rig)
        for name, rows in before.items():
            key = "_id" if name == "core_event_seq" else "session_id"
            assert after[name] == [row for row in rows if row[key] == mine], name
            assert after[name], name


async def test_the_owner_deletes_any_clients_session_and_others_stay(make_rig):
    rig = await make_rig()
    robot = await rig.clients.create("Robot")
    async with rig.client() as client, rig.client(token=robot.token) as other:
        mine = (await rig.send(client, "a")).json()["session_id"]
        theirs = (await rig.send(other, "b")).json()["session_id"]
        await rig.settle()
        await rig.rule(client, "ask")
        await rig.send(client, "waits", session_id=mine)
        await rig.send(other, "waits", session_id=theirs)
        before = await _rows(rig)

        unknown = await client.delete("/sessions/nope/record")
        assert unknown.status_code == 404
        assert unknown.json()["detail"] == {
            "code": "session_not_found",
            "message": "Session not found",
            "session_id": "nope",
        }
        assert await _rows(rig) == before

        response = await client.delete(f"/sessions/{theirs}/record")
        assert response.status_code == 200, response.text
        assert response.json() == {"session_id": theirs, "status": "deleted"}
        assert (await other.get(f"/sessions/{theirs}")).status_code == 404
        after = await _rows(rig)
        for name, rows in before.items():
            key = "_id" if name == "core_event_seq" else "session_id"
            assert after[name] == [row for row in rows if row[key] == mine], name
            assert after[name], name


async def test_a_delete_tells_the_agent_of_every_waiting_call(make_rig, monkeypatch):
    """The waiting calls are read in pages, and none is left out."""
    monkeypatch.setattr("execution.repository.DELETE_PAGE", 2)
    agent = HeldAgent(asks=3)
    rig = await make_rig(stub=agent.stub, transport=agent.transport)
    async with rig.client() as client:
        session_id = (await rig.send(client, "a")).json()["session_id"]
        for step_id in ("b", "c"):
            await rig.send(client, step_id, session_id=session_id)
        await rig.settle()
        response = await client.delete(f"/sessions/{session_id}")
        assert response.status_code == 200, response.text
        await rig.settle()
    assert await _rows(rig) == _empty()
    assert sorted(agent.stub.canceled_task_ids) == ["task-1", "task-2", "task-3"]


@BY
async def test_a_closed_session_is_deleted(make_rig, by):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = (await rig.send(client, "a")).json()["session_id"]
        await rig.settle()
        await client.post(f"/sessions/{session_id}/close")
        assert (await client.delete(f"/sessions/{session_id}{by}")).status_code == 200
        assert await _rows(rig) == _empty()


@pytest.mark.parametrize(
    "second", ["delete", "record/delete", "close", "record/close", "cancel"]
)
async def test_a_write_that_commits_after_the_delete_is_404(make_rig, caplog, second):
    rig, agent = await _held_rig(make_rig)
    async with rig.client() as client:
        session_id = await _working(rig, agent, client, "a")
        path = f"/sessions/{session_id}"
        late = CommitHold(rig.mongo, at="start")
        requests = {
            "delete": lambda: client.delete(path),
            "record/delete": lambda: client.delete(f"{path}/record"),
            "close": lambda: client.post(f"{path}/close"),
            "record/close": lambda: client.post(f"{path}/record/close"),
            "cancel": lambda: client.post(f"{path}/steps/a/cancel"),
        }
        writing = asyncio.create_task(requests[second]())
        await late.wait()
        assert (await client.delete(path)).status_code == 200
        late.release.set()
        response = await writing
        assert response.status_code == 404, response.text
        assert response.json()["detail"]["code"] == "session_not_found"
        await rig.settle()
        assert await _rows(rig) == _empty()
    change = second.removeprefix("record/")
    assert _dropped(caplog) == [(change, "lost")]
    assert agent.log == ["stream_closed", "CancelTask task-1"]


@BY
async def test_a_result_after_the_delete_is_dropped(make_rig, caplog, by):
    rig, agent = await _held_rig(make_rig)
    async with rig.client() as client:
        session_id = await _working(rig, agent, client, "a")
        end = CommitHold(rig.mongo, at="start")
        agent.release.set()
        await end.wait()
        assert (await client.delete(f"/sessions/{session_id}{by}")).status_code == 200
        end.release.set()
        await rig.settle()
        # No counter is created either.
        assert await _rows(rig) == _empty()
    assert _dropped(caplog) == [("end", "lost")]
    assert agent.log == ["stream_closed"]


async def test_a_send_that_commits_before_the_delete_goes_with_it(make_rig, caplog):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = await rig.open(client)
        delete = CommitHold(rig.mongo, at="start")
        deleting = asyncio.create_task(client.delete(f"/sessions/{session_id}"))
        await delete.wait()
        send = CommitHold(rig.mongo, at="committed")
        sending = asyncio.create_task(rig.send(client, "a", session_id=session_id))
        await send.wait()
        delete.release.set()
        assert (await deleting).status_code == 200
        send.release.set()
        assert (await sending).status_code == 200
        await rig.settle()
        assert await _rows(rig) == _empty()
    assert rig.stub.card_requests == []
    assert "step_call_not_started" in caplog.text


async def test_a_send_that_commits_after_the_delete_stores_nothing(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = await rig.open(client)
        send = CommitHold(rig.mongo, at="start")
        sending = asyncio.create_task(rig.send(client, "a", session_id=session_id))
        await send.wait()
        assert (await client.delete(f"/sessions/{session_id}")).status_code == 200
        send.release.set()
        response = await sending
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "session_closed"
        assert await _rows(rig) == _empty()
    assert rig.stub.card_requests == []


@BY
async def test_a_failed_delete_commit_is_503_and_a_retry_deletes(make_rig, caplog, by):
    rig, agent = await _held_rig(make_rig)
    async with rig.client() as client:
        session_id = await _working(rig, agent, client, "a")
        before = await _rows(rig)
        rig.mongo.fail_commit = RuntimeError("store down")
        response = await client.delete(f"/sessions/{session_id}{by}")
        assert response.status_code == 503, response.text
        assert response.json()["detail"]["code"] == "step_store_unavailable"
        assert _dropped(caplog) == [("delete", "failed")]
        assert await _rows(rig) == before
        assert agent.log == []
        assert (await client.delete(f"/sessions/{session_id}{by}")).status_code == 200
        await rig.settle()
        assert await _rows(rig) == _empty()
