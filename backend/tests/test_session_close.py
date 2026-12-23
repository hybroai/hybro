"""Close a Session: its running Steps end with it, in one commit."""

from __future__ import annotations

import asyncio

from tests._step_rig import CommitHold, HeldAgent, until

CLOSED = ("closed", None)


def _reads(step: dict) -> tuple[str, str | None]:
    return step["state"], step["reason"]


def _dropped(caplog) -> list[tuple[str, str]]:
    return [
        (r.change, r.why)
        for r in caplog.records
        if r.getMessage() == "step_write_dropped"
    ]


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


async def _close(client, session_id: str):
    return await client.post(f"/sessions/{session_id}/close")


async def test_a_close_ends_every_running_step_and_then_the_session(make_rig, caplog):
    rig, agent = await _held_rig(make_rig)
    async with rig.client() as client:
        agent.release.set()
        session_id = (await rig.send(client, "done")).json()["session_id"]
        await rig.settle()
        agent.release.clear()
        await _working(rig, agent, client, "a", session_id=session_id)
        await _working(rig, agent, client, "b", session_id=session_id)
        agent.log.clear()

        response = await _close(client, session_id)
        assert response.status_code == 200, response.text
        assert response.json() == {"session_id": session_id, "status": "closed"}
        await rig.settle()

        completed = await rig.step(client, session_id, "done")
        assert completed["state"] == "completed" and completed["reply"] == "done"
        for step_id in ("a", "b"):
            step = await rig.step(client, session_id, step_id)
            assert _reads(step) == CLOSED
            assert step["error"] is None and step["reply"] is None
        session = (await client.get(f"/sessions/{session_id}")).json()
        assert _reads(session) == CLOSED
        record = (await client.get(f"/sessions/{session_id}/record")).json()
        assert record["status"] == record["state"] == "closed"
        assert record["closed_at"] == record["last_activity_at"]
        assert record["closed_at"] is not None
        (listed,) = (await client.get("/sessions")).json()["sessions"]
        assert listed["state"] == "closed"
        assert listed["closed_at"] == record["closed_at"]

        frames = await rig.frames(session_id)
        ended = [(f["step_id"], _reads(f)) for f in frames if f["state"] != "working"]
        assert ended == [
            ("done", ("completed", None)),
            ("a", CLOSED),
            ("b", CLOSED),
        ]
    assert sorted(line for line in agent.log if line != "stream_closed") == [
        "CancelTask task-2",
        "CancelTask task-3",
    ]
    steps = await rig.mongo.collection("core_steps").find({"state": "canceled"})
    assert [s["error"] for s in steps] == [
        {
            "code": "session_closed",
            "message": "The Session was closed.",
            "agent_code": None,
            "agent_message": None,
        }
    ] * 2
    calls = await rig.mongo.collection("core_agent_calls").find({})
    assert [c["state"] for c in calls] == ["done", "canceled", "canceled"]
    log = await rig.mongo.collection("core_events").find({}, sort=[("seq", 1)])
    assert (log[-1]["record"], log[-1]["state"]) == ("session", "closed")
    assert _dropped(caplog) == []


async def test_a_client_closes_its_own_session_and_the_owner_any(make_rig):
    rig = await make_rig()
    robot = await rig.clients.create("Robot")
    async with rig.client() as client, rig.client(token=robot.token) as other:
        mine = (await rig.send(client, "a")).json()["session_id"]
        theirs = (await rig.send(other, "b")).json()["session_id"]
        await rig.settle()

        for session_id in (mine, "nope"):
            refused = await _close(other, session_id)
            assert refused.status_code == 404
            assert refused.json()["detail"]["code"] == "session_not_found"
        assert (await client.get(f"/sessions/{mine}")).json()["state"] == "completed"

        assert (await _close(client, mine)).json()["status"] == "closed"
        closed = await client.post(f"/sessions/{theirs}/record/close")
        assert closed.status_code == 200, closed.text
        assert closed.json() == {"session_id": theirs, "status": "closed"}
        assert (await other.get(f"/sessions/{theirs}")).json()["state"] == "closed"

        unknown = await client.post("/sessions/nope/record/close")
        assert unknown.status_code == 404
        assert unknown.json()["detail"]["code"] == "session_not_found"


