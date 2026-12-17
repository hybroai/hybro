"""A send asks the owner's check rules before any Run exists.

Three places in ``SessionFacade.send`` can start a Run: a new Step, a recorded
Step whose message the engine stored only now, and a Step whose write failed.
Each of them starts one only when the rules allow the call.
"""

from __future__ import annotations

import pytest

from common.dto import ExecutionAck
from common.errors import AppError
from session.projection import RUN_NOT_STARTED
from tests._owner_wait_harness import SESSION, crash_after, then, wait_world
from tests.test_session_facade import (
    AGENT,
    CI,
    OWNER,
    Harness,
    make_harness,
    started,
)
from tests.test_session_reply import _held as held_for_client
from tests.test_session_reply import _reply as reply_to

HELD = [
    ("deny", "denied"),
    ("something new", "denied"),
    ("unreadable", "failed"),
    ("ask", "waiting"),
]


def rules_say(h, answer: str) -> None:
    if answer == "unreadable":
        h.rules.error = RuntimeError("store down")
    else:
        h.rules.answer = answer


def created(message_id: str) -> ExecutionAck:
    return ExecutionAck(
        conversation_id="conv-1",
        message_id=message_id,
        success=True,
        should_start_orchestration=True,
        preflight_outcome="ready",
    )


def members(h: Harness) -> list[str]:
    return h.rooms.rooms["conv-1"].agent_ids


# -- A new Step --------------------------------------------------------------------


async def test_an_allowed_send_starts_its_run_and_stores_no_hold():
    h = make_harness(on_schedule=[started("msg-1")])

    receipt = await h.send()

    assert h.rules.asked == [AGENT]
    assert len(h.engine.scheduled) == 1
    assert h.store.steps_by_session["sess-1"][0].hold is None
    assert receipt.state == "working"


@pytest.mark.parametrize(("answer", "state"), HELD)
async def test_a_call_that_is_not_allowed_starts_no_run(answer, state):
    h = make_harness()
    rules_say(h, answer)

    await h.send()

    assert h.engine.scheduled == []
    (step,) = h.store.steps_by_session["sess-1"]
    assert step.hold.state == state
    # The next send of the Session finds no claim left behind.
    assert "msg-1" in h.engine.released
    # The agent joins the room for every answer: the owner sees who was meant.
    assert members(h) == [AGENT]
    assert h.store.records["sess-1"].title == "Plan a weekend in Lyon"


@pytest.mark.parametrize(
    ("answer", "state"),
    [
        ("allow", "working"),
        ("ask", "waiting_on_owner"),
        ("deny", "denied"),
        ("unreadable", "failed"),
    ],
)
async def test_the_receipt_says_what_became_of_the_call(answer, state):
    world = await wait_world()
    rules_say(world, answer)

    receipt = await world.send()

    assert receipt.state == state
    assert receipt.status == "accepted"


async def test_the_question_waits_for_the_stored_skill_files_and_limit():
    world = await wait_world()

    await world.send(skill_id="book", time_limit_seconds=90)

    start = (await world.step()).hold.start
    assert (start.skill_id, start.time_limit_seconds) == ("book", 90)
    (shown,) = await world.approval.log("hitl_request")
    assert shown["prompt"].startswith("Allow this call to Travel Planner - book?")


async def test_a_repeat_never_asks_the_rules():
    world = await wait_world()
    await world.send()
    world.rules.answer = "allow"

    receipt = await world.send()

    assert receipt.state == "waiting_on_owner"
    assert world.rules.asked == [AGENT]
    assert world.router.started == []


async def test_a_repeat_after_a_reject_reads_rejected():
    world = await wait_world()
    await world.send()
    await world.answer("Reject")

    assert (await world.send()).state == "rejected"
    assert len(world.rules.asked) == 1


async def test_a_reply_reaches_the_agent_after_a_deny_rule_was_added():
    """A rule gates the start of a call, never a later message of that call."""
    h = await held_for_client()
    h.rules.asked.clear()
    h.rules.answer = "deny"

    await reply_to(h)

    assert len(h.approvals.reply_calls) == 1
    assert h.rules.asked == []


# -- Crossings inside the send -------------------------------------------------------


