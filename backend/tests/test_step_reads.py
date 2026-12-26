"""The client's and the owner's reads of Sessions and Steps."""

from __future__ import annotations

import asyncio
import logging

import httpx
import pytest

from a2a_adapter.address_policy import AddressRefusedError
from tests._step_rig import AGENT_ID, streaming_stub
from tests.fakes.a2a_v1_agent import completed_task_payload, text_status_update


def _failed_frame() -> dict:
    return {"statusUpdate": text_status_update(state="TASK_STATE_FAILED", text="broke")}


async def test_a_step_reads_working_then_completed(make_rig):
    gate = asyncio.Event()
    rig = await make_rig(stub=streaming_stub(gate=gate, text="the answer"))
    async with rig.client() as client:
        receipt = (await rig.send(client, "a/b", text="question")).json()
        session_id = receipt["session_id"]
        working = await rig.step(client, session_id, "a/b")
        assert working["state"] == "working"
        assert working["reply"] is None
        assert working["text"] == "question"
        assert working["agent_id"] == AGENT_ID
        assert working["agent_name"] == "Echo"
        gate.set()
        done = await rig.ended(client, session_id, "a/b")
        assert done["state"] == "completed"
        assert done["reply"] == "the answer"
        assert done["reason"] is None
        assert done["error"] is None
        assert done["sent_at"].endswith("Z")
        assert done["replied_at"].endswith("Z")
        assert done["reply_files"] == []


async def test_a_failed_step_reads_its_reason_and_error(make_rig):
    rig = await make_rig(stub=streaming_stub(frames=[_failed_frame()]))
    async with rig.client() as client:
        receipt = (await rig.send(client, "req-1")).json()
        failed = await rig.ended(client, receipt["session_id"], "req-1")
        assert failed["state"] == "failed"
        assert failed["reason"] == "agent_failed"
        assert failed["error"]["code"] == "agent_failed"
        assert failed["error"]["message"]
        assert failed["reply"] is None


