"""The container's two ports for a check rule that answers "ask".

The question port creates the owner's Question; the resume port turns the
recorded answer into the observation the kernel accepts for the held call.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
from datetime import UTC, datetime, timedelta

import pytest

import container
from common.dto.hitl import (
    HITLApplicationRoute,
    HITLEvidenceOrigin,
    HITLPublicSource,
)
from execution.orchestrator.kernel import (
    REQUEST_USER_INPUT_TOOL_NAME,
    run_level_answer_disposition,
    run_level_answer_observation,
)
from execution.orchestrator.models import HeldCallAnswer, RuleHold, ToolResult
from execution.orchestrator.run_state import KernelConflict, KernelRunBusy
from tests._orchestrator_helpers import NOW, drain_pass_end_hooks
from tests.test_orchestrator_passthrough import make_passthrough_run


class RecordingHITL:
    def __init__(self, materialized: bool = True) -> None:
        self.calls: list[dict[str, object]] = []
        self.materialized = materialized

    async def request_interaction(self, **kwargs):
        self.calls.append(kwargs)
        return [object()] if self.materialized else None


async def test_the_question_port_asks_the_owner_as_the_system():
    hitl = RecordingHITL()
    run = make_passthrough_run()
    port = container.rule_question_port(hitl)

    await port(
        run=run,
        interaction_id="interaction-1",
        call_id="call-1",
        question="Allow this call to Echo?",
    )

    (call,) = hitl.calls
    assert call["conversation_id"] == run.conversation_id
    assert call["user_message_id"] == run.request.user_message_id
    assert call["interaction_id"] == "interaction-1"
    assert call["application_route"] == HITLApplicationRoute.SUPERVISOR_RUN
    assert call["public_source"] == HITLPublicSource.SYSTEM
    assert call["evidence_origin"] == HITLEvidenceOrigin.SYSTEM
    assert call["route_snapshot"].route == HITLApplicationRoute.SUPERVISOR_RUN
    assert call["route_snapshot"].orchestration_run_id == run.run_id
    assert call["orchestration_run_id"] == run.run_id
    assert call["questions"] == [
        {
            "prompt": "Allow this call to Echo?",
            "prompt_type": "approval",
            "choices": ["Approve", "Reject"],
            "source_step_id": "call-1",
        }
    ]


async def test_the_question_port_fails_when_no_question_was_made():
    port = container.rule_question_port(RecordingHITL(materialized=False))

    with pytest.raises(RuntimeError):
        await port(
            run=make_passthrough_run(),
            interaction_id="interaction-1",
            call_id="call-1",
            question="Allow this call to Echo?",
        )


def _with_entry(*, call_id: str, rule_hold: RuleHold | None):
    from execution.orchestrator.models import ToolBatchEntry, ToolCallBatch

    run = make_passthrough_run()
    if rule_hold is None:
        # Only a Run of a chat stored before the host asks the user itself.
        profile = run.profile.model_copy(update={"profile_id": "fast"})
        run = run.model_copy(update={"profile": profile})
    entry = ToolBatchEntry(
        call_id=call_id,
        assistant_message_id="assistant-1",
        tool_name="fake_agent_echo" if rule_hold else REQUEST_USER_INPUT_TOOL_NAME,
        source_index=0,
        state="input_required",
        rule_hold=rule_hold,
    )
    batch = ToolCallBatch(assistant_message_id="assistant-1", entries=[entry])
    return run.model_copy(update={"tool_batches": [batch]})


@pytest.mark.parametrize(
    ("answer", "approved"),
    [
        ("Approve", True),
        ("Reject", False),
        ("approve", False),
        ("Approve ", False),
        ("Yes", False),
    ],
)
def test_an_answer_to_a_held_call_fails_closed(answer, approved):
    run = _with_entry(call_id="call-1", rule_hold=RuleHold(rule_id="r1", state="asked"))

    observation = run_level_answer_observation(run, "call-1", answer, NOW)

    assert isinstance(observation.outcome, HeldCallAnswer)
    assert observation.outcome.approved is approved
    assert observation.invocation_id == "call-1"


def test_an_answer_to_an_ask_user_question_is_the_answer_text():
    run = _with_entry(call_id="ask-1", rule_hold=None)

    observation = run_level_answer_observation(run, "ask-1", "Approve", NOW)

    assert isinstance(observation.outcome, ToolResult)
    assert observation.outcome.tool_name == REQUEST_USER_INPUT_TOOL_NAME


def test_the_runtime_binds_the_question_port_and_the_resume_port():
    import orchestrator_composition

    lifespan = inspect.getsource(container._runtime_lifespan)
    compose = inspect.getsource(orchestrator_composition.create_orchestrator_runtime)

    assert lifespan.count("rule_question=rule_question_port(hitl_manager),") == 1
    assert compose.count("rule_question=rule_question,") == 1
    assert lifespan.count("supervisor_resume_port(") == 1
    assert "supervisor_answer_observation(" not in lifespan


def test_the_runtime_applies_parked_answers_when_a_pass_ends():
    import orchestrator_composition

    lifespan = inspect.getsource(container._runtime_lifespan)
    compose = inspect.getsource(orchestrator_composition.create_orchestrator_runtime)

    assert (
        lifespan.count("run_pass_ended=hitl_reconciler.apply_parked_run_answers,") == 1
    )
    assert lifespan.count("hitl_application.bind_parked_run_check(") == 1
    # No hook starts once shutdown settles the in-flight Runs.
    close = lifespan.index('("run-pass-end-hooks-close", close_pass_end_hooks)')
    assert close < lifespan.index('("execution", cancel_execution)')
    # One set of hooks for the live session host (and the sink it builds)
    # and generic recovery. Each pass end first projects a Run it ended.
    assert compose.count("nudge_after_pass(") == 1
    assert compose.count("then=run_pass_ended") == 1
    assert compose.count("pass_end_hooks=pass_end_hooks,") == 2
    assert compose.count("pass_end_hooks.notify(") == 1


@pytest.mark.parametrize(
    ("run_status", "claimed", "notified"),
    [
        ("running", False, False),
        ("awaiting_user", True, False),
        ("awaiting_user", False, True),
        ("completed", False, True),
    ],
)
async def test_a_parked_answer_is_applied_only_when_no_pass_holds_the_run(
    run_status, claimed, notified
):
    from types import SimpleNamespace

    notes: list[tuple[str, str]] = []
    run = SimpleNamespace(
        status=run_status,
        conversation_id="room-1",
        recovery_claim=SimpleNamespace(owner_id="driver-1" if claimed else None),
    )

    async def load(_run_id):
        return run

    runtime = SimpleNamespace(
        run_store=SimpleNamespace(load=load),
        pass_end_hooks=SimpleNamespace(
            notify=lambda run_id, *, conversation_id: notes.append(
                (run_id, conversation_id)
            )
        ),
    )

    await container.parked_run_check(lambda: runtime)("run-1")

    assert notes == ([("run-1", "room-1")] if notified else [])


@pytest.mark.parametrize(
    ("status", "hold", "expected"),
    [
        ("awaiting_user", "asked", "deliver"),
        ("running", "asked", "busy"),
        ("running", "approved", "applied"),
        ("running", "refused", "applied"),
        ("waiting_external", "approved", "deliver"),
        ("completed", "approved", "deliver"),
    ],
)
def test_the_resume_port_reads_the_hold_and_the_run_status(status, hold, expected):
    run = _with_entry(
        call_id="call-1", rule_hold=RuleHold(rule_id="r1", state=hold)
    ).model_copy(update={"status": status})

    assert run_level_answer_disposition(run, "call-1") == expected


@pytest.mark.parametrize("status", ["awaiting_user", "running"])
def test_an_ask_user_answer_is_always_delivered(status):
    run = _with_entry(call_id="ask-1", rule_hold=None).model_copy(
        update={"status": status}
    )

    assert run_level_answer_disposition(run, "ask-1") == "deliver"


@pytest.mark.parametrize(
    ("status", "hold", "expected", "another_pass"),
    [
        ("running", "asked", "busy", False),
        ("awaiting_user", "asked", False, False),
        ("awaiting_user", "asked", "busy", True),
        ("canceling", "asked", False, True),
        ("completed", "asked", False, True),
        ("failed", "asked", False, False),
        # A decision that is stored stays applied, whatever the Run did since.
        ("running", "approved", True, False),
        ("running", "refused", True, False),
        ("waiting_external", "approved", True, True),
        ("awaiting_user", "approved", True, False),
        ("completed", "approved", True, True),
        ("canceled", "refused", True, False),
    ],
)
async def test_a_refused_answer_waits_only_while_another_pass_holds_the_run(
    status, hold, expected, another_pass
):
    from approval.exceptions import HITLRunBusyError

    run = _with_entry(
        call_id="call-1", rule_hold=RuleHold(rule_id="r1", state=hold)
    ).model_copy(update={"status": status})

    class Store:
        async def load(self, _run_id):
            return run

    cause = (KernelRunBusy if another_pass else KernelConflict)("refused")
    if expected == "busy":
        with pytest.raises(HITLRunBusyError) as raised:
            await container.rule_answer_applied_after_conflict(
                Store(), run.run_id, "call-1", cause, conversation_id="room-1"
            )
        assert raised.value.__cause__ is cause
    else:
        # True: the same answer was applied concurrently, so it is done.
        assert (
            await container.rule_answer_applied_after_conflict(
                Store(), run.run_id, "call-1", cause, conversation_id="room-1"
            )
            is expected
        )


@pytest.mark.parametrize("found", ["missing", "ask_user", "unreadable"])
async def test_an_answer_that_cannot_wait_keeps_its_own_failure(found):
    run = _with_entry(call_id="call-1", rule_hold=None).model_copy(
        update={"status": "running"}
    )

    class Store:
        async def load(self, _run_id):
            if found == "unreadable":
                raise TimeoutError("store timed out")
            return None if found == "missing" else run

    # The caller then logs and raises the original conflict.
    assert (
        await container.rule_answer_applied_after_conflict(
            Store(),
            "run-1",
            "call-1",
            RuntimeError("conflict"),
            conversation_id="room-1",
        )
        is False
    )


# -- The resume port, end to end into a kernel --------------------------------


async def _a_held_step(*, hold=True):
    """A Step whose one call a rule holds, answered through the real port.

    With ``hold`` False its first pass has not run yet.
    """
    from types import SimpleNamespace

    from execution.orchestrator.a2a_runtime.observations import (
        RunAddressedToolObservationSink,
    )
    from tests._orchestrator_helpers import NeverCancelled
    from tests.test_orchestrator_passthrough import AGENT, answer
    from tests.test_orchestrator_rule_ask import passthrough, start

    kernel, store, agents, _question_port, room, run_id = await passthrough()
    agents.answers[AGENT] = [answer("Done.")]
    if hold:
        assert (await start(kernel, room, run_id)).outcome == "awaiting_user"
    runtime = SimpleNamespace(
        run_store=store,
        session_host=SimpleNamespace(get_session=lambda _session_key: None),
        observation_sink=RunAddressedToolObservationSink(
            run_store=store,
            kernel_factory=lambda _run: kernel,
            signal_factory=NeverCancelled,
            lifecycle_factory=lambda _run: room.lifecycle,
        ),
    )
    port = container.supervisor_resume_port(lambda: runtime)
    return port, kernel, store, agents, room, run_id


async def test_the_port_holds_an_answer_until_the_step_is_suspended():
    from approval.exceptions import HITLRunBusyError
    from tests.test_orchestrator_rule_ask import entry_of, start

    port, kernel, store, agents, room, run_id = await _a_held_step(hold=False)
    lifecycle = room.lifecycle
    refused: list[str] = []

    async def answer_at_the_held_start(event_type, run, payload):
        if event_type == "tool_execution_started" and not refused:
            with pytest.raises(HITLRunBusyError):
                await port(run_id, call_id=payload["call_id"], answers="Approve")
            refused.append((await store.load(run_id)).status)
        await lifecycle(event_type, run, payload)

    room.lifecycle = answer_at_the_held_start

    held = await start(kernel, room, run_id)

    assert held.outcome == "awaiting_user"
    assert refused == ["running"]
    entry = entry_of(held.run)
    assert entry.rule_hold.state == "asked"
    assert agents.execute_log == []

    # The recorded answer is applied again once the pass ended.
    assert await port(run_id, call_id=entry.call_id, answers="Approve") is True

    done = await store.load(run_id)
    assert done.status == "completed"
    assert agents.execute_log == [entry.call_id]
    await room.settle(done)
    assert (await room.snapshot_turn(done))["state"] == "completed"


@pytest.mark.parametrize("stale_read", [False, True], ids=["read-now", "read-before"])
async def test_the_port_reports_a_replayed_answer_to_a_running_step_applied(stale_read):
    """The same answer again, while the pass it started runs the call.

    Read before that pass started, the Run still looks suspended: the port
    delivers, and the conflict finds the answer applied.
    """
    from tests.test_orchestrator_rule_ask import entry_of

    port, _kernel, store, agents, _room, run_id = await _a_held_step()
    suspended = (await store.load(run_id)).model_copy(deep=True)
    call_id = entry_of(suspended).call_id
    real_load, real_execute = store.load, agents.execute
    replayed: list[object] = []
    stale = [suspended] if stale_read else []

    async def load(requested_run_id):
        if replayed and stale:
            return stale.pop()
        return await real_load(requested_run_id)

    async def execute_while_the_answer_is_replayed(invocation, acceptance, *, signal):
        replayed.append("replaying")
        replayed.append(await port(run_id, call_id=call_id, answers="Approve"))
        return await real_execute(invocation, acceptance, signal=signal)

    store.load = load
    agents.execute = execute_while_the_answer_is_replayed

    assert await port(run_id, call_id=call_id, answers="Approve") is True

    assert replayed == ["replaying", True]
    assert stale == []
    assert agents.execute_log == [call_id]
    assert (await store.load(run_id)).status == "completed"


@pytest.mark.parametrize("text", ["approve", "Reject"])
async def test_the_port_refuses_a_held_step_unless_the_answer_is_approve(text):
    from tests.test_orchestrator_rule_ask import entry_of

    port, _kernel, store, agents, _room, run_id = await _a_held_step()
    call_id = entry_of(await store.load(run_id)).call_id

    assert await port(run_id, call_id=call_id, answers=text) is True

    done = await store.load(run_id)
    assert done.status == "canceled"
    assert done.cancellation_cause == "owner_refused"
    assert entry_of(done).rule_hold.state == "refused"
    assert agents.execute_log == []
    # The Step ended, so the same answer again resumes nothing.
    assert await port(run_id, call_id=call_id, answers=text) is False


# -- The resume port while another pass still holds the Run ---------------------


@pytest.mark.parametrize(
    ("text", "ended"), [("Approve", "completed"), ("Reject", "canceled")]
)
@pytest.mark.parametrize("moment", ["parks", "reports its end"])
async def test_a_fast_answer_goes_in_once_the_asking_pass_let_the_run_go(
    moment, text, ended
):
    from tests import test_rule_ask_reconciler as owner

    world = await owner._owner_and_a_step(pass_end=True, live_session=True)
    store, session = world.store, world.session_host.get_session(world.run_id)
    cas, release, emit = store.cas_mutate, store.release_recovery, session._emit
    order: list[str] = []
    answers: list[asyncio.Task] = []
    entered = asyncio.Event()

    async def answer_now():
        question = await owner._the_question(world)
        answers.append(asyncio.create_task(owner._answer(world, question, text)))
        # An answer that waits for the pass does not enter here.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(entered.wait(), 0.15)

    async def cas_mutate(run, *, expected_state_version, command_id):
        result = await cas(
            run, expected_state_version=expected_state_version, command_id=command_id
        )
        if command_id.startswith("tool-observation:"):
            order.append("answered")
            entered.set()
        elif (
            moment == "parks"
            and command_id.startswith("suspend-tool-batch:")
            and not answers
        ):
            await answer_now()
        return result

    async def release_recovery(*args, **kwargs):
        released = await release(*args, **kwargs)
        order.append("let go" if released.outcome == "accepted" else "lost")
        return released

    async def emit_then_answer(event_type, run, *, payload=None):
        await emit(event_type, run, payload=payload)
        if moment != "parks" and event_type == "session_idle" and not answers:
            await answer_now()

    store.cas_mutate, store.release_recovery = cas_mutate, release_recovery
    session._emit = emit_then_answer
    async with asyncio.timeout(10):
        held = await world.start()
        (answered,) = await asyncio.gather(*answers)
    await drain_pass_end_hooks(world.hooks)

    assert held.outcome == "awaiting_user"
    assert answered["status"] == "applied"
    assert order == ["let go", "answered"]
    done = await store.load(world.run_id)
    assert (done.status, done.recovery_claim.owner_id) == (ended, None)
    assert len(world.tools.execute_log) == (1 if text == "Approve" else 0)


async def _another_driver_holds(store, run_id):
    now = datetime.now(UTC)
    run = await store.load(run_id)
    claimed = await store.claim_recovery(
        run_id,
        expected_state_version=run.state_version,
        owner_id="driver-1",
        lease_expires_at=now + timedelta(seconds=60),
        claimed_at=now,
        allow_scheduled=True,
    )
    assert claimed.outcome == "accepted"


async def test_an_answer_whose_run_stays_held_is_stored_and_applied_later(monkeypatch):
    from execution.orchestrator.a2a_runtime import observations
    from tests import test_rule_ask_reconciler as owner

    monkeypatch.setattr(observations, "_DRIVER_WAIT_SECONDS", 0.001)
    world = await owner._owner_and_a_held_step(pass_end=True)
    question = await owner._the_question(world)
    await _another_driver_holds(world.store, world.run_id)

    answered = await owner._answer(world, question, "Approve")

    assert answered["status"] == "accepted"
    parked = await world.lifecycle.get_interaction_strict(question.interaction_id)
    assert (parked["status"], parked["application_error"]) == ("applying", "run_busy")
    assert world.tools.execute_log == []

    run = await world.store.load(world.run_id)
    released = await world.store.release_recovery(
        world.run_id,
        expected_state_version=run.state_version,
        owner_id="driver-1",
        next_attempt_at=datetime.now(UTC) + timedelta(days=1),
    )
    assert released.outcome == "accepted"
    world.hooks.notify(world.run_id, conversation_id="room-1")
    await drain_pass_end_hooks(world.hooks)

    await owner._step_applied(world, question)


async def test_an_answer_waiting_for_a_run_that_ends_is_closed_as_failed():
    from approval.exceptions import HITLRoutingFailedError
    from tests import test_rule_ask_reconciler as owner

    world = await owner._owner_and_a_held_step()
    question = await owner._the_question(world)
    await _another_driver_holds(world.store, world.run_id)

    answer = asyncio.create_task(owner._answer(world, question, "Approve"))
    await asyncio.sleep(0.03)
    await owner._fail_the_run(world)
    with pytest.raises(HITLRoutingFailedError):
        await asyncio.wait_for(answer, 5)
    await world.reconciler.reconcile_lifecycle()

    closed = await world.lifecycle.get_interaction_strict(question.interaction_id)
    assert closed["status"] == "failed"
    assert world.tools.execute_log == []


async def test_an_approval_that_ran_is_applied_when_a_result_ends_its_run(monkeypatch):
    """The approved call's Agent answers "working", and its result ends the
    Run before the approval's pass, which lost it, has reported back."""
    from tests import test_rule_ask_reconciler as owner
    from tests._rule_ask_helpers import AskingAgentRuntime, RoomLog
    from tests.test_orchestrator_passthrough import (
        AGENT,
        _agent_entry,
        _complete,
        make_passthrough_kernel,
        waiting,
    )

    agent = AskingAgentRuntime({AGENT: "rule_ask_echo"})
    agent.answers[AGENT] = [waiting()]
    kernel, store, *_ = await make_passthrough_kernel(runtime=agent)
    world = await owner._owner_around(
        kernel, store, agent, RoomLog(), pass_end=True, live_session=False
    )
    await world.start()
    question = await owner._the_question(world)
    cas, reread = store.cas_mutate, container.rule_answer_applied_after_conflict
    delivery: list[asyncio.Task] = []
    entered, approval_lost = asyncio.Event(), asyncio.Event()
    written: list[str] = []

    async def cas_mutate(run, *, expected_state_version, command_id):
        mine = asyncio.current_task() in delivery
        result = await cas(
            run, expected_state_version=expected_state_version, command_id=command_id
        )
        if mine:
            written.append(command_id)
            entered.set()
            if len(written) == 2:
                await approval_lost.wait()
        elif (
            not delivery
            and agent.execute_log
            and command_id.startswith("suspend-tool-batch:")
        ):
            late = _complete(_agent_entry(result.run), "Done.", observation_id="late")
            delivery.append(asyncio.create_task(world.sink.deliver(run.run_id, late)))
            await entered.wait()
        return result

    async def reread_after_the_result_ended_the_run(*args, **kwargs):
        approval_lost.set()
        await asyncio.wait(delivery)
        return await reread(*args, **kwargs)

    store.cas_mutate = cas_mutate
    monkeypatch.setattr(
        container,
        "rule_answer_applied_after_conflict",
        reread_after_the_result_ended_the_run,
    )
    async with asyncio.timeout(10):
        await asyncio.gather(
            owner._answer(world, question, "Approve"), return_exceptions=True
        )
        await drain_pass_end_hooks(world.hooks)
        await world.reconciler.reconcile_lifecycle()
        await drain_pass_end_hooks(world.hooks)

    assert approval_lost.is_set()
    await owner._step_applied(world, question)


