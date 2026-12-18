"""``OwnerWait``: a Step that waits for the owner's answer to a check rule.

Against the real ``approval`` service and the real execution facade, over
in-memory stores (``tests/_owner_wait_harness.py``). A crash is a
``BaseException`` right after or before one write; ``later`` is the sweep of
the process that comes after it.
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from common.errors import AppError
from execution.orchestrator_routing import UnsupportedEnvelopeError
from session.owner_wait import QUESTION_EXPIRED
from session.projection import CLIENT_CANCELED, RUN_NOT_STARTED, denied_reason
from session.rule_question import step_question_id
from tests._owner_wait_harness import (
    ROOM,
    SESSION,
    Crash,
    agent,
    crash_after,
    crash_before,
    fail_once,
    then,
    wait_world,
)
from tests.test_session_facade import AGENT

MESSAGE = "msg-1"


async def waiting(**approval):
    """A Step whose question the owner has."""
    world = await wait_world(**approval)
    await world.send()
    assert await world.state() == ("waiting_on_owner", None)
    return world


async def approved_run():
    """A Step the owner approved, with its Run started and confirmed."""
    world = await waiting()
    await world.answer("Approve")
    await world.idle()
    return world


def hold_of(step) -> tuple:
    hold = step.hold
    return hold.state, hold.answer, hold.open, hold.pending_at is not None


# -- Asking -----------------------------------------------------------------------


async def test_an_allowed_call_has_no_hold():
    world = await wait_world("allow")

    assert (await world.ask()).hold is None


async def test_an_ask_rule_creates_the_question_and_the_step_waits():
    world = await waiting()

    step = await world.step()
    assert hold_of(step) == ("waiting", None, True, False)
    (shown,) = await world.approval.log("hitl_request")
    assert shown["prompt"] == (
        "Allow this call to Travel Planner - Plan a trip?\n\nPlan a trip"
    )
    assert shown["client_request_id"] == "cr-1"
    assert "run_id" not in shown
    assert world.router.started == []
    assert await world.statuses() == []


async def test_the_question_shows_the_text_without_mentions_and_names_the_files():
    world = await wait_world()
    record = await world.record()

    hold = await world.wait.ask(
        record,
        step_id="cr-1",
        agent=agent(),
        text=f"<@{AGENT}|Travel> Book it",
        files=True,
        start=(await world.ask()).hold.start,
    )

    assert hold.question == (
        "Allow this call to Travel Planner - Plan a trip?\n"
        "The call also sends these arguments, not shown: attachment_refs.\n\n"
        "Book it"
    )


@pytest.mark.parametrize("answer", ["deny", "something new"])
async def test_any_other_answer_denies_the_call(answer):
    world = await wait_world(answer)

    await world.send()

    assert await world.state() == ("denied", denied_reason("rule_1"))
    assert await world.statuses() == ["canceled"]
    assert await world.question() is None
    assert await world.nothing_due()
    await world.later()
    assert world.router.started == []


async def test_unreadable_rules_fail_the_step(caplog):
    world = await wait_world()
    world.rules.error = RuntimeError("store down")

    await world.send()

    assert await world.state() == ("failed", RUN_NOT_STARTED)
    assert await world.statuses() == ["failed"]
    assert world.router.started == []
    assert "session_rule_check_failed" in [r.getMessage() for r in caplog.records]


# -- Approving ---------------------------------------------------------------------


async def test_approval_starts_the_run_with_the_request_a_direct_allow_uses():
    world = await wait_world(opted_in=True)
    world.rules.answer = "allow"
    await world.send("direct", skill_id="book", time_limit_seconds=90)
    await world.idle()
    (direct,) = world.router.started
    world.router.started.clear()
    world.rules.answer = "ask"
    await world.send(skill_id="book", time_limit_seconds=90)

    await world.answer("Approve")
    await world.idle()

    (request,) = world.router.started
    # The Run reads the text and the files from the stored message.
    stored = {"message", "inline_file_ids", "sender_name"}
    assert request.model_dump(exclude=stored) == {
        **direct.model_dump(exclude=stored),
        "client_request_id": "cr-1",
    }
    assert (request.skill_id, request.time_limit_seconds) == ("book", 90)
    assert request.client_question_kinds == [
        "auth_challenge",
        "policy_decision",
        "questionnaire",
    ]
    assert await world.state() == ("working", None)


async def test_two_approvals_a_retry_and_the_sweep_start_one_run():
    world = await waiting()

    assert await asyncio.gather(
        world.wait.answered(SESSION, "cr-1", "approve"),
        world.wait.answered(SESSION, "cr-1", "approve"),
    ) == [True, True]
    assert await world.wait.answered(SESSION, "cr-1", "approve") is True
    await world.later()
    await world.later()

    assert len(world.router.started) == 1
    # The second answer of another kind is refused, and changes nothing.
    assert await world.wait.answered(SESSION, "cr-1", "reject") is False
    assert hold_of(await world.step()) == ("approved", "approve", False, False)


async def test_a_start_still_pending_in_this_process_is_not_repeated():
    world = await wait_world(starts=False)
    await world.send()
    await world.answer("Approve")
    world.wait.enable_starts()
    step = await world.step()

    await asyncio.gather(world.wait._finish(step), world.wait._finish(step))
    await world.idle()

    assert len(world.router.started) == 1


async def test_an_approval_before_starts_are_enabled_is_started_by_the_sweep():
    world = await wait_world(starts=False)
    await world.send()
    await world.answer("Approve")
    await world.later()
    assert world.router.started == []
    assert await world.state() == ("working", None)

    world.wait.enable_starts()
    await world.later()

    assert len(world.router.started) == 1


async def test_a_rule_changed_during_the_wait_does_not_matter():
    world = await waiting()
    world.rules.answer = "deny"

    await world.answer("Approve")
    await world.idle()

    assert len(world.router.started) == 1
    assert len(world.rules.asked) == 1


async def test_a_start_that_fails_is_not_tried_again():
    """The client already read ``failed``."""
    world = await waiting()
    world.router.start_error = RuntimeError("no such agent")

    assert (await world.answer("Approve"))["status"] != "canceled"
    await world.idle()

    assert await world.state() == ("failed", RUN_NOT_STARTED)
    world.router.start_error = None
    await world.later()
    assert world.router.started == []
    assert hold_of(await world.step()) == ("approved", "approve", False, False)


async def test_a_slow_start_that_fails_during_the_sweep_is_not_tried_again():
    """It fails after the sweep read the log and before it would schedule."""
    world = await waiting()
    start = world.router.process_room_user_message
    began, fail = asyncio.Event(), asyncio.Event()

    async def slow(*_args, **_kwargs):
        began.set()
        await fail.wait()
        raise RuntimeError("no such agent")

    async def fails_now():
        world.router.process_room_user_message = start
        fail.set()
        await world.idle()

    world.router.process_room_user_message = slow
    await world.answer("Approve")
    await began.wait()
    then(world.router, "has_run", fails_now)
    world.clock += world.seconds(31)
    await world.wait.finish_due()
    await fails_now()
    assert await world.state() == ("failed", RUN_NOT_STARTED)
    await world.later()

    assert world.router.started == []
    assert await world.state() == ("failed", RUN_NOT_STARTED)
    assert hold_of(await world.step()) == ("approved", "approve", False, False)


async def test_two_crossing_starts_start_nothing_after_one_failed():
    """The answer's own start stalls in a read until the sweep is at the same
    place, then fails."""
    world = await waiting()
    start = world.router.process_room_user_message
    stalled, resume = asyncio.Event(), asyncio.Event()

    async def fails(*_args, **_kwargs):
        world.router.process_room_user_message = start
        raise RuntimeError("no such agent")

    async def stall():
        stalled.set()
        await resume.wait()

    async def goes_on():
        resume.set()
        await answer
        await world.idle()

    world.router.process_room_user_message = fails
    then(world.router, "has_run", stall)
    answer = asyncio.create_task(world.answer("Approve"))
    await stalled.wait()
    then(world.router, "has_run", goes_on)
    world.clock += world.seconds(31)
    await world.wait.finish_due()
    await goes_on()
    await world.later()

    assert world.router.started == []
    assert await world.state() == ("failed", RUN_NOT_STARTED)


async def test_a_lost_cancel_of_a_run_that_goes_on_is_repeated():
    """The client's cancel crossed the start, and the starter's own cancel
    failed; the start's task lasts as long as the Run."""
    world = await waiting()
    world.router.task_lasts = True
    schedule = world.engine.schedule_orchestration

    async def cancel_before_the_start():
        then(world.store, "step", world.cancel)

    async def run_exists():
        while MESSAGE not in world.router.runs:
            await asyncio.sleep(0)

    def scheduled(*args):
        schedule(*args)
        then(world.store, "get", run_exists)
        world.router.cancel_results.append(RuntimeError("store down"))

    then(world.router, "has_run", cancel_before_the_start)
    world.engine.schedule_orchestration = scheduled
    await world.answer("Approve")
    run = world.router.runs[MESSAGE]
    assert (run.status, world.router.cancel_results) == ("active", [])

    world.clock += world.seconds(31)
    await world.wait.finish_due()

    assert run.status == "canceled"
    await world.idle()
    assert await world.state() == ("failed", CLIENT_CANCELED)


