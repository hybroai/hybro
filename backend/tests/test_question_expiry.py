"""An unanswered ask ends at its time limit."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest

from common.utils.time import ensure_utc, utcnow
from tests._step_rig import CommitHold, HeldAgent, until

EXPIRED = ("failed", "question_expired")
WAITING = ("waiting_on_owner", None)
MESSAGE = "The owner did not answer in time."
LATER = 1.0  # The clock of pass_the_limit passes it, not real time.


def _reads(step: dict) -> tuple[str, str | None]:
    return step["state"], step["reason"]


def _dropped(caplog) -> list[tuple[str, str]]:
    return [
        (r.change, r.why)
        for r in caplog.records
        if r.getMessage() == "step_write_dropped"
    ]


async def _asking(make_rig, hours: float | None, **kwargs):
    rig = await make_rig(ask_deadline_hours=hours, **kwargs)
    async with rig.client() as client:
        await rig.rule(client, "ask")
    return rig


async def _wait(rig, client, step_id: str = "req-1", **body) -> str:
    response = await rig.send(client, step_id, **body)
    assert response.json()["state"] == "waiting_on_owner", response.text
    return response.json()["session_id"]


async def _until_expired(rig, client, session_id: str, step_id: str = "req-1") -> dict:
    async with asyncio.timeout(5):
        while True:
            step = await rig.step(client, session_id, step_id)
            if step["state"] != "waiting_on_owner":
                return step
            await asyncio.sleep(0.002)


def _timers(rig) -> int:
    return len(rig.step_path.approval._timers)


async def _rows(rig, name: str) -> list[dict]:
    return await rig.mongo.collection(name).find({})


async def _statuses(rig) -> list[str]:
    return [row["status"] for row in await _rows(rig, "core_questions")]


async def _question(rig):
    """The one stored Question, as the timer holds it."""
    [row] = await _rows(rig, "core_questions")
    return await rig.step_path.approval.get(row["session_id"], row["question_id"])


async def test_an_unanswered_ask_fails_the_step(make_rig, pass_the_limit):
    rig = await _asking(make_rig, LATER)
    async with rig.client() as client:
        session_id = await _wait(rig, client)
        question_id = (await _question(rig)).question_id
        pass_the_limit()
        step = await _until_expired(rig, client, session_id)
        assert _reads(step) == EXPIRED
        assert step["error"]["code"] == "question_expired"
        assert step["error"]["message"] == MESSAGE
        frames = await rig.frames(session_id)
        assert [_reads(frame) for frame in frames] == [WAITING, EXPIRED]

        answer = await rig.answer(client, session_id, "approve", question_id)
        assert answer.status_code == 409, answer.text
        assert answer.json()["detail"]["code"] == "question_not_pending"
        steps = (await client.get(f"/sessions/{session_id}/steps")).json()["steps"]
        [question] = steps[0]["questions"]
        assert (question["outcome"], question["answers"]) == ("expired", [])
        assert question["answered_by"] is None
        assert question["resolved_at"] is not None
        assert (await rig.record(client, session_id))["waiting_question"] is None
    assert rig.stub.card_requests == [] and rig.stub.requests == []


async def test_the_limit_is_stored_with_the_question(make_rig):
    rig = await _asking(make_rig, 2)
    async with rig.client() as client:
        await _wait(rig, client)
    [row] = await _rows(rig, "core_questions")
    wait = ensure_utc(row["expires_at"]) - ensure_utc(row["asked_at"])
    assert wait == timedelta(hours=2)


async def test_without_a_limit_there_is_no_timer(make_rig):
    rig = await _asking(make_rig, None)
    async with rig.client() as client:
        await _wait(rig, client)
        [row] = await _rows(rig, "core_questions")
        assert row["expires_at"] is None
        assert _timers(rig) == 0
        await rig.restart()
        assert _timers(rig) == 0


@pytest.mark.parametrize("first", ["cancel", "expiry"])
async def test_an_expiry_and_a_cancel_end_the_step_once(make_rig, first):
    rig = await _asking(make_rig, LATER)
    async with rig.client() as client:
        session_id = await _wait(rig, client)
        question = await _question(rig)
        writes = {
            "cancel": lambda: client.post(f"/sessions/{session_id}/steps/req-1/cancel"),
            "expiry": lambda: rig.step_path.sessions.question_expired(
                session_id=session_id,
                step_id="req-1",
                question_id=question.question_id,
            ),
        }
        second = "expiry" if first == "cancel" else "cancel"
        late = CommitHold(rig.mongo, at="start")
        held = asyncio.create_task(writes[second]())
        await late.wait()
        await writes[first]()
        late.release.set()
        await held
        ended = {"cancel": ("failed", "canceled:client_canceled"), "expiry": EXPIRED}
        assert _reads(await rig.step(client, session_id, "req-1")) == ended[first]
        frames = await rig.frames(session_id)
        assert [_reads(frame) for frame in frames] == [WAITING, ended[first]]


@pytest.mark.parametrize("ended", ["approve", "refuse", "cancel", "close", "delete"])
async def test_an_ended_question_drops_its_timer_and_no_other(
    make_rig, pass_the_limit, caplog, ended
):
    agent = HeldAgent()
    rig = await _asking(make_rig, LATER, stub=agent.stub, transport=agent.transport)
    async with rig.client() as client:
        other = await _wait(rig, client, "other")
        session_id = await _wait(rig, client)
        assert _timers(rig) == 2
        path = f"/sessions/{session_id}"
        if ended in ("approve", "refuse"):
            response = await rig.answer(client, session_id, ended)
        elif ended == "delete":
            response = await client.delete(path)
        else:
            step = "/steps/req-1/cancel" if ended == "cancel" else "/close"
            response = await client.post(path + step)
        assert response.status_code == 200, response.text
        if ended == "approve":
            await until(lambda: agent.held == 1)
        await until(lambda: _timers(rig) == 1)
        assert _reads(await rig.step(client, other, "other")) == WAITING
        pass_the_limit()
        assert _reads(await _until_expired(rig, client, other, "other")) == EXPIRED
        assert _dropped(caplog) == []


async def test_a_failed_answer_keeps_the_timer(make_rig, pass_the_limit):
    rig = await _asking(make_rig, LATER)
    async with rig.client() as client:
        session_id = await _wait(rig, client)
        rig.mongo.fail_commit = RuntimeError("down")
        response = await rig.answer(client, session_id, "approve")
        assert response.status_code == 503, response.text
        assert _timers(rig) == 1
        pass_the_limit()
        assert _reads(await _until_expired(rig, client, session_id)) == EXPIRED


async def test_an_expiry_that_committed_goes_on_when_the_session_goes(
    make_rig, pass_the_limit
):
    """A close after the commit must not cut what follows it: telling the agent."""
    agent = HeldAgent(asks=1)
    rig = await make_rig(
        ask_deadline_hours=LATER, stub=agent.stub, transport=agent.transport
    )
    async with rig.client() as client:
        session_id = (await rig.send(client, "a")).json()["session_id"]
        await until(lambda: _timers(rig) == 1)
        hold = CommitHold(rig.mongo, at="committed")
        pass_the_limit()
        await hold.wait()
        response = await client.post(f"/sessions/{session_id}/close")
        assert response.status_code == 200, response.text
        hold.release.set()
        await until(lambda: _timers(rig) == 0)
        await rig.settle()
    assert agent.stub.canceled_task_ids == ["task-1"]


async def test_a_send_that_fails_to_ask_starts_no_timer(make_rig):
    rig = await _asking(make_rig, LATER)
    async with rig.client() as client:
        rig.mongo.fail_commit = RuntimeError("down")
        assert (await rig.send(client)).status_code == 503
    assert _timers(rig) == 0


async def test_a_restart_makes_the_timer_again(make_rig, pass_the_limit):
    rig = await _asking(make_rig, LATER)
    async with rig.client() as client:
        session_id = await _wait(rig, client)
        await rig.stop()
        assert _timers(rig) == 0
        assert await _statuses(rig) == ["pending"]
        await rig.restart()
        assert _timers(rig) == 1
        pass_the_limit()
        assert _reads(await _until_expired(rig, client, session_id)) == EXPIRED


async def test_an_overdue_question_expires_at_the_start(make_rig, pass_the_limit):
    rig = await _asking(make_rig, LATER)
    async with rig.client() as client:
        session_id = await _wait(rig, client)
        await rig.stop()
        pass_the_limit()
        assert await _statuses(rig) == ["pending"]
        # The limit of the ask stays, also without one for new asks.
        rig._options["ask_deadline_hours"] = None
        await rig.restart()
        assert _reads(await _until_expired(rig, client, session_id)) == EXPIRED


async def test_every_pending_question_gets_its_timer_at_the_start(
    make_rig, monkeypatch
):
    monkeypatch.setattr("approval.service.PENDING_PAGE", 2)
    rig = await _asking(make_rig, LATER)
    async with rig.client() as client:
        for number in range(5):
            await _wait(rig, client, f"req-{number}")
        await rig.restart()
        assert _timers(rig) == 5


async def test_an_expiry_that_fails_can_still_be_answered(
    make_rig, pass_the_limit, caplog
):
    rig = await _asking(make_rig, LATER)
    async with rig.client() as client:
        session_id = await _wait(rig, client)
        rig.mongo.fail_commit = RuntimeError("down")
        pass_the_limit()
        await until(lambda: _timers(rig) == 0)
        assert _dropped(caplog) == [("expire", "failed")]
        assert await _statuses(rig) == ["pending"]
        assert _reads(await rig.step(client, session_id, "req-1")) == WAITING
        await rig.answer(client, session_id)
        assert (await rig.ended(client, session_id, "req-1"))["state"] == "completed"


async def test_an_expiry_that_failed_is_made_at_the_next_start(
    make_rig, pass_the_limit
):
    rig = await _asking(make_rig, LATER)
    async with rig.client() as client:
        session_id = await _wait(rig, client)
        rig.mongo.fail_commit = RuntimeError("down")
        pass_the_limit()
        await until(lambda: _timers(rig) == 0)
        await rig.restart()
        assert _reads(await _until_expired(rig, client, session_id)) == EXPIRED


async def test_a_stop_during_the_expiry_leaves_the_question_for_the_next_start(
    make_rig, pass_the_limit
):
    rig = await _asking(make_rig, LATER)
    async with rig.client() as client:
        session_id = await _wait(rig, client)
        late = CommitHold(rig.mongo, at="start")
        pass_the_limit()
        await late.wait()
        await rig.stop()
        assert await _statuses(rig) == ["pending"]
        await rig.restart()
        assert _reads(await _until_expired(rig, client, session_id)) == EXPIRED


async def test_a_stop_between_the_asks_commit_and_its_timer_starts_none(make_rig):
    rig = await _asking(make_rig, LATER)
    async with rig.client() as client:
        hold = CommitHold(rig.mongo, at="committed")
        sending = asyncio.create_task(rig.send(client, "req-1"))
        await hold.wait()
        await rig.step_path.approval.stop()
        hold.release.set()
        response = await sending

    assert response.json()["state"] == "waiting_on_owner"
    assert _timers(rig) == 0
    assert await _statuses(rig) == ["pending"]


async def test_a_timer_wakes_at_the_limit(make_rig):
    """Not only when it looks at the clock again, a minute later."""
    rig = await _asking(make_rig, LATER)
    approval = rig.step_path.approval
    async with rig.client() as client:
        session_id = await _wait(rig, client)
        question = await _question(rig)
        approval.unwatch(session_id)
        soon = utcnow() + timedelta(milliseconds=20)
        approval.watch(replace(question, expires_at=soon))
        assert _reads(await _until_expired(rig, client, session_id)) == EXPIRED


async def test_a_timer_looks_at_the_clock_again(make_rig, pass_the_limit):
    """A machine that slept passes the limit while its timer waits."""
    rig = await _asking(make_rig, LATER)
    async with rig.client() as client:
        session_id = await _wait(rig, client)
        await asyncio.sleep(0.02)  # The timer took its first look, and sleeps.
        assert _timers(rig) == 1
        pass_the_limit()
        step = await _until_expired(rig, client, session_id)

    assert _reads(step) == EXPIRED