def test_an_ended_runs_questions_are_closed_through_the_stop_cleanup():
    import orchestrator_composition

    compose = inspect.getsource(orchestrator_composition.create_orchestrator_runtime)

    assert compose.count("run_question_closeout(supervisor_hitl_cancellation)") == 1


async def test_the_closeout_cancels_the_runs_message_questions_with_a_reason():
    from types import SimpleNamespace

    import orchestrator_composition

    calls: list[tuple[str, str | None]] = []

    async def cancel(user_message_id, *, failure_reason=None):
        calls.append((user_message_id, failure_reason))

    close = orchestrator_composition.run_question_closeout(cancel)
    for status in ("failed", "canceled"):
        await close(
            SimpleNamespace(
                status=status, request=SimpleNamespace(user_message_id="user-1")
            )
        )

    assert calls == [
        ("user-1", "The Run ended before the question was answered"),
        ("user-1", None),
    ]


@pytest.mark.parametrize(
    ("row", "settled"),
    [
        ({"status": "canceled", "cancellation_reconciled": True}, True),
        ({"status": "canceled", "cancellation_reconciled": False}, False),
        ({"status": "responded", "application_projected": True}, True),
        # The answer's received event has not gone out yet.
        ({"status": "responded", "application_projected": False}, False),
        ({"status": "answer_recorded", "application_projected": True}, False),
    ],
)
def test_a_terminal_interactions_member_is_settled_once_its_event_went_out(
    row, settled
):
    from approval.service import _terminal_member_settled

    assert _terminal_member_settled(row) is settled