async def test_a_cancel_that_meets_a_run_that_just_completed_changes_nothing():
    """The Run completed and its settlement is not logged yet; the hold still
    has its marker."""
    world = await approved_run()
    assert (await world.step()).hold.pending_at is not None
    world.router.runs[MESSAGE].status = "completed"

    status = await world.cancel()

    assert (status.state, status.reason) == ("working", None)
    step = await world.step()
    assert step.client_canceled_at is None
    assert step.hold.cancel_requested_at is not None
    await world.router.settle(MESSAGE, "completed")
    assert await world.state() == ("completed", None)
    await world.later()
    assert world.router.runs[MESSAGE].status == "completed"
    assert world.router.cancels == [(MESSAGE, "user_requested")]
    assert await world.state() == ("completed", None)
    assert await world.nothing_due()


async def test_a_start_canceled_before_its_run_is_not_made_again():
    """The sweep crosses the write of the cancel's status: the canceled task
    has ended, and the log does not show it yet."""
    world = await waiting()
    start = world.router.process_room_user_message
    began, ends = asyncio.Event(), asyncio.Event()
    emit = world.engine._emit_orchestration_status

    async def slow(*_args, before_run_start, **_kwargs):
        began.set()
        await ends.wait()
        world.router.process_room_user_message = start
        assert before_run_start() is False

    async def slow_write(*args, **kwargs):
        world.engine._emit_orchestration_status = emit
        ends.set()
        await world.idle()
        await world.wait.finish_due()
        return await emit(*args, **kwargs)

    world.router.process_room_user_message = slow
    await world.answer("Approve")
    await began.wait()
    world.clock += world.seconds(31)
    world.engine._emit_orchestration_status = slow_write

    status = await world.cancel()
    await world.idle()

    assert (status.state, status.reason) == ("failed", CLIENT_CANCELED)
    assert world.router.started == []
    step = await world.step()
    assert step.hold.state == "canceled"
    assert step.client_canceled_at is not None
    await world.later()
    assert await world.state() == ("failed", CLIENT_CANCELED)
    assert world.router.started == []
    assert await world.statuses() == ["canceled"]
    assert await world.nothing_due()