@pytest.mark.parametrize(("answer", "state"), HELD)
async def test_a_faster_repeat_that_stored_the_step_first_gets_the_hold(answer, state):
    world = await wait_world()
    rules_say(world, answer)

    async def repeat():
        # The engine has the message already, so the repeat starts nothing.
        receipt = await world.send()
        assert receipt.state == "working"

    then(world.engine, "execute", repeat)
    await world.send()

    assert (await world.step()).hold.state == state
    assert len(world.rules.asked) == 1
    assert world.router.started == []


async def test_a_client_cancel_that_came_before_the_hold_ends_the_step():
    world = await wait_world()

    async def repeat_then_cancel():
        await world.send()
        status = await world.cancel()
        assert status.state == "failed"

    then(world.engine, "execute", repeat_then_cancel)
    receipt = await world.send()

    assert receipt.state == "failed"
    step = await world.step()
    assert (step.hold, step.client_canceled_at is not None) == (None, True)
    assert await world.statuses() == ["canceled"]
    assert await world.question() is None
    assert world.router.started == []


@pytest.mark.parametrize("answer", ["deny", "ask", "unreadable"])
@pytest.mark.parametrize("ended", ["close", "delete"])
async def test_a_session_that_ended_meanwhile_refuses_the_send(answer, ended):
    world = await wait_world()
    rules_say(world, answer)
    ends = world.close if ended == "close" else world.delete
    check = world.rules.check_agent_call

    async def end_then_check(agent_id):
        await ends()
        return await check(agent_id)

    world.rules.check_agent_call = end_then_check
    with pytest.raises(AppError) as refused:
        await world.send()

    assert refused.value.code == (
        "session_closed" if ended == "close" else "session_not_found"
    )
    assert world.rooms.agent_adds == []
    assert world.router.started == []
    assert not await _open_question(world)
    if ended == "delete":
        assert await world.store.step(SESSION, "cr-1") is None
    else:
        await world.later()
        assert await world.nothing_due()


async def _open_question(world) -> bool:
    found = await world.approval.interaction_of("msg-1")
    return found is not None and found["status"] in ("materializing", "open")


# -- A recorded Step whose message was stored only now --------------------------------


@pytest.mark.parametrize(("answer", "state"), [("allow", None), *HELD])
async def test_a_recorded_step_whose_message_is_new_asks_the_rules(answer, state):
    h = make_harness()
    await h.send()
    h.engine.scheduled.clear()
    rules_say(h, answer)
    h.engine.acks = [created("msg-2")]

    await h.send(session_id="sess-1", client_label=None)

    (step,) = h.store.steps_by_session["sess-1"]
    assert (step.hold and step.hold.state) == state
    assert len(h.engine.scheduled) == (1 if answer == "allow" else 0)
    if state is not None:
        # The question, the start and the end go by the new message.
        assert step.user_message_id == "msg-2"


async def test_a_recorded_step_with_a_hold_is_not_asked_again():
    h = make_harness()
    h.rules.answer = "deny"
    await h.send()
    h.rules.answer = "allow"
    h.engine.acks = [created("msg-1")]

    receipt = await h.send(session_id="sess-1", client_label=None)

    assert receipt.state == "denied"
    assert h.rules.asked == [AGENT]
    assert h.engine.scheduled == []


# -- A failed Step write ---------------------------------------------------------------


def failing_write(h: Harness) -> None:
    async def record_step(_step):
        raise RuntimeError("store down")

    h.store.record_step = record_step


@pytest.mark.parametrize("answer", ["allow", "deny", "ask", "unreadable"])
async def test_a_failed_step_write_starts_only_an_allowed_call(answer):
    h = make_harness()
    rules_say(h, answer)
    failing_write(h)

    with pytest.raises(RuntimeError, match="store down"):
        await h.send()

    assert len(h.engine.scheduled) == (1 if answer == "allow" else 0)
    assert h.engine.released == ([] if answer == "allow" else ["msg-1"])


async def test_a_step_stored_by_a_write_that_failed_afterwards_goes_on():
    """The Step is there with its hold; only its send died."""
    world = await wait_world()
    crash_after(world.store, "record_step")
    with pytest.raises(BaseException, match="record_step"):
        await world.send()
    assert await world.question() is None

    await world.later()

    assert await world.state() == ("waiting_on_owner", None)


async def test_unreadable_rules_read_the_same_in_the_step():
    world = await wait_world()
    rules_say(world, "unreadable")
    await world.send()

    status = await world.facade.check(SESSION, owner=OWNER, client=CI)

    assert (status.state, status.reason) == ("failed", RUN_NOT_STARTED)
