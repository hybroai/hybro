"""What a client and the owner read of a Step that waits for the owner.

No Run exists during the wait, so every read takes it from the stored hold and
from the ``hitl_*`` records of the room log. Only the tests that say so run
the sweep: a read must not depend on it.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from models.session import SessionQuestionAnswer
from session.models import HoldStart, SessionRecord, StepHold
from session.owner_wait import QUESTION_EXPIRED
from session.projection import CLIENT_CANCELED, RUN_NOT_STARTED, denied_reason
from tests._owner_wait_harness import (
    NOW,
    ROOM,
    SESSION,
    FakeRun,
    fail_once,
    then,
    wait_world,
)
from tests.test_session_facade import AGENT, CI, OWNER

MESSAGE = "msg-1"


async def waiting(**values):
    world = await wait_world(**values)
    await world.send()
    return world


async def session_state(world) -> tuple[str, str | None]:
    status = await world.facade.check(SESSION, owner=OWNER, client=CI)
    assert [entry.state for entry in status.history][-1:] == [
        (await world.state(status.history[-1].step_id))[0]
    ]
    return status.state, status.reason


async def owner_state(world) -> str:
    record = await world.facade.record_for_owner(SESSION, owner=OWNER)
    (listed,) = (await world.facade.list_for_owner(owner=OWNER)).sessions
    assert listed.state == record.state
    return record.state


# -- Snapshots ---------------------------------------------------------------------


async def test_a_waiting_step_reads_the_same_everywhere():
    world = await waiting()

    assert await world.state() == ("waiting_on_owner", None)
    assert await session_state(world) == ("waiting_on_owner", None)
    assert await owner_state(world) == "waiting_on_owner"
    record = await world.facade.record_for_owner(SESSION, owner=OWNER)
    assert record.paused_agent_id == AGENT


@pytest.mark.parametrize(
    ("end", "state"),
    [
        ("deny", ("denied", denied_reason("rule_1"))),
        ("unreadable", ("failed", RUN_NOT_STARTED)),
        ("Reject", ("rejected", None)),
        ("owner", ("rejected", None)),
        ("expiry", ("failed", QUESTION_EXPIRED)),
        ("client", ("failed", CLIENT_CANCELED)),
    ],
)
async def test_an_end_without_a_run_reads_the_same_everywhere(end, state):
    world = await wait_world(
        "deny" if end == "deny" else "ask", approval_deadline_hours=1
    )
    if end == "unreadable":
        world.rules.error = RuntimeError("store down")
    await world.send()
    world.clock += timedelta(minutes=5)
    if end == "Reject":
        await world.answer("Reject")
    elif end == "owner":
        await world.owner_cancels()
    elif end == "expiry":
        await world.expire()
    elif end == "client":
        await world.cancel()

    assert await world.state() == state
    assert await session_state(world) == state
    assert await owner_state(world) == state[0]
    (step,) = (await world.facade.steps_for_owner(SESSION, owner=OWNER)).steps
    assert (step.state, step.reason) == state
    ended_at = (await world.step()).hold.changed_at
    assert step.finished_at == ended_at
    assert (step.started_at, step.duration_ms) == (None, None)
    status = await world.facade.check(SESSION, owner=OWNER, client=CI)
    assert status.updated_at == ended_at
    # The stream's last word is the same.
    frames = await world.stream()
    assert (frames[-1][2]["state"], frames[-1][2]["reason"]) == state


async def test_the_owner_sees_the_question_and_the_skill_during_the_wait():
    world = await waiting()

    (step,) = (await world.facade.steps_for_owner(SESSION, owner=OWNER)).steps

    assert (step.state, step.agent_name) == (
        "waiting_on_owner",
        "Travel Planner - Plan a trip",
    )
    (question,) = step.questions
    assert (question.asked_by, question.outcome) == ("system", "pending")


async def test_an_old_waiting_step_behind_a_newer_completed_one():
    """Neither its age nor a Run keeps it among the steps that are read."""
    world = await waiting()
    world.clock += timedelta(hours=3)
    world.rules.answer = "allow"
    newer = await world.ask("cr-2")
    world.router.runs[newer.user_message_id] = FakeRun("run-2", "cr-2")
    await world.router.log(world.router.runs[newer.user_message_id], "run_started", {})
    await world.router.settle(newer.user_message_id, "completed")

    assert await world.state("cr-2") == ("completed", None)
    status = await world.facade.check(SESSION, owner=OWNER, client=CI)
    assert status.state == "waiting_on_owner"
    assert await owner_state(world) == "waiting_on_owner"


async def test_a_waiting_session_outside_the_owners_newest_hundred_is_listed():
    world = await waiting()
    for number in range(101):
        await world.store.reserve(
            SessionRecord(
                session_id=f"newer-{number}",
                owner_user_id=OWNER.user_id,
                client_id=CI.client_id,
                conversation_id=f"room-{number + 2}",
                opened_at=NOW,
                last_activity_at=NOW + timedelta(hours=1),
            )
        )

    listed = await world.facade.list_for_owner(owner=OWNER)

    assert (listed.sessions[0].session_id, listed.sessions[0].state) == (
        SESSION,
        "waiting_on_owner",
    )
    assert len(listed.sessions) == 101


# -- After the approval, before any sweep ------------------------------------------


async def approved(**values):
    world = await waiting(**values)
    await world.answer("Approve")
    await world.idle()
    assert (await world.step()).hold.open is True
    return world


async def test_an_approved_step_follows_its_run_before_the_sweep():
    world = await approved()
    assert await world.state() == ("working", None)
    assert await session_state(world) == ("working", None)

    await world.router.settle(MESSAGE, "completed")

    assert await world.state() == ("completed", None)
    assert await session_state(world) == ("completed", None)
    assert await world.states() == ["waiting_on_owner", "working", "completed"]


async def test_an_approved_step_whose_start_failed_reads_failed_before_the_sweep():
    world = await waiting()
    world.router.start_error = RuntimeError("no such agent")
    await world.answer("Approve")
    await world.idle()

    assert await world.state() == ("failed", RUN_NOT_STARTED)
    assert await session_state(world) == ("failed", RUN_NOT_STARTED)
    assert await world.states() == ["waiting_on_owner", "failed"]


async def test_an_approved_step_whose_agent_asks_waits_again_before_the_sweep():
    world = await approved()
    await world.router.log(
        world.router.runs[MESSAGE],
        "run_waiting_input",
        {"interaction_id": "int-1", "request_ids": ["req-1"]},
    )

    assert await world.state() == ("waiting_on_owner", None)
    assert (await world.states())[-1] == "waiting_on_owner"


async def test_between_the_approval_and_its_start_the_step_works():
    world = await wait_world(starts=False)
    await world.send()
    world.clock += timedelta(hours=1)

    await world.answer("Approve")

    assert await world.state() == ("working", None)
    assert await session_state(world) == ("working", None)


# -- The stream ----------------------------------------------------------------------


async def test_an_opted_in_client_gets_the_question_and_its_status():
    world = await waiting(opted_in=True)

    frames = await world.stream()

    assert [event for _id, event, _data in frames] == ["question", "step_state"]
    question = frames[0][2]
    assert (question["status"], question["step_id"]) == ("with_owner", "cr-1")
    status = await world.facade.step_status(SESSION, "cr-1", owner=OWNER, client=CI)
    assert [q.question_id for q in status.questions] == [question["question_id"]]
    (tracked,) = status.question_states
    assert (tracked.status, tracked.asked_by) == ("with_owner", "system")

    await world.answer("Approve")
    status = await world.facade.step_status(SESSION, "cr-1", owner=OWNER, client=CI)
    (tracked,) = status.question_states
    assert (tracked.status, tracked.decision) == ("answered", "approve")


@pytest.mark.parametrize("opted_in", [True, False])
@pytest.mark.parametrize(
    ("answer", "state"), [("approve", "working"), ("refuse", "rejected")]
)
async def test_a_client_with_the_grant_answers_for_the_owner(opted_in, answer, state):
    world = await wait_world(opted_in=opted_in, granted=True)
    await world.send()
    status = await world.facade.step_status(SESSION, "cr-1", owner=OWNER, client=CI)
    shown = status.questions[0] if opted_in else status.question

    await world.facade.answer(
        SESSION,
        shown.question_id,
        SessionQuestionAnswer(answer=answer, by_person=True if opted_in else None),
        owner=OWNER,
        client=CI,
    )
    await world.idle()

    assert (await world.state())[0] == state
    assert len(world.router.started) == (1 if answer == "approve" else 0)
    (response,) = await world.approval.log("hitl_response")
    assert response["answered_by"] == "client"
    assert response["answered_by_client_id"] == CI.client_id


async def test_a_question_logged_after_the_end_does_not_reopen_the_step():
    """The cancel crossed the creation: terminal status, request, response."""
    world = await wait_world(opted_in=True)
    create = world.approval.service.request_interaction

    async def cancel_first(**values):
        world.approval.service.request_interaction = create
        await world.cancel()
        return await create(**values)

    world.approval.service.request_interaction = cancel_first
    await world.send()

    kinds = [
        record["kind"]
        for record in await world.approval.events.read_range(
            ROOM, after=-1, limit=100, include_skipped=False
        )
    ]
    assert kinds == [
        "processing_status",  # processing
        "processing_status",  # canceled
        "hitl_request",
        "hitl_response",
    ]
    frames = await world.stream()
    assert [(event, data["state"]) for _id, event, data in frames] == [
        ("step_state", "failed")
    ]
    # From a cursor after the end, the question still says nothing.
    assert await world.stream(after=frames[0][0]) == []
    assert await world.state() == ("failed", CLIENT_CANCELED)


async def test_a_question_logged_after_its_own_ending_reads_as_ended():
    """The cancel ended the question while its request was being logged."""
    world = await wait_world(opted_in=True)
    publisher = world.approval.publisher
    emit = publisher.emit_checked

    async def cancel_first(event):
        if event.event_type == "hitl_request":
            publisher.emit_checked = emit
            await world.cancel()
        return await emit(event)

    publisher.emit_checked = cancel_first
    await world.send()

    records = await world.approval.events.read_range(
        ROOM, after=-1, limit=100, include_skipped=False
    )
    kinds = [record["kind"] for record in records]
    assert kinds.index("hitl_response") < kinds.index("hitl_request")
    status = await world.facade.step_status(SESSION, "cr-1", owner=OWNER, client=CI)
    assert (status.state, status.reason) == ("failed", CLIENT_CANCELED)
    (tracked,) = status.question_states
    assert tracked.status == "canceled"
    (step,) = (await world.facade.steps_for_owner(SESSION, owner=OWNER)).steps
    (question,) = step.questions
    assert question.outcome == "canceled"


async def test_a_reconnect_during_the_wait_continues_where_it_was():
    world = await waiting()
    ((cursor, _event, _data),) = await world.stream()

    assert await world.stream(after=cursor) == []
    await world.answer("Approve")
    await world.idle()

    assert await world.states(after=cursor) == ["working"]


async def test_a_question_created_late_reaches_the_stream_with_its_card():
    """Until then the Step works: chat would cancel one that waits for an
    owner who has no card."""
    world = await wait_world()
    fail_once(world.approval.service, "request_interaction")
    await world.send()
    assert await world.states() == []
    assert await session_state(world) == ("working", None)

    await world.later()

    assert await world.states() == ["waiting_on_owner"]


async def test_every_record_names_the_request():
    world = await approved()
    await world.later()

    for payload in await world.approval.log():
        named = payload.get("client_request_id") or payload.get("correlation_id")
        assert named == "cr-1"


async def test_a_cancel_that_crosses_a_reject_shows_the_reject():
    world = await waiting()

    async def reject():
        await world.answer("Reject")

    then(world.waiter, "scan", reject)
    status = await world.cancel()

    assert status.state == "rejected"
    assert await world.states() == ["waiting_on_owner", "rejected"]


def test_a_hold_reads_its_stored_form_back():
    hold = StepHold(state="waiting", open=True, changed_at=NOW, start=HoldStart())

    assert StepHold.model_validate(hold.model_dump()) == hold