async def approved_unstarted():
    """A Step the owner approved whose start has not been scheduled yet."""
    world = await wait_world(starts=False)
    await world.send()
    await world.answer("Approve")
    world.wait.enable_starts()
    step = await world.step()
    assert (step.hold.state, step.hold.pending_at is not None) == ("approved", True)
    assert world.router.started == []
    return world


async def slow_start(world):
    """Approve; the start's task stays pending until ``go`` is set, then
    starts as usual. Returns ``go``."""
    world.clock += world.seconds(60)
    start = world.router.process_room_user_message
    began, go = asyncio.Event(), asyncio.Event()

    async def slow(*args, **kwargs):
        began.set()
        await go.wait()
        world.router.process_room_user_message = start
        await start(*args, **kwargs)

    world.router.process_room_user_message = slow
    await world.answer("Approve")
    await began.wait()
    return go


async def test_a_cancel_is_marked_before_the_engine_is_asked():
    world = await approved_run()
    cancel = world.engine.cancel
    seen = []

    async def asked(*args, **kwargs):
        seen.append(await world.step())
        return await cancel(*args, **kwargs)

    world.engine.cancel = asked
    await world.cancel()

    (step,) = seen
    assert step.hold.cancel_requested_at == world.clock
    assert step.client_canceled_at is None
    assert (await world.step()).client_canceled_at is not None
    assert await world.state() == ("failed", CLIENT_CANCELED)


async def test_a_cancel_that_dies_after_its_mark_starts_nothing():
    world = await approved_unstarted()
    crash_before(world.engine, "cancel")
    with pytest.raises(Crash):
        await world.cancel()

    world.restart()
    await world.later()

    assert world.router.started == []
    assert await world.state() == ("failed", CLIENT_CANCELED)
    step = await world.step()
    assert step.client_canceled_at == step.hold.cancel_requested_at
    assert step.client_canceled_at is not None
    await world.later()
    assert await world.nothing_due()
    assert world.router.started == []


async def test_a_cancel_the_engine_fails_starts_nothing_later():
    world = await approved_unstarted()
    fail_once(world.router, "route_cancellation_by_user_message")

    with pytest.raises(AppError) as failed:
        await world.cancel()
    assert failed.value.code == "execution_error"
    assert await world.state() == ("working", None)

    await world.later()

    assert world.router.started == []
    assert await world.state() == ("failed", CLIENT_CANCELED)
    await ended_for_the_client(world)


async def ended_for_the_client(world):
    """The sweep ended the Step with the client's own time and one status,
    and its marker goes after the crossing window."""
    step = await world.step()
    assert step.client_canceled_at == step.hold.cancel_requested_at
    assert step.client_canceled_at is not None
    assert await world.statuses() == ["canceled"]
    await world.later()
    assert await world.nothing_due()
    assert world.router.started == []


async def test_a_failed_cancel_mark_asks_no_engine(caplog):
    world = await approved_unstarted()
    fail_once(world.store, "request_hold_cancel")
    asked = []
    cancel = world.engine.cancel

    async def counted(*args, **kwargs):
        asked.append(args)
        return await cancel(*args, **kwargs)

    world.engine.cancel = counted

    with pytest.raises(AppError) as failed:
        await world.cancel()

    assert failed.value.code == "execution_error"
    assert asked == []
    assert "session_step_cancel_failed" in [r.getMessage() for r in caplog.records]
    step = await world.step()
    assert (step.hold.cancel_requested_at, step.client_canceled_at) == (None, None)
    assert await world.state() == ("working", None)


async def test_a_canceled_start_whose_status_and_mark_were_lost_is_not_made_again():
    world = await waiting()
    go = await slow_start(world)
    world.approval.publisher.lose.append("processing_status")
    fail_once(world.store, "mark_step_canceled")

    with pytest.raises(AppError) as failed:
        await world.cancel()
    assert failed.value.code == "execution_error"
    go.set()
    await world.idle()
    assert (await world.step()).client_canceled_at is None

    await world.later()

    assert world.router.started == []
    assert await world.state() == ("failed", CLIENT_CANCELED)
    await ended_for_the_client(world)


async def test_a_failed_cancel_of_a_pending_start_lets_it_run_once():
    world = await waiting()
    go = await slow_start(world)
    fail_once(world.router, "route_cancellation_by_user_message")

    with pytest.raises(AppError):
        await world.cancel()
    step = await world.step()
    assert step.hold.cancel_requested_at is not None
    assert step.client_canceled_at is None

    world.clock += world.seconds(31)
    await world.wait.finish_due()
    assert (await world.step()).hold.state == "approved"
    assert world.router.started == []

    go.set()
    await world.idle()
    await world.later()

    assert len(world.router.started) == 1
    assert world.router.runs[MESSAGE].status == "active"
    assert await world.state() == ("working", None)


async def test_a_failed_cancel_of_a_live_run_is_not_repeated_by_the_sweep():
    world = await approved_run()
    assert (await world.step()).hold.pending_at is not None
    world.router.cancel_results.append(RuntimeError("engine down"))

    with pytest.raises(AppError):
        await world.cancel()
    assert (await world.step()).hold.cancel_requested_at is not None

    await world.later()
    await world.later()

    assert world.router.runs[MESSAGE].status == "active"
    assert await world.state() == ("working", None)
    assert await world.nothing_due()
    status = await world.cancel()
    assert (status.state, status.reason) == ("failed", CLIENT_CANCELED)
    assert world.router.runs[MESSAGE].status == "canceled"