async def test_an_unknown_step_is_not_found(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        receipt = (await rig.send(client, "req-1")).json()
        response = await client.get(f"/sessions/{receipt['session_id']}/steps/nope")
        assert response.status_code == 404
        assert response.json()["detail"]["code"] == "step_not_found"
        response = await client.get("/sessions/" + "0" * 32)
        assert response.status_code == 404
        assert response.json()["detail"]["code"] == "session_not_found"


async def test_the_session_reads_its_steps_oldest_first(make_rig):
    gate = asyncio.Event()
    rig = await make_rig(stub=streaming_stub(gate=gate))
    rig.registry.add("agent-2", name="Second")
    async with rig.client() as client:
        receipt = (await rig.send(client, "req-1", text="one")).json()
        session_id = receipt["session_id"]
        await rig.send(client, "req-2", session_id=session_id, agent_id="agent-2")
        await rig.send(client, "req-3", session_id=session_id, text="three")
        status = (await client.get(f"/sessions/{session_id}")).json()
        assert status["state"] == "working"
        assert [e["step_id"] for e in status["history"]] == ["req-1", "req-2", "req-3"]
        assert [a["agent_id"] for a in status["agents"]] == [AGENT_ID, "agent-2"]
        assert status["agents"][1]["name"] == "Second"
        assert status["created_at"].endswith("Z")
        gate.set()
        for step_id in ("req-1", "req-2", "req-3"):
            await rig.ended(client, session_id, step_id)
        status = (await client.get(f"/sessions/{session_id}")).json()
        assert status["state"] == "completed"
        assert status["history"][0]["reply"] == "done"
        assert status["updated_at"] >= status["created_at"]


async def test_the_session_reads_its_latest_steps_state_and_reason(make_rig):
    rig = await make_rig(stub=streaming_stub(frames=[_failed_frame()]))
    async with rig.client() as client:
        receipt = (await rig.send(client, "req-1")).json()
        session_id = receipt["session_id"]
        await rig.ended(client, session_id, "req-1")
        status = (await client.get(f"/sessions/{session_id}")).json()
        assert status["state"] == "failed"
        assert status["reason"] == "agent_failed"
        rig.stub.frames = [{"task": completed_task_payload()}]
        await rig.send(client, "req-2", session_id=session_id)
        await rig.ended(client, session_id, "req-2")
        status = (await client.get(f"/sessions/{session_id}")).json()
        assert status["state"] == "completed"
        assert status["reason"] is None


async def test_a_session_with_more_steps_than_a_page_reads_them_all(
    make_rig, monkeypatch
):
    from session import service as session_service

    monkeypatch.setattr(session_service, "READ_PAGE", 3)
    rig = await make_rig()
    async with rig.client() as client:
        session_id = (await rig.send(client, "s-0")).json()["session_id"]
        for n in range(1, 8):
            await rig.send(client, f"s-{n}", session_id=session_id)
        await rig.settle()
        status = (await client.get(f"/sessions/{session_id}")).json()
        assert [e["step_id"] for e in status["history"]] == [f"s-{n}" for n in range(8)]


async def test_the_owner_lists_sessions_newest_activity_first(make_rig):
    rig = await make_rig()
    token = await rig.clients.create("Robot")
    async with rig.client() as client, rig.client(token=token.token) as robot:
        first = (await rig.send(client, "a")).json()["session_id"]
        second = (await rig.send(robot, "b")).json()["session_id"]
        await rig.settle()
        await rig.send(client, "c", session_id=first)
        await rig.settle()
        listed = (await client.get("/sessions")).json()
        assert [row["session_id"] for row in listed["sessions"]] == [first, second]
        assert listed["has_more"] is False
        rows = {row["session_id"]: row for row in listed["sessions"]}
        assert rows[first]["client"] == {
            "client_id": "no_token",
            "name": "No token",
            "has_token": False,
        }
        assert rows[second]["client"]["name"] == "Robot"
        assert rows[first]["conversation_id"] is None
        assert rows[first]["agents"] == [{"agent_id": AGENT_ID, "name": "Echo"}]
        assert rows[first]["state"] == "completed"
        robot_only = (
            await client.get(
                "/sessions", params={"client_id": [token.client_id, "x-unknown"]}
            )
        ).json()["sessions"]
        assert [row["session_id"] for row in robot_only] == [second]
        no_token = (await client.get("/sessions?client_id=no_token")).json()
        assert [row["session_id"] for row in no_token["sessions"]] == [first]


async def test_the_owner_list_pages_by_one_hundred(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        for n in range(101):
            await client.post(
                "/sessions",
                json={"client_request_id": f"o-{n}", "client_label": "t"},
            )
        listed = (await client.get("/sessions")).json()
        assert len(listed["sessions"]) == 100
        assert listed["has_more"] is True


async def test_an_unknown_client_is_shown_by_its_id(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        await rig.send(client, "a")
    for row in rig.mongo.collection("core_sessions").rows:
        row["client_id"] = "client_gone"
    async with rig.client() as client:
        row = (await client.get("/sessions")).json()["sessions"][0]
        assert row["client"] == {
            "client_id": "client_gone",
            "name": "client_gone",
            "has_token": False,
        }


@pytest.mark.parametrize("value", ["bad value!", ""])
async def test_a_bad_client_filter_is_422_naming_the_field(make_rig, value):
    rig = await make_rig()
    async with rig.client() as client:
        response = await client.get("/sessions", params={"client_id": value})
        assert response.status_code == 422
        assert response.json()["detail"]["fields"] == ["client_id"]
        assert "bad value" not in response.text


async def test_the_owner_record_and_steps(make_rig):
    rig = await make_rig()
    rig.registry.add(skills=[{"id": "sum", "name": "Summarize"}])
    async with rig.client() as client:
        session_id = (await rig.send(client, "s-1", text="one")).json()["session_id"]
        for n in range(2, 5):
            await rig.send(client, f"s-{n}", session_id=session_id)
        await rig.settle()
        record = (await client.get(f"/sessions/{session_id}/record")).json()
        assert record["conversation_id"] is None
        assert record["status"] == "open"
        assert record["state"] == "completed"
        assert record["client_label"] == "tester"
        steps = (await client.get(f"/sessions/{session_id}/steps")).json()
        assert steps["total_steps"] == 4
        assert [s["step_id"] for s in steps["steps"]] == ["s-1", "s-2", "s-3", "s-4"]
        first = steps["steps"][0]
        assert first["prompt"] == "one"
        assert first["result"] == "done"
        assert first["client_id"] == "no_token"
        assert first["skill"] == "Summarize"
        assert first["agent_name"] == "Echo"
        assert first["questions"] == []
        assert first["duration_ms"] >= 0
        assert first["started_at"].endswith("Z")
        newest = (await client.get(f"/sessions/{session_id}/steps?limit=2")).json()
        assert [s["step_id"] for s in newest["steps"]] == ["s-3", "s-4"]
        assert newest["total_steps"] == 4
        since = (await client.get(f"/sessions/{session_id}/steps?since=s-2")).json()
        assert [s["step_id"] for s in since["steps"]] == ["s-2", "s-3", "s-4"]
        unknown = await client.get(f"/sessions/{session_id}/steps?since=nope")
        assert unknown.status_code == 404
        assert unknown.json()["detail"]["code"] == "step_not_found"
        assert unknown.json()["detail"]["step_id"] == "nope"
        both = await client.get(f"/sessions/{session_id}/steps?limit=2&since=s-2")
        assert both.status_code == 422
        assert both.json()["detail"]["fields"] == ["limit", "since"]
        bad = await client.get(f"/sessions/{session_id}/steps?limit=0")
        assert bad.status_code == 422
        assert bad.json()["detail"]["fields"] == ["limit"]
        missing = await client.get("/sessions/" + "0" * 32 + "/record")
        assert missing.status_code == 404


async def test_owner_routes_need_the_signed_in_owner(make_rig, monkeypatch):
    from tests.fakes.account import sign_out

    rig = await make_rig()
    robot = await rig.clients.create("Robot")
    async with rig.client() as client, rig.client(token=robot.token) as other:
        session_id = (await rig.send(other, "a")).json()["session_id"]
        await rig.settle()
        sign_out(rig.app, monkeypatch)
        record = f"/sessions/{session_id}/record"
        for method, path in (
            ("GET", "/sessions"),
            ("GET", "/sessions/usage?time_zone=UTC"),
            ("GET", record),
            ("GET", f"/sessions/{session_id}/steps"),
            ("POST", f"{record}/close"),
            ("DELETE", record),
        ):
            # A client token, also the one that opened the Session, is no sign-in.
            for caller in (client, other):
                response = await caller.request(method, path)
                assert response.status_code == 401, (method, path)
        (left,) = await rig.mongo.collection("core_sessions").find({})
        assert (left["session_id"], left["closed_at"]) == (session_id, None)


HIDDEN_HOST = "the-hidden-host.example"


class _FailsWith(httpx.AsyncBaseTransport):
    def __init__(self, error: Exception) -> None:
        self._error = error

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        assert HIDDEN_HOST in str(request.headers) + str(request.url)
        raise self._error


@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError(f"cannot reach https://{HIDDEN_HOST}/a2a"),
        AddressRefusedError(f"https://{HIDDEN_HOST}/a2a is refused"),
    ],
    ids=["down", "refused"],
)
async def test_no_answer_to_a_client_has_an_agents_address(make_rig, error, caplog):
    caplog.set_level(logging.DEBUG)
    rig = await make_rig(transport=lambda: _FailsWith(error))
    rig.registry.add(url=f"https://{HIDDEN_HOST}/a2a")
    token = (await rig.clients.create("Robot")).token
    async with rig.client(token=token) as client:
        sent = await rig.send(client, "req-1")
        session_id = sent.json()["session_id"]
        step = await rig.ended(client, session_id, "req-1")
        assert step["state"] == "failed"
        unknown = await rig.send(client, "req-2", agent_id="nope")
        assert unknown.status_code == 404
        answers = [sent, unknown]
        for path in ("mine", session_id, f"{session_id}/steps/req-1"):
            answers.append(await client.get(f"/sessions/{path}"))
            assert answers[-1].status_code == 200
        assert HIDDEN_HOST not in "".join(answer.text for answer in answers)
        frames = await rig.frames(session_id, token=token)
        assert [frame["state"] for frame in frames][-1] == "failed"
        assert HIDDEN_HOST not in str(frames)
        # The owner's session reads have none either.
        for path in ("", "/usage?time_zone=UTC", f"/{session_id}/record"):
            assert HIDDEN_HOST not in (await client.get(f"/sessions{path}")).text
    assert caplog.records
    assert HIDDEN_HOST not in str([vars(record) for record in caplog.records])


async def test_client_routes_refuse_a_revoked_token(make_rig):
    rig = await make_rig()
    created = await rig.clients.create("Robot")
    async with rig.client(token=created.token) as robot:
        session_id = (await rig.send(robot, "a")).json()["session_id"]
        await rig.clients.revoke(created.client_id)
        response = await robot.get(f"/sessions/{session_id}")
        assert response.status_code == 401


async def test_last_activity_never_moves_back(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = (await rig.send(client, "a")).json()["session_id"]
        await rig.settle()
        first = (await client.get(f"/sessions/{session_id}/record")).json()
        await rig.send(client, "b", session_id=session_id)
        await rig.settle()
        second = (await client.get(f"/sessions/{session_id}/record")).json()
        assert second["last_activity_at"] >= first["last_activity_at"]
        assert second["opened_at"] == first["opened_at"]


ROW_KEYS = {"session_id", "title", "state", "agents", "created_at", "updated_at"}


async def _own(client) -> dict:
    response = await client.get("/sessions/mine")
    assert response.status_code == 200, response.text
    return response.json()


async def test_a_client_lists_only_its_own_sessions_newest_activity_first(make_rig):
    rig = await make_rig()
    robot_token = (await rig.clients.create("Robot")).token
    other_token = (await rig.clients.create("Other")).token
    async with (
        rig.client() as no_token,
        rig.client(token=robot_token) as robot,
        rig.client(token=other_token) as other,
    ):
        await rig.send(no_token, "n")
        theirs = (await rig.send(other, "o")).json()["session_id"]
        first = (await rig.send(robot, "a")).json()["session_id"]
        closed = (await rig.send(robot, "b")).json()["session_id"]
        await rig.settle()
        await robot.post(f"/sessions/{closed}/close")
        await rig.send(robot, "c", session_id=first)
        await rig.settle()
        mine = await _own(robot)
        assert [row["session_id"] for row in mine["sessions"]] == [first, closed]
        assert mine["has_more"] is False
        assert [r["session_id"] for r in (await _own(other))["sessions"]] == [theirs]


async def test_a_row_of_the_clients_list_reads_as_the_session_does(make_rig):
    gate = asyncio.Event()
    gate.set()
    rig = await make_rig(stub=streaming_stub(gate=gate))
    token = (await rig.clients.create("Robot")).token
    async with rig.client(token=token) as robot:
        completed = (await rig.send(robot, "a", text="one\ntwo")).json()["session_id"]
        await rig.ended(robot, completed, "a")
        closed = (await rig.send(robot, "b")).json()["session_id"]
        await rig.ended(robot, closed, "b")
        await robot.post(f"/sessions/{closed}/close")
        opened = await rig.open(robot)
        gate.clear()
        working = (await rig.send(robot, "c")).json()["session_id"]
        rows = {row["session_id"]: row for row in (await _own(robot))["sessions"]}
        assert {session_id: row["state"] for session_id, row in rows.items()} == {
            completed: "completed",
            closed: "closed",
            opened: "open",
            working: "working",
        }
        for session_id, row in rows.items():
            status = (await robot.get(f"/sessions/{session_id}")).json()
            assert row == {key: status[key] for key in ROW_KEYS}
        assert rows[completed]["title"] == "one two"
        assert rows[opened]["title"] is None
        gate.set()
        await rig.ended(robot, working, "c")


async def test_the_clients_list_stops_at_fifty_and_says_there_are_more(make_rig):
    rig = await make_rig()
    token = (await rig.clients.create("Robot")).token
    async with rig.client(token=token) as robot:
        assert await _own(robot) == {"sessions": [], "has_more": False}
        oldest = await rig.open(robot, "open-0")
        # Times are kept in whole milliseconds: no other is as old.
        await asyncio.sleep(0.002)
        for n in range(1, 50):
            await rig.open(robot, f"open-{n}")
        mine = await _own(robot)
        assert (len(mine["sessions"]), mine["has_more"]) == (50, False)
        await rig.open(robot, "open-50")
        mine = await _own(robot)
        assert (len(mine["sessions"]), mine["has_more"]) == (50, True)
        assert oldest not in {row["session_id"] for row in mine["sessions"]}


@pytest.mark.parametrize("token_required", [False, True])
async def test_the_clients_list_always_needs_a_token(make_rig, token_required):
    rig = await make_rig(token_required=token_required)
    async with rig.client() as client:
        response = await client.get("/sessions/mine")
    assert response.status_code == 401
    assert response.json()["detail"]["code"] == "client_token_required"
    assert response.headers["www-authenticate"] == "Bearer"


async def test_the_lists_and_the_record_read_no_prompt_or_reply(make_rig):
    """A Session's state and agents come from a projection of its Steps."""
    rig = await make_rig(stub=streaming_stub(text="the long reply"))
    steps = rig.mongo.collection("core_steps")
    projections: list[dict | None] = []
    find = steps.find

    async def recorded(query, **kwargs):
        projections.append(kwargs.get("projection"))
        return await find(query, **kwargs)

    token = (await rig.clients.create("Robot")).token
    async with rig.client(token=token) as client:
        receipt = (await rig.send(client, "req-1", text="the prompt")).json()
        await rig.ended(client, receipt["session_id"], "req-1")
        steps.find = recorded
        mine = await _own(client)
        assert mine["sessions"][0]["state"] == "completed"
        assert len(projections) == 1
        listed = await client.get("/sessions")
        record = await client.get(f"/sessions/{receipt['session_id']}/record")
        usage = await client.get("/sessions/usage?time_zone=UTC")
    assert listed.status_code == record.status_code == usage.status_code == 200
    assert usage.json()["finished"] == 1
    assert len(projections) == 4
    assert listed.json()["sessions"][0]["state"] == "completed"
    assert listed.json()["sessions"][0]["agents"] == [
        {"agent_id": AGENT_ID, "name": "Echo"}
    ]
    assert record.json()["state"] == "completed"
    assert projections and all(
        projection is not None
        and "prompt" not in projection
        and "result" not in projection
        for projection in projections
    )


@pytest.mark.parametrize("read", ["check", "step"])
async def test_a_store_failure_on_a_client_read_is_503(make_rig, read, caplog):
    from pymongo.errors import ServerSelectionTimeoutError

    rig = await make_rig()
    async with rig.client() as client:
        receipt = (await rig.send(client, "req-1")).json()
        await rig.settle()
        sessions = rig.mongo.collection("core_sessions")

        async def down(*args, **kwargs):
            raise ServerSelectionTimeoutError("store down at mongo.internal")

        sessions.find_one = down
        path = f"/sessions/{receipt['session_id']}"
        if read == "step":
            path += "/steps/req-1"
        response = await client.get(path)
    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "step_store_unavailable"
    assert "mongo.internal" not in response.text
    assert "step_read_failed" in caplog.text
    assert "mongo.internal" not in caplog.text


async def test_a_store_failure_before_the_send_commit_is_503(make_rig, caplog):
    from pymongo.errors import ServerSelectionTimeoutError

    rig = await make_rig()

    async def down(*args, **kwargs):
        raise ServerSelectionTimeoutError("store down at mongo.internal")

    rig.mongo.collection("core_steps").find_one = down
    async with rig.client() as client:
        response = await rig.send(client, "req-1")
    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "step_store_unavailable"
    assert "step_read_failed" in caplog.text
    assert rig.stub.send_count == 0


async def test_the_owner_list_sort_has_its_index(make_rig):
    rig = await make_rig()
    indexes = await rig.mongo.collection("core_sessions").index_information()
    keys = [index["key"] for index in indexes.values()]
    assert [("last_activity_at", -1), ("session_id", 1)] in keys
    assert [("client_id", 1), ("last_activity_at", -1), ("session_id", 1)] in keys


@pytest.mark.parametrize(
    "read", ["open", "follow", "list", "mine", "usage", "record", "steps"]
)
async def test_a_store_failure_on_any_other_read_is_503(make_rig, read, caplog):
    from pymongo.errors import ServerSelectionTimeoutError

    rig = await make_rig()
    token = (await rig.clients.create("Robot")).token
    async with rig.client(token=token) as client:
        session_id = (await rig.send(client, "req-1")).json()["session_id"]
        await rig.settle()

        async def down(*args, **kwargs):
            raise ServerSelectionTimeoutError("store down at mongo.internal")

        sessions = rig.mongo.collection("core_sessions")
        sessions.find_one = sessions.find = down
        if read == "open":
            response = await client.post(
                "/sessions", json={"client_request_id": "open-1", "client_label": "t"}
            )
        elif read == "follow":
            response = await client.get(f"/sessions/{session_id}/events")
        elif read == "list":
            response = await client.get("/sessions")
        elif read == "mine":
            response = await client.get("/sessions/mine")
        elif read == "usage":
            response = await client.get("/sessions/usage?time_zone=UTC")
        else:
            response = await client.get(f"/sessions/{session_id}/{read}")
    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "step_store_unavailable"
    assert "step_read_failed" in caplog.text
    assert "mongo.internal" not in caplog.text + response.text


async def test_a_store_failure_on_a_filtered_list_is_503(make_rig, caplog):
    from pymongo.errors import ServerSelectionTimeoutError

    rig = await make_rig()

    async def down(*args, **kwargs):
        raise ServerSelectionTimeoutError("store down at mongo.internal")

    rig.mongo.collection("core_steps").distinct = down
    async with rig.client() as client:
        response = await client.get("/sessions", params={"agent_id": AGENT_ID})
    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "step_store_unavailable"
    assert "step_read_failed" in caplog.text
    assert "mongo.internal" not in caplog.text + response.text


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/close"),
        ("POST", "/record/close"),
        ("DELETE", ""),
        ("DELETE", "/record"),
    ],
)
async def test_a_store_failure_before_a_close_or_delete_is_503(
    make_rig, method, path, caplog
):
    from pymongo.errors import ServerSelectionTimeoutError

    rig = await make_rig()
    async with rig.client() as client:
        session_id = (await rig.send(client, "req-1")).json()["session_id"]
        await rig.settle()

        async def down(*args, **kwargs):
            raise ServerSelectionTimeoutError("store down at mongo.internal")

        rig.mongo.collection("core_sessions").find_one = down
        response = await client.request(method, f"/sessions/{session_id}{path}")
    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "step_store_unavailable"
    assert "step_read_failed" in caplog.text
    assert "mongo.internal" not in caplog.text + response.text


