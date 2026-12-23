"""The released state mapping, the start pass, dropped end writes and shutdown."""

from __future__ import annotations

import asyncio

import pytest

from session.state import released_state, session_state
from tests._step_rig import StepRig, open_stream, streaming_stub
from tests.fakes.mongo_collection import FakeMongo


@pytest.mark.parametrize(
    ("state", "error_code", "expected"),
    [
        ("waiting_on_owner", None, ("waiting_on_owner", None)),
        (
            "denied",
            "denied_by_rule",
            ("denied", "The owner's check rule rule_1 denied this agent call."),
        ),
        ("denied", "refused_by_owner", ("rejected", None)),
        ("failed", "question_expired", ("failed", "question_expired")),
        ("running", None, ("working", None)),
        ("done", None, ("completed", None)),
        ("failed", "agent_failed", ("failed", "agent_failed")),
        ("failed", "interrupted", ("failed", "interrupted")),
        ("canceled", "client_canceled", ("failed", "canceled:client_canceled")),
        ("canceled", "session_closed", ("closed", None)),
    ],
)
def test_released_state(state, error_code, expected):
    assert released_state(state, error_code, "rule_1") == expected


def test_session_state_over_its_steps():
    working = ("working", None)
    done = ("completed", None)
    failed = ("failed", "agent_failed")
    assert session_state("open", []) == ("open", None)
    assert session_state("open", [done, working, failed]) == ("working", None)
    assert session_state("open", [working, done]) == ("working", None)
    assert session_state("open", [done, failed]) == ("failed", "agent_failed")
    assert session_state("open", [failed, done]) == ("completed", None)
    assert session_state("closed", [working]) == ("closed", None)
    canceled = released_state("canceled", "client_canceled", None)
    closed = released_state("canceled", "session_closed", None)
    assert session_state("open", [done, canceled]) == canceled
    assert session_state("open", [canceled, done]) == done
    assert session_state("open", [working, canceled]) == ("working", None)
    assert session_state("closed", [done, closed]) == ("closed", None)
    waiting = released_state("waiting_on_owner", None, "rule_1")
    denied = released_state("denied", "denied_by_rule", "rule_1")
    rejected = released_state("denied", "refused_by_owner", "rule_1")
    expired = released_state("failed", "question_expired", "rule_1")
    assert session_state("open", [waiting, working, done]) == waiting
    for ended in (denied, rejected, expired):
        assert session_state("open", [done, ended]) == ended
        assert session_state("open", [ended, done]) == done
        assert session_state("open", [waiting, ended]) == waiting
    assert session_state("closed", [waiting]) == ("closed", None)


async def _start_running(monkeypatch, mongo: FakeMongo, step_ids: list[str]):
    """Send Steps whose agent never answers, then stop the app mid-call."""
    gate = asyncio.Event()
    rig = await StepRig(
        monkeypatch, mongo=mongo, stub=streaming_stub(gate=gate)
    ).start()
    async with rig.client() as client:
        session_id = (await rig.send(client, step_ids[0])).json()["session_id"]
        for step_id in step_ids[1:]:
            await rig.send(client, step_id, session_id=session_id)
        for _ in range(100):
            if rig.stub.send_count == len(step_ids):
                break
            await asyncio.sleep(0.01)
    await rig.stop()
    return session_id


async def test_a_shutdown_during_a_call_writes_nothing(monkeypatch):
    mongo = FakeMongo()
    await _start_running(monkeypatch, mongo, ["a"])
    calls = await mongo.collection("core_agent_calls").find({})
    steps = await mongo.collection("core_steps").find({})
    assert [c["state"] for c in calls] == ["running"]
    assert [s["state"] for s in steps] == ["running"]


async def test_the_start_pass_fails_unended_calls_interrupted(monkeypatch, caplog):
    from execution import service as execution_service

    monkeypatch.setattr(execution_service, "UNENDED_PAGE", 2)
    mongo = FakeMongo()
    # A Step that ends before the restart.
    first = await StepRig(monkeypatch, mongo=mongo).start()
    async with first.client() as client:
        done_session = (await first.send(client, "z")).json()["session_id"]
        await first.ended(client, done_session, "z")
    await first.stop()
    (before,) = await mongo.collection("core_agent_calls").find({"step_id": "z"})
    session_id = await _start_running(monkeypatch, mongo, ["a", "b", "c"])
    rig = await StepRig(monkeypatch, mongo=mongo).start()
    try:
        async with rig.client() as client:
            for step_id in ("a", "b", "c"):
                step = await rig.step(client, session_id, step_id)
                assert step["state"] == "failed"
                assert step["error"]["code"] == "interrupted"
            # The ended Step keeps its end.
            assert (await rig.step(client, done_session, "z"))["state"] == "completed"
            # A Step sent after the restart runs.
            await rig.send(client, "d", session_id=session_id)
            await rig.ended(client, session_id, "d")
        reader = await open_stream(rig, session_id)
        ended = []
        while len(ended) < 3:
            event = await reader.event()
            if event["data"]["state"] == "failed":
                ended.append(event["data"]["step_id"])
        assert sorted(ended) == ["a", "b", "c"]
        await reader.close()
    finally:
        await rig.stop()
    calls = await mongo.collection("core_agent_calls").find({})
    assert {c["step_id"]: c["state"] for c in calls} == {
        "a": "failed",
        "b": "failed",
        "c": "failed",
        "d": "done",
        "z": "done",
    }
    (after,) = [c for c in calls if c["step_id"] == "z"]
    assert after == before
    assert "step_start_pass_finished" in caplog.text