async def test_a_close_after_the_mark_reads_closed():
    world = await approved_unstarted()
    fail_once(world.router, "route_cancellation_by_user_message")
    with pytest.raises(AppError):
        await world.cancel()
    assert (await world.step()).hold.cancel_requested_at is not None
    fail_once(world.store, "move_hold")
    await world.close()
    assert (await world.step()).hold.state == "approved"

    await world.later()

    step = await world.step()
    assert (step.hold.state, step.client_canceled_at) == ("canceled", None)
    assert await world.state() == ("closed", None)
    assert world.router.started == []
    world.clock += world.seconds(31)
    await world.delete()
    assert await world.store.get(SESSION) is None


async def test_an_unknown_skill_fails_after_the_approval_and_sends_nothing():
    """The owner is asked first; only the Run reads the card of the agent.

    That such a Run calls no agent is
    ``test_a_named_skill_the_agent_lacks_fails_before_any_call``.
    """
    world = await wait_world()
    await world.send(skill_id="cars")
    assert await world.state() == ("waiting_on_owner", None)
    (shown,) = await world.approval.log("hitl_request")
    assert "cars" in shown["prompt"]

    await world.answer("Approve")
    await world.idle()
    (started,) = world.router.started
    assert started.skill_id == "cars"
    await world.router.settle(MESSAGE, "failed")

    assert (await world.state())[0] == "failed"
    await world.later()
    assert len(world.router.started) == 1


async def test_an_agent_removed_during_the_wait_fails_the_step():
    """The agent is read when the Run starts, not when the owner was asked."""
    world = await waiting()
    world.router.start_error = UnsupportedEnvelopeError(
        "orchestrator candidate scope resolved to zero agents"
    )

    await world.answer("Approve")
    await world.idle()

    assert await world.state() == ("failed", RUN_NOT_STARTED)
    assert world.router.started == []


async def test_two_waiting_steps_are_answered_apart():
    world = await waiting()
    await world.send("cr-2", text="Book it")

    await world.answer("Reject", "cr-1")
    assert await world.state("cr-1") == ("rejected", None)
    assert await world.state("cr-2") == ("waiting_on_owner", None)

    await world.answer("Approve", "cr-2")
    await world.idle()
    assert [r.client_request_id for r in world.router.started] == ["cr-2"]


async def test_the_start_is_confirmed_only_once_the_log_shows_it():
    world = await waiting()
    world.router.log_start = False
    await world.answer("Approve")
    await world.idle()

    await world.later()
    assert hold_of(await world.step()) == ("approved", "approve", True, True)
    assert await world.state() == ("working", None)

    run = world.router.runs[MESSAGE]
    await world.router.log(run, "run_started", {"user_message_id": MESSAGE})
    await world.later()
    assert hold_of(await world.step()) == ("approved", "approve", False, False)
    assert len(world.router.started) == 1


# -- The other answers ------------------------------------------------------------


async def test_a_reject_ends_the_step_and_the_question_is_applied():
    world = await waiting()

    await world.answer("Reject")

    assert await world.state() == ("rejected", None)
    assert hold_of(await world.step()) == ("refused", "reject", False, False)
    assert await world.statuses() == ["canceled"]
    assert (await world.question())["status"] == "applied"
    assert await world.wait.answered(SESSION, "cr-1", "reject") is True
    assert await world.wait.answered(SESSION, "cr-1", "approve") is False
    assert await world.later() == 0
    assert world.router.started == []


async def test_an_owner_cancel_rejects_the_step():
    world = await waiting()

    await world.owner_cancels()

    assert await world.state() == ("rejected", None)
    assert hold_of(await world.step()) == ("refused", None, False, False)
    assert await world.statuses() == ["canceled"]


async def test_an_expired_question_fails_the_step():
    world = await waiting(approval_deadline_hours=1)

    await world.expire()

    assert await world.state() == ("failed", QUESTION_EXPIRED)
    assert await world.statuses() == ["failed"]
    assert await world.nothing_due()


# -- Crashes: one row of the plan's table each -------------------------------------


async def test_a_crash_before_the_question_leaves_it_to_the_sweep():
    world = await wait_world()
    crash_before(world.approval.service, "request_interaction")
    with pytest.raises(Crash):
        await world.send()
    # Not "waiting on the owner": the owner has no card yet.
    assert await world.state() == ("working", None)

    world.restart()
    await world.later()

    assert await world.state() == ("waiting_on_owner", None)
    assert await world.nothing_due()


async def test_a_question_that_could_not_be_created_is_created_by_the_sweep(caplog):
    world = await wait_world()
    fail_once(world.approval.service, "request_interaction")

    await world.send()

    assert await world.state() == ("working", None)
    assert "session_rule_ask_failed" in [r.getMessage() for r in caplog.records]
    await world.later()
    assert await world.state() == ("waiting_on_owner", None)


async def test_an_empty_creation_is_a_failed_one():
    world = await wait_world()
    create = world.approval.service.request_interaction

    async def nothing(**_kwargs):
        world.approval.service.request_interaction = create
        return None

    world.approval.service.request_interaction = nothing
    await world.send()

    assert await world.state() == ("working", None)
    await world.later()
    assert await world.state() == ("waiting_on_owner", None)