async def test_a_store_failure_reading_an_opened_sessions_steps_is_503(
    make_rig, caplog
):
    from pymongo.errors import ServerSelectionTimeoutError

    rig = await make_rig()

    async def down(*args, **kwargs):
        raise ServerSelectionTimeoutError("store down at mongo.internal")

    rig.mongo.collection("core_steps").find = down
    async with rig.client() as client:
        response = await client.post(
            "/sessions", json={"client_request_id": "open-1", "client_label": "t"}
        )
    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "step_store_unavailable"
    assert "step_read_failed" in caplog.text


async def test_a_store_failure_in_the_agent_registry_is_503(make_rig, caplog):
    from pymongo.errors import ServerSelectionTimeoutError

    rig = await make_rig()

    async def down(**kwargs):
        raise ServerSelectionTimeoutError("store down at mongo.internal")

    rig.registry.list_visible_agents = down
    async with rig.client() as client:
        response = await rig.send(client, "req-1")
    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "step_store_unavailable"
    assert "mongo.internal" not in caplog.text + response.text
    assert rig.stub.send_count == 0


def test_the_records_question_reads_only_what_a_question_records():
    """The removed outcomes and the client's replies are not in the schema."""
    from typing import get_args

    from approval.models import QuestionStatus
    from models.session import QuestionOutcome, SessionStepQuestion

    assert set(get_args(QuestionOutcome)) == set(get_args(QuestionStatus))
    assert "replies" not in SessionStepQuestion.model_fields