async def test_a_closed_session_closes_again_without_a_write(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = await rig.open(client)
        first = await _close(client, session_id)
        rows = await rig.mongo.collection("core_sessions").find({})
        counters = await rig.mongo.collection("core_event_seq").find({})
        events = await rig.mongo.collection("core_events").find({})
        assert [e["state"] for e in events] == ["open", "closed"]
        # The close counts as activity, also of a Session without Steps.
        assert rows[0]["last_activity_at"] == rows[0]["closed_at"]

        second = await _close(client, session_id)
        owner = await client.post(f"/sessions/{session_id}/record/close")
        assert second.status_code == owner.status_code == 200
        assert first.json() == second.json() == owner.json()
        assert await rig.mongo.collection("core_sessions").find({}) == rows
        assert await rig.mongo.collection("core_event_seq").find({}) == counters
        assert await rig.mongo.collection("core_events").find({}) == events


async def test_two_concurrent_closes_close_once(make_rig, caplog):
    rig, agent = await _held_rig(make_rig)
    async with rig.client() as client:
        session_id = await _working(rig, agent, client, "a")
        first = CommitHold(rig.mongo, at="start")
        closing = asyncio.create_task(_close(client, session_id))
        await first.wait()
        second = await _close(client, session_id)
        first.release.set()
        assert (await closing).json() == second.json()
        assert second.json()["status"] == "closed"
        await rig.settle()
        assert len(await rig.frames(session_id)) == 2
    assert agent.log == ["stream_closed", "CancelTask task-1"]
    assert _dropped(caplog) == [("close", "lost")]


# -- races ---------------------------------------------------------------------


async def test_a_send_to_a_closed_session_is_refused(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = await rig.open(client)
        await _close(client, session_id)
        response = await rig.send(client, "late", session_id=session_id)
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "session_closed"
    assert await rig.mongo.collection("core_steps").find({}) == []
    assert rig.stub.card_requests == []


async def test_a_send_that_commits_after_the_close_stores_nothing(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = await rig.open(client)
        send = CommitHold(rig.mongo, at="start")
        sending = asyncio.create_task(rig.send(client, "late", session_id=session_id))
        await send.wait()
        assert (await _close(client, session_id)).json()["status"] == "closed"
        send.release.set()
        response = await sending
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "session_closed"
    assert await rig.mongo.collection("core_steps").find({}) == []
    assert await rig.mongo.collection("core_agent_calls").find({}) == []
    assert rig.stub.card_requests == []


async def test_a_send_that_commits_before_the_close_is_closed_with_it(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = await rig.open(client)
        # The close has read the open Session; the send commits first.
        close = CommitHold(rig.mongo, at="start")
        closing = asyncio.create_task(_close(client, session_id))
        await close.wait()
        send = CommitHold(rig.mongo, at="committed")
        sending = asyncio.create_task(rig.send(client, "a", session_id=session_id))
        await send.wait()
        close.release.set()
        assert (await closing).json()["status"] == "closed"
        send.release.set()
        assert (await sending).status_code == 200
        await rig.settle()
        assert _reads(await rig.step(client, session_id, "a")) == CLOSED
        assert len(await rig.frames(session_id)) == 2
    # The call had not started when its Step was closed.
    assert rig.stub.card_requests == []


async def test_a_result_that_commits_before_the_close_is_kept(make_rig):
    rig, agent = await _held_rig(make_rig)
    async with rig.client() as client:
        session_id = await _working(rig, agent, client, "a")
        close = CommitHold(rig.mongo, at="start")
        closing = asyncio.create_task(_close(client, session_id))
        await close.wait()
        agent.release.set()
        await rig.settle()
        close.release.set()
        assert (await closing).json()["status"] == "closed"
        step = await rig.step(client, session_id, "a")
        assert (step["state"], step["reply"]) == ("completed", "done")
        assert (await client.get(f"/sessions/{session_id}")).json()["state"] == "closed"
        assert len(await rig.frames(session_id)) == 2
    assert agent.log == ["stream_closed"]


async def test_a_result_that_commits_after_the_close_is_dropped(make_rig, caplog):
    rig, agent = await _held_rig(make_rig)
    async with rig.client() as client:
        session_id = await _working(rig, agent, client, "a")
        end = CommitHold(rig.mongo, at="start")
        agent.release.set()
        await end.wait()
        assert (await _close(client, session_id)).json()["status"] == "closed"
        end.release.set()
        await rig.settle()
        step = await rig.step(client, session_id, "a")
        assert _reads(step) == CLOSED and step["reply"] is None
        assert len(await rig.frames(session_id)) == 2
        log = await rig.mongo.collection("core_events").find({}, sort=[("seq", 1)])
        assert (log[-1]["record"], log[-1]["state"]) == ("session", "closed")
    assert _dropped(caplog) == [("end", "lost")]
    assert agent.log == ["stream_closed"]


async def test_a_failed_close_commit_is_503_and_changes_nothing(make_rig, caplog):
    rig, agent = await _held_rig(make_rig)
    async with rig.client() as client:
        session_id = await _working(rig, agent, client, "a")
        for path in ("close", "record/close"):
            rig.mongo.fail_commit = RuntimeError("store down")
            response = await client.post(f"/sessions/{session_id}/{path}")
            assert response.status_code == 503, response.text
            assert response.json()["detail"]["code"] == "step_store_unavailable"
        assert _dropped(caplog) == [("close", "failed")] * 2
        assert (await rig.step(client, session_id, "a"))["state"] == "working"
        record = (await client.get(f"/sessions/{session_id}/record")).json()
        assert record["status"] == "open" and record["closed_at"] is None
        assert agent.log == []
        assert (await _close(client, session_id)).json()["status"] == "closed"