async def test_a_question_that_is_never_created_fails_its_step_after_ten_minutes():
    world = await wait_world()

    async def down(**_kwargs):
        raise RuntimeError("approval down")

    world.approval.service.request_interaction = down
    await world.send()
    await world.later(300)
    assert await world.state() == ("working", None)

    await world.later(301)

    assert await world.state() == ("failed", RUN_NOT_STARTED)
    assert await world.statuses() == ["failed"]
    assert await world.nothing_due()


async def test_a_crash_while_the_question_is_written():
    world = await wait_world()
    crash_after(world.approval.lifecycle, "materialize_interaction")
    with pytest.raises(Crash):
        await world.send()
    assert (await world.question())["status"] == "materializing"

    world.restart()
    await world.later()

    assert await world.state() == ("waiting_on_owner", None)
    assert len(await world.approval.log("hitl_request")) == 1


async def test_a_crash_after_the_question_only_leaves_a_marker():
    world = await wait_world()
    crash_after(world.approval.service, "request_interaction")
    with pytest.raises(Crash):
        await world.send()
    version = (await world.question())["version"]
    world.restart()

    assert await world.later() == 1

    assert (await world.question())["version"] == version
    assert len(await world.approval.log("hitl_request")) == 1
    assert hold_of(await world.step()) == ("waiting", None, True, False)


async def test_a_lost_question_event_is_logged_by_the_sweep():
    """The question is open, and nobody saw it. Creating it again would raise
    its version, and a loaded Inbox page could not cancel it."""
    world = await wait_world()
    world.approval.publisher.lose.append("hitl_request")
    await world.send()
    assert await world.state() == ("working", None)
    assert await world.approval.log("hitl_request") == []
    version = (await world.question())["version"]

    await world.later()

    assert len(await world.approval.log("hitl_request")) == 1
    assert (await world.question())["version"] == version
    assert await world.state() == ("waiting_on_owner", None)
    assert await world.nothing_due()


@pytest.mark.parametrize(
    "status", ["expired", "canceled", "applied", "answers_recorded", "applying"]
)
async def test_a_lost_question_that_moved_on_is_left_to_approval(status):
    """Nobody saw the question, and it was answered or ended before the Step
    heard: the sweep neither creates it again nor ends the Step itself."""
    world = await wait_world()
    world.approval.publisher.lose.append("hitl_request")
    await world.send()
    await world.approval.lifecycle._interactions.update_one(
        {"status": "open"}, {"$set": {"status": status}}
    )
    version = (await world.question())["version"]
    created = []
    create = world.approval.service.request_interaction

    async def counted(**kwargs):
        created.append(kwargs)
        return await create(**kwargs)

    world.approval.service.request_interaction = counted

    await world.later(601)

    assert created == []
    assert (await world.question())["version"] == version
    step = await world.step()
    assert hold_of(step) == ("waiting", None, True, True)
    assert not await world.nothing_due()


async def test_a_question_whose_event_another_writer_holds_keeps_the_marker():
    """The approval reconciler holds the question's projection while it is
    created, so its creation logs nothing and raises nothing."""
    world = await wait_world()
    persistence = world.approval.service.persistence
    claim = persistence.claim_hitl_open_projection

    async def held(request_id, claim_id):
        persistence.claim_hitl_open_projection = claim
        await claim(request_id, "reconciler")
        return None

    persistence.claim_hitl_open_projection = held
    await world.send()

    assert await world.approval.log("hitl_request") == []
    assert hold_of(await world.step()) == ("waiting", None, True, True)
    await world.later()
    assert hold_of(await world.step()) == ("waiting", None, True, True)

    # The holder's claim ends; the sweep logs the question.
    row = await world.approval.row(step_question_id(MESSAGE))
    await persistence.release_hitl_open_projection(row["request_id"], "reconciler")
    await world.later()

    assert len(await world.approval.log("hitl_request")) == 1
    assert await world.state() == ("waiting_on_owner", None)
    assert await world.nothing_due()


async def test_a_question_event_that_stays_lost_keeps_the_marker():
    world = await wait_world()
    world.approval.publisher.lose += ["hitl_request"] * 2
    await world.send()

    await world.later()
    assert not await world.nothing_due()

    await world.later()
    assert await world.state() == ("waiting_on_owner", None)


async def test_a_crash_before_session_was_told_the_answer():
    world = await waiting()
    crash_before(world.wait, "answered")
    with pytest.raises(Crash):
        await world.answer("Approve")

    world.restart()
    await world.approval.expire_leases()
    await world.approval.reconciler.reconcile_lifecycle()
    await world.idle()

    assert len(world.router.started) == 1


async def test_a_crash_between_the_approval_and_the_start():
    world = await waiting()
    crash_after(world.store, "move_hold")
    with pytest.raises(Crash):
        await world.answer("Approve")
    assert world.router.started == []

    world.restart()
    await world.later()

    assert len(world.router.started) == 1


async def test_a_crash_after_scheduling_and_before_the_run():
    world = await waiting()
    await world.answer("Approve")
    for task in list(world.engine._inflight):
        task.cancel()
    await world.idle()
    assert world.router.runs == {}

    world.restart()
    await world.later()

    assert len(world.router.started) == 1


async def test_the_step_of_a_session_deleted_meanwhile_is_removed():
    world = await wait_world()
    step = await world.ask()
    await world.wait._create_question(await world.record(), step)
    world.mongo.collection("sessions").rows.clear()

    await world.later()

    assert await world.store.step(SESSION, "cr-1") is None
    assert (await world.approval.interaction_of(MESSAGE))["status"] == "canceled"