async def test_a_failed_start_pass_commit_stops_the_start(monkeypatch, caplog):
    mongo = FakeMongo()
    await _start_running(monkeypatch, mongo, ["a"])
    rig = StepRig(monkeypatch, mongo=mongo)
    mongo.fail_commit = RuntimeError("store down")
    with pytest.raises(RuntimeError):
        await rig.start()
    (dropped,) = _dropped(caplog)
    assert (dropped.change, dropped.why, dropped.step_id) == (
        "start_pass",
        "failed",
        "a",
    )
    assert dropped.call_id
    calls = await mongo.collection("core_agent_calls").find({})
    assert [c["state"] for c in calls] == ["running"]


def _dropped(caplog) -> list:
    return [r for r in caplog.records if r.getMessage() == "step_write_dropped"]


async def test_the_start_fails_without_transactions(monkeypatch):
    rig = StepRig(monkeypatch, mongo=FakeMongo(transactions=False))
    with pytest.raises(RuntimeError, match="replica set"):
        await rig.start()


async def test_an_end_whose_step_is_no_longer_running_is_dropped(make_rig, caplog):
    gate = asyncio.Event()
    rig = await make_rig(stub=streaming_stub(gate=gate))
    async with rig.client() as client:
        session_id = (await rig.send(client, "a")).json()["session_id"]
        # Another writer ended the Step first.
        for row in rig.mongo.collection("core_steps").rows:
            row["state"] = "failed"
            row["error"] = {"code": "interrupted", "message": "Stopped."}
        gate.set()
        await rig.settle()
        step = await rig.step(client, session_id, "a")
    assert step["error"]["code"] == "interrupted"
    (dropped,) = _dropped(caplog)
    assert (dropped.change, dropped.why, dropped.step_id) == ("end", "lost", "a")
    calls = await rig.mongo.collection("core_agent_calls").find({})
    assert calls[0]["state"] == "running"


async def test_an_end_whose_call_is_no_longer_running_is_dropped(make_rig, caplog):
    gate = asyncio.Event()
    rig = await make_rig(stub=streaming_stub(gate=gate))
    async with rig.client() as client:
        session_id = (await rig.send(client, "a")).json()["session_id"]
        # Another writer ended the call first.
        for row in rig.mongo.collection("core_agent_calls").rows:
            row["state"] = "failed"
        gate.set()
        await rig.settle()
        step = await rig.step(client, session_id, "a")
    # The whole end is dropped: the Step's write with the call's.
    assert step["state"] == "working"
    (dropped,) = _dropped(caplog)
    assert (dropped.change, dropped.why, dropped.step_id) == ("end", "lost", "a")
    assert dropped.call_id


async def test_an_end_commit_that_fails_leaves_the_step_working(make_rig, caplog):
    gate = asyncio.Event()
    rig = await make_rig(stub=streaming_stub(gate=gate))
    async with rig.client() as client:
        session_id = (await rig.send(client, "a")).json()["session_id"]
        rig.mongo.fail_commit = RuntimeError("store down")
        gate.set()
        await rig.settle()
        assert (await rig.step(client, session_id, "a"))["state"] == "working"
    assert "step_write_dropped" in caplog.text
    assert "store down" not in caplog.text


async def test_a_send_during_shutdown_starts_no_call(make_rig, caplog):
    """A send whose commit ends after the stop: the call waits for the next
    start pass instead of racing the store's close."""
    rig = await make_rig()
    await rig.step_path.execution.stop()
    async with rig.client() as client:
        receipt = (await rig.send(client, "req-1")).json()
        await rig.settle()
        step = await rig.step(client, receipt["session_id"], "req-1")
    assert step["state"] == "working"
    assert rig.stub.send_count == 0
    calls = await rig.mongo.collection("core_agent_calls").find({})
    assert [call["state"] for call in calls] == ["running"]
    assert "step_call_not_started" in caplog.text