async def test_an_error_after_the_approval_was_stored_does_not_lose_it(caplog):
    world = await waiting()
    fail_once(world.engine, "has_run")

    result = await world.answer("Approve")

    assert result["status"] != "canceled"
    assert "session_owner_wait_failed" in [r.getMessage() for r in caplog.records]
    assert world.router.started == []
    await world.later()
    assert len(world.router.started) == 1


@pytest.mark.parametrize("answer", ["Reject", None])
async def test_a_lost_terminal_status_is_logged_by_the_sweep(answer):
    world = await waiting()
    world.approval.publisher.lose.append("processing_status")

    if answer:
        await world.answer(answer)
    else:
        await world.owner_cancels()
    assert await world.statuses() == []
    assert await world.state() == ("rejected", None)
    ended_at = (await world.step()).hold.changed_at

    await world.later()

    assert await world.statuses() == ["canceled"]
    assert await world.nothing_due()
    assert (await world.step()).hold.changed_at == ended_at


@pytest.mark.parametrize("crash", ["move_hold", "withdraw", "log"])
async def test_a_crash_while_a_step_ends_is_finished_by_the_sweep(crash):
    world = await waiting()
    if crash == "move_hold":
        crash_after(world.store, "move_hold")
    elif crash == "withdraw":
        crash_after(world.approval.service, "withdraw_interaction")
    else:
        crash_after(world.engine, "end_unstarted")
    with pytest.raises(Crash):
        await world.cancel()

    world.restart()
    await world.later()

    assert await world.state() == ("failed", CLIENT_CANCELED)
    assert await world.statuses() == ["canceled"]
    assert (await world.question())["status"] == "canceled"
    assert await world.nothing_due()


async def test_a_hold_that_keeps_failing_does_not_block_the_others():
    world = await wait_world()
    for step_id in ("cr-1", "cr-2"):
        crash_before(world.approval.service, "request_interaction")
        with pytest.raises(Crash):
            await world.send(step_id)
        world.clock += world.seconds(1)
    create = world.approval.service.request_interaction

    async def one_down(**values):
        if values["user_message_id"] == MESSAGE:
            raise RuntimeError("approval down")
        return await create(**values)

    world.approval.service.request_interaction = one_down
    world.clock += world.seconds(40)

    assert await world.wait.finish_due(limit=1) == 0
    assert await world.wait.finish_due(limit=1) == 1
    assert await world.state("cr-2") == ("waiting_on_owner", None)


# -- Each event against the approval ------------------------------------------------


async def test_a_client_cancel_withdraws_the_question():
    world = await waiting()

    status = await world.cancel()

    assert (status.state, status.reason) == ("failed", CLIENT_CANCELED)
    assert (await world.question())["status"] == "canceled"
    assert await world.statuses() == ["canceled"]
    step = await world.step()
    assert hold_of(step) == ("canceled", None, False, False)
    assert step.client_canceled_at is not None
    assert await world.wait.answered(SESSION, "cr-1", "approve") is False


@pytest.mark.parametrize("ends", ["client", "Reject", "owner"])
async def test_a_cancel_of_a_step_that_never_ran_asks_no_engine(ends):
    """A Step whose wait ended without an approval never had a Run."""
    world = await waiting()
    if ends == "Reject":
        await world.answer("Reject")
    elif ends == "owner":
        await world.owner_cancels()
    engine_cancels = []
    cancel = world.engine.cancel

    async def counted(*args, **kwargs):
        engine_cancels.append(args)
        return await cancel(*args, **kwargs)

    world.engine.cancel = counted
    marks = []
    mark = world.store.mark_step_canceled

    async def counted_mark(*args, **kwargs):
        marks.append(args)
        return await mark(*args, **kwargs)

    world.store.mark_step_canceled = counted_mark

    first = await world.cancel()
    again = await world.cancel()

    assert engine_cancels == [] and marks == []
    assert (again.state, again.reason) == (first.state, first.reason)


async def test_a_close_ends_a_waiting_step():
    world = await waiting()

    await world.close()

    assert await world.state() == ("closed", None)
    assert (await world.question())["status"] == "canceled"
    assert await world.statuses() == ["canceled"]
    assert (await world.record()).close_pending_at is None


async def test_a_delete_ends_a_waiting_step():
    world = await waiting()

    await world.delete()

    assert await world.store.get(SESSION) is None
    assert await world.store.step(SESSION, "cr-1") is None
    assert (await world.approval.interaction_of(MESSAGE))["status"] == "canceled"
    assert world.containers.deleted == [(ROOM, f"session:{SESSION}")]


@pytest.mark.parametrize("event", ["cancel", "close"])
async def test_an_event_after_the_approval_cancels_the_run(event):
    world = await approved_run()

    await (world.cancel() if event == "cancel" else world.close())

    assert world.router.runs[MESSAGE].status == "canceled"
    assert (await world.state())[0] == ("failed" if event == "cancel" else "closed")
    await world.later()
    assert len(world.router.started) == 1
    assert await world.nothing_due()


async def test_a_close_hours_after_the_send_finds_the_late_run():
    """The message is past its start grace, and its Run newer than the list
    of Runs the close read."""
    world = await waiting()
    world.clock += world.seconds(7200)
    await world.answer("Approve")
    await world.idle()
    runs = world.router.get_runs_for_room

    async def none_yet(_conversation_id):
        world.router.get_runs_for_room = runs
        return []

    world.router.get_runs_for_room = none_yet
    await world.close()

    assert world.router.runs[MESSAGE].status == "canceled"


@pytest.mark.parametrize("event", ["close", "delete"])
async def test_an_end_right_after_a_fast_call_keeps_its_result(event):
    world = await approved_run()
    await world.router.settle(MESSAGE, "completed")
    assert (await world.state())[0] == "completed"

    await (world.close() if event == "close" else world.delete())

    assert world.router.runs[MESSAGE].status == "completed"
    if event == "close":
        assert (await world.state())[0] == "completed"
        assert (await world.record()).close_pending_at is None
    else:
        assert await world.store.get(SESSION) is None


async def test_a_delete_after_a_failed_start_is_finished_at_once():
    """The log shows that no Run comes, so nothing is waited for."""
    world = await waiting()
    world.clock += world.seconds(60)
    world.router.start_error = RuntimeError("no such agent")
    await world.answer("Approve")
    await world.idle()

    await world.delete()

    assert await world.store.get(SESSION) is None


@pytest.mark.parametrize("event", ["close", "delete"])
@pytest.mark.parametrize("ended", ["deny", "reject"])
async def test_an_end_right_after_a_refusal_is_finished_at_once(event, ended):
    """No start grace: there was never a Run to look for."""
    world = await wait_world("deny" if ended == "deny" else "ask")
    await world.send()
    if ended == "reject":
        await world.answer("Reject")

    await (world.close() if event == "close" else world.delete())

    if event == "close":
        assert (await world.record()).close_pending_at is None
        assert (await world.state())[0] == ("denied" if ended == "deny" else "rejected")
    else:
        assert await world.store.get(SESSION) is None


@pytest.mark.parametrize("ends", ["Reject", "owner", "expiry"])
async def test_a_client_cancel_that_lost_changes_no_final_state(ends):
    world = await waiting(approval_deadline_hours=1)

    async def first():
        if ends == "Reject":
            await world.answer("Reject")
        elif ends == "owner":
            await world.owner_cancels()
        else:
            await world.expire()

    # The cancel read the Step before the owner's end and moves it after.
    then(world.waiter, "scan", first)
    status = await world.cancel()

    wanted = ("failed", QUESTION_EXPIRED) if ends == "expiry" else ("rejected", None)
    assert (status.state, status.reason) == wanted
    assert (await world.step()).client_canceled_at is None


async def test_a_client_cancel_that_lost_to_the_approval_cancels_the_run():
    world = await waiting()

    async def approve():
        await world.answer("Approve")
        await world.idle()

    then(world.waiter, "scan", approve)
    status = await world.cancel()

    assert (status.state, status.reason) == ("failed", CLIENT_CANCELED)
    assert world.router.cancels == [(MESSAGE, "user_requested")]


async def test_a_close_that_crosses_the_approval_lets_no_run_go_on():
    """The starter holds the Step it read; the close comes, then it starts."""
    world = await waiting()
    then(world.store, "move_hold", world.close)

    await world.answer("Approve")
    await world.idle()
    await world.later()

    assert world.router.started == []
    assert await world.state() == ("closed", None)


# -- An end that crosses a creation -------------------------------------------------


async def test_a_close_between_the_session_read_and_the_question():
    world = await wait_world()
    step = await world.ask()
    then(world.approval.service, "request_interaction", world.close)

    record, _step = await world.wait.begin(await world.record(), step, step.hold)

    assert record.status == "closed"
    assert await world.state() == ("closed", None)
    assert not await world.question_is_open()
    await world.later()
    assert await world.nothing_due()


async def test_a_close_before_the_question_creates_none():
    world = await wait_world()
    record, step = await world.record(), await world.ask()
    await world.close()

    record, _step = await world.wait.begin(record, step, step.hold)

    assert record.status == "closed"
    assert await world.question() is None


async def test_a_creator_that_dies_after_a_crossing_end_leaves_no_question():
    """The cancel found no question, then the creator wrote one and died."""
    world = await wait_world()
    create = world.approval.service.request_interaction

    async def cancel_then_create(**values):
        world.approval.service.request_interaction = create
        await world.cancel()
        await create(**values)
        raise Crash

    world.approval.service.request_interaction = cancel_then_create
    with pytest.raises(Crash):
        await world.send()
    assert await world.question_is_open()
    # A repeat inside the window keeps looking.
    assert not await world.nothing_due()

    world.restart()
    await world.later()

    assert not await world.question_is_open()
    assert await world.nothing_due()
    assert await world.state() == ("failed", CLIENT_CANCELED)


async def test_a_creator_whose_withdrawal_fails_marks_the_hold_again(caplog):
    world = await wait_world()
    create = world.approval.service.request_interaction

    async def cancel_then_create(**values):
        world.approval.service.request_interaction = create
        await world.cancel()
        # The sweep looked again after the window and saw nothing.
        await world.later()
        assert await world.nothing_due()
        created = await create(**values)
        fail_once(world.approval.service, "withdraw_interaction")
        return created

    world.approval.service.request_interaction = cancel_then_create
    await world.send()
    assert await world.question_is_open()
    assert not await world.nothing_due()

    await world.later()

    assert not await world.question_is_open()
    assert await world.nothing_due()


# -- An end that crosses a start ----------------------------------------------------


async def crossed_start(world, end):
    """The starter is held in its last read with the old ``approved`` Step;
    ``end`` runs; the starter schedules, the Run is stored, and the process
    dies in the starter's second read."""
    read = world.store.step
    stage = []

    async def step(session_id, step_id):
        found = await read(session_id, step_id)
        if found is None or found.hold is None or found.hold.state != "approved":
            return found
        if not stage:
            stage.append("held")
            await end()
            return found
        return found

    async def schedule_then_die():
        world.store.step = step
        original = world.engine.schedule_orchestration

        def scheduled(request, ack):
            original(request, ack)

            async def die(*_args):
                world.store.step = read
                await world.idle()
                raise Crash

            world.store.step = die

        world.engine.schedule_orchestration = scheduled
        await world.answer("Approve")

    with pytest.raises(Crash):
        await schedule_then_die()
    assert world.router.runs[MESSAGE].status == "active"


async def test_a_close_that_crosses_a_start_cancels_the_run_after_a_crash():
    world = await waiting()

    async def close_twice_then_delete():
        await world.close()
        record = await world.record()
        assert record.close_pending_at is not None
        assert await world.facade._stop_steps(record) is False
        with pytest.raises(AppError) as refused:
            await world.delete()
        assert refused.value.code == "session_delete_incomplete"
        assert (await world.step()).hold.pending_at is not None

    await crossed_start(world, close_twice_then_delete)

    world.restart()
    await world.later()

    assert world.router.runs[MESSAGE].status == "canceled"
    assert await world.nothing_due()


async def test_a_client_cancel_that_crosses_a_start_cancels_the_run_after_a_crash():
    world = await waiting()
    await crossed_start(world, world.cancel)
    assert (await world.step()).hold.state == "approved"

    world.restart()
    # The cancel fails once; the marker stays, and the next pass repeats it.
    world.router.cancel_results.append(RuntimeError("engine down"))
    await world.later()
    assert world.router.runs[MESSAGE].status == "active"
    assert not await world.nothing_due()

    await world.later()

    assert world.router.runs[MESSAGE].status == "canceled"
    assert await world.nothing_due()
    assert await world.state() == ("failed", CLIENT_CANCELED)


async def test_a_cancel_that_is_not_finished_keeps_the_marker():
    world = await waiting()
    await crossed_start(world, world.cancel)
    world.restart()
    world.router.cancel_results.append("pending")

    await world.later()
    assert not await world.nothing_due()

    await world.later()
    assert await world.nothing_due()


async def test_a_close_with_a_lost_start_and_no_run_finishes_after_the_window():
    world = await waiting()
    crash_after(world.store, "move_hold")
    with pytest.raises(Crash):
        await world.answer("Approve")
    world.restart()

    with pytest.raises(AppError) as refused:
        await world.delete()
    assert refused.value.code == "session_delete_incomplete"
    assert world.containers.deleted == []

    world.clock += world.seconds(31)
    await world.delete()

    assert await world.store.get(SESSION) is None
    assert world.router.started == []


async def test_a_starter_that_lives_cancels_its_own_start():
    world = await waiting()
    read = world.store.get
    calls = []

    async def get(session_id):
        record = await read(session_id)
        calls.append(record)
        if world.engine._orchestrating and len(calls) > 1:
            # Right after the schedule call: the close lands here.
            world.store.get = read
            await world.close()
            return await read(session_id)
        return record

    world.store.get = get
    await world.answer("Approve")
    await world.idle()

    assert all(run.status == "canceled" for run in world.router.runs.values())
    assert await world.state() == ("closed", None)


async def test_a_close_stops_the_run_of_a_starter_whose_own_cancel_failed():
    """The hold has ended, yet its message has an active Run."""
    world = await waiting()
    await crossed_start(world, world.close)
    record = await world.record()
    # The hold alone is finished; only the Run is left.
    await world.store.clear_hold_pending(await world.step(), open=False)

    assert await world.facade._stop_steps(record) is True

    assert world.router.runs[MESSAGE].status == "canceled"


# -- Every state has someone who finishes it ----------------------------------------


@pytest.mark.parametrize("state", ["denied", "failed", "canceled", "refused"])
async def test_every_end_is_stored_with_a_marker(state):
    world = await wait_world("deny" if state == "denied" else "ask")
    if state == "failed":
        world.rules.error = RuntimeError("store down")
    step = await world.ask()
    if state in ("canceled", "refused"):
        step = await world.store.move_hold(
            SESSION, "cr-1", "waiting", state, at=world.clock
        )

    assert step.hold.state == state
    assert step.hold.pending_at is not None
    await world.later()
    assert await world.nothing_due()
    assert len(await world.statuses()) == 1


async def test_open_work_always_has_a_marker():
    """A hold with no marker is ended, waits with its question, or started."""
    world = await wait_world()
    step = await world.ask()
    assert step.hold.pending_at is not None
    await world.wait.begin(await world.record(), step, step.hold)
    assert (await world.step()).hold.pending_at is None
    assert await world.question_is_open()

    crash_after(world.store, "move_hold")
    with pytest.raises(Crash):
        await world.answer("Approve")
    assert (await world.step()).hold.pending_at is not None
    world.restart()
    await world.later()
    assert world.router.runs[MESSAGE].status == "active"
    assert (await world.step()).hold.pending_at is not None
    await world.later()
    assert (await world.step()).hold.pending_at is None


async def test_a_wait_logs_its_ids_and_no_text(caplog):
    world = await wait_world()
    fail_once(
        world.approval.service, "request_interaction", RuntimeError("Plan a trip")
    )
    with caplog.at_level(logging.INFO):
        await world.send("my secret words")

    (record,) = [
        r for r in caplog.records if r.getMessage() == "session_rule_ask_failed"
    ]
    assert (record.session_id, record.client_request_id) == (SESSION, "invalid")
    assert "Plan a trip" not in caplog.text
    assert not [r for r in caplog.records if "Plan a trip" in repr(vars(r))]
