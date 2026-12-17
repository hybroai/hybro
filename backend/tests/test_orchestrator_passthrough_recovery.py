"""A Step's kernel behaviour at every restart, conflict and late signal.

The crash sweep ends the process after every store write and around every
lifecycle event, starts a new kernel on the same stores, and expects the Step
to end as the same Step does without a crash. The tests after it pin single
branches of the kernel that a Step reaches.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import pytest

from execution.orchestrator.control import ClientCancellationRequested
from execution.orchestrator.kernel import (
    KernelConflict,
    OrchestratorKernel,
    held_call_answer_observation,
)
from execution.orchestrator.models import PendingTermination, ToolObservation
from execution.orchestrator.run_state import KernelRunBusy
from tests._kernel_builder import build_kernel, stored
from tests._orchestrator_helpers import NOW, NeverCancelled
from tests._rule_ask_helpers import (
    AskingAgentRuntime,
    ProcessDied,
    RecordingRuleQuestion,
    RoomLog,
)
from tests.orchestrator_harness.fake_tools import StaticFakeToolCatalog
from tests.test_orchestrator_passthrough import (
    AGENT,
    _agent_entry,
    _complete,
    _final_text,
    _opted_in_run,
    agent_tool,
    answer,
    make_passthrough_run,
    question,
    waiting,
)

SIGNAL = NeverCancelled()
# More restarts than any Step here needs; a loop that never ends fails.
MAX_RESTARTS = 4


class LedgerRuntime(AskingAgentRuntime):
    """Sends an accepted call once, as the call ledger does after a restart."""

    def __init__(self, ask: dict[str, str]) -> None:
        super().__init__(ask)
        self.stored_outcomes: dict[str, object] = {}

    async def execute(self, invocation, acceptance, *, signal):
        if acceptance.acceptance_id not in self.stored_outcomes:
            self.stored_outcomes[acceptance.acceptance_id] = await super().execute(
                invocation, acceptance, signal=signal
            )
        return self.stored_outcomes[acceptance.acceptance_id]


@dataclass
class Step:
    """One Step with its stores, and the observation that wakes it."""

    store: Any
    runtime: LedgerRuntime
    port: RecordingRuleQuestion
    room: RoomLog
    run_id: str
    observation: ToolObservation | None = None

    def kernel(self) -> OrchestratorKernel:
        """The kernel of a newly started process."""
        return build_kernel(
            self.store,
            tool_runtime=self.runtime,
            tool_catalog=StaticFakeToolCatalog([agent_tool(AGENT, "Travel")]),
            rule_question=self.port,
            canonical_event_reader=self.room.read,
        )

    async def drive(self, lifecycle=None):
        lifecycle = lifecycle or self.room.lifecycle
        kernel = self.kernel()
        if self.observation is not None:
            return await kernel.observe_tool(
                self.run_id, self.observation, signal=SIGNAL, lifecycle=lifecycle
            )
        return await kernel.run(self.run_id, signal=SIGNAL, lifecycle=lifecycle)

    async def recover(self, lifecycle=None):
        return await self.kernel().run(
            self.run_id, signal=SIGNAL, lifecycle=lifecycle or self.room.lifecycle
        )


async def new_step(*script: object, run=None, ask: dict[str, str] | None = None):
    run = run or make_passthrough_run()
    runtime = LedgerRuntime(ask or {})
    runtime.answers[AGENT] = list(script)
    step = Step(
        store=await stored(run),
        runtime=runtime,
        port=RecordingRuleQuestion(),
        room=RoomLog(),
        run_id=run.run_id,
    )
    await step.room.lifecycle("run_started", run, {"mode": "passthrough"})
    return step


async def _answered_at_once():
    return await new_step(answer("done"))


async def _failed():
    return await new_step(answer("", status="failed", error_code="agent_error"))


async def _asked():
    return await new_step(question())


async def _answered_after_a_question():
    step = await new_step(question())
    parked = await step.drive()
    step.observation = _complete(
        _agent_entry(parked.run), "the answer", observation_id="observation-1"
    )
    return step


async def _late_result():
    step = await new_step(waiting())
    parked = await step.drive()
    assert parked.outcome == "waiting_external"
    step.observation = _complete(
        _agent_entry(parked.run), "late", observation_id="observation-1"
    )
    return step


async def _follow_up_question():
    step = await new_step(question())
    parked = await step.drive()
    invocation_id = _agent_entry(parked.run).invocation.invocation_id
    step.observation = ToolObservation(
        observation_id="observation-1",
        invocation_id=invocation_id,
        outcome=question(interaction_id="interaction-2", fingerprint="fp-2").model_copy(
            update={"invocation_id": invocation_id}
        ),
        observed_at=NOW,
    )
    return step


async def _rule_ask_held():
    return await new_step(answer("approved answer"), ask={AGENT: "rule-1"})


def _rule_ask_answered(text: str):
    async def make():
        step = await _rule_ask_held()
        held = await step.drive()
        assert held.outcome == "awaiting_user"
        step.observation = held_call_answer_observation(
            step.run_id, _agent_entry(held.run).call_id, text, NOW
        )
        return step

    return make


async def _question_held_for_the_client():
    return await new_step(question(), run=_opted_in_run())


STEPS: dict[str, Callable[[], Awaitable[Step]]] = {
    "answered_at_once": _answered_at_once,
    "failed": _failed,
    "asked": _asked,
    "answered_after_a_question": _answered_after_a_question,
    "late_result": _late_result,
    "follow_up_question": _follow_up_question,
    "rule_ask_held": _rule_ask_held,
    "rule_ask_approved": _rule_ask_answered("Approve"),
    "rule_ask_refused": _rule_ask_answered("Reject"),
    "question_held_for_the_client": _question_held_for_the_client,
}
# How each Step ends with no crash, so the sweep cannot compare two wrong ends.
ENDS = {
    "answered_at_once": ("final_answer", "completed", "completed"),
    "failed": ("failed", "failed", "agent_failed"),
    "asked": ("awaiting_user", "awaiting_user", None),
    "answered_after_a_question": ("final_answer", "completed", "completed"),
    "late_result": ("final_answer", "completed", "completed"),
    "follow_up_question": ("awaiting_user", "awaiting_user", None),
    "rule_ask_held": ("awaiting_user", "awaiting_user", None),
    "rule_ask_approved": ("final_answer", "completed", "completed"),
    "rule_ask_refused": ("aborted", "canceled", "agent_call_refused"),
    "question_held_for_the_client": ("waiting_external", "waiting_external", None),
}


async def _end_of(step: Step, result) -> dict[str, object]:
    """What a person or a client can tell about where the Step ended."""
    run = result.run
    entries = [entry for batch in run.tool_batches for entry in batch.entries]
    if run.status in {"completed", "failed", "canceled"}:
        await step.room.settle(run)
    turn = await step.room.snapshot_turn(run)
    return {
        "outcome": result.outcome,
        "status": run.status,
        "reason": run.terminal_reason,
        "cause": run.cancellation_cause,
        "text": _final_text(run) if run.status == "completed" else None,
        "entries": [
            (
                entry.tool_name,
                entry.state,
                entry.interaction_id,
                entry.held_interaction_id,
                entry.rule_hold.state if entry.rule_hold else None,
                entry.buffered_terminal_result.status
                if entry.buffered_terminal_result
                else None,
            )
            for entry in entries
        ],
        "calls_used": run.budget.agent_calls_used,
        "published": step.runtime.published,
        "client_questions": [
            (record["interaction_id"], record["action"])
            for record in step.runtime.client_questions
        ],
        "rule_questions": sorted(
            {str(call["interaction_id"]) for call in step.port.calls}
        ),
        "room_state": turn["state"],
        "room_code": turn["terminal_code"],
        "room_final": turn["final_answer"] and turn["final_answer"]["text"],
        "room_activity": [
            (
                item["kind"],
                item.get("label"),
                # A restart may lose the row that says a call now waits.
                "open"
                if item.get("status") in {"running", "suspended"}
                else item.get("status"),
                item.get("decision"),
            )
            for item in turn["activity"]
            # A restart inside a Step's closing turn opens that turn again.
            if item["kind"] != "retry"
        ],
    }


class CrashOnce:
    """Ends the process at the n-th store write or lifecycle event."""

    def __init__(self, step: Step, point: str, n: int) -> None:
        self.point = point
        self.left = n
        self.where: str | None = None
        self._write = step.store.cas_mutate
        self._event = step.room.lifecycle
        step.store.cas_mutate = self.cas_mutate

    def _due(self, point: str) -> bool:
        if self.where is not None or point != self.point:
            return False
        self.left -= 1
        return self.left == 0

    async def cas_mutate(self, run, *, expected_state_version, command_id):
        result = await self._write(
            run, expected_state_version=expected_state_version, command_id=command_id
        )
        if self._due("after_write"):
            self.where = f"after the write {command_id}"
            raise ProcessDied
        return result

    async def lifecycle(self, event_type, run, payload):
        if self._due("before_event"):
            self.where = f"before {event_type}"
            raise ProcessDied
        await self._event(event_type, run, payload)
        if self._due("after_event"):
            self.where = f"after {event_type}"
            raise ProcessDied


async def _drive_with_a_crash(name: str, point: str, n: int):
    """The Step's end after a crash at point ``n``, and where it was."""
    step = await STEPS[name]()
    crash = CrashOnce(step, point, n)
    drive = step.drive
    for _ in range(MAX_RESTARTS):
        try:
            result = await drive(crash.lifecycle)
        except ProcessDied:
            drive = step.recover
            continue
        return step, crash.where, await _end_of(step, result)
    raise AssertionError(f"{name} did not end after a crash {crash.where}")


@pytest.mark.parametrize("point", ["after_write", "before_event", "after_event"])
@pytest.mark.parametrize("name", list(STEPS))
async def test_a_step_ends_the_same_after_a_crash_at_every_point(name, point):
    reference = await STEPS[name]()
    expected = await _end_of(reference, await reference.drive())
    assert (expected["outcome"], expected["status"], expected["reason"]) == ENDS[name]

    n = 1
    while True:
        step, where, end = await _drive_with_a_crash(name, point, n)
        if where is None:
            break
        assert end == expected, where
        assert len(step.runtime.execute_log) == len(reference.runtime.execute_log), (
            where
        )
        assert len(step.runtime.accept_log) == len(reference.runtime.accept_log), where
        n += 1
    assert n > 1


# -- a signal or a conflict around a pass -------------------------------------


class TrippedSignal:
    cancelled = True

    async def wait(self) -> None:
        return None


async def _stop(step: Step, *, command_id: str = "stop-1"):
    run = await step.store.load(step.run_id)
    result = await step.store.request_cancellation(
        step.run_id,
        expected_state_version=run.state_version,
        command_id=command_id,
        cause="user_requested",
        requested_at=NOW,
    )
    assert result.outcome == "accepted"


async def _end_elsewhere(step: Step):
    """Another driver ends the Run; returns the ended Run."""
    ended = await step.kernel().terminalize(
        step.run_id, status="failed", reason="other_driver"
    )
    assert ended.run.status == "failed"
    return ended.run


async def test_a_canceling_step_is_left_to_the_cancel():
    step = await new_step(answer("never sent"))
    await _stop(step)
    before = await step.store.load(step.run_id)

    result = await step.drive()

    assert result.outcome == "cancellation_pending"
    assert await step.store.load(step.run_id) == before
    assert step.runtime.accept_log == []


@pytest.mark.parametrize("stopped_by", ["signal", "agent_client"])
async def test_a_stop_during_a_pass_leaves_the_step_to_the_cancel(stopped_by):
    step = await new_step(answer("never sent"))
    real_load = step.store.load
    loads = 0

    async def stop_after_first_load(run_id):
        nonlocal loads
        loads += 1
        run = await real_load(run_id)
        if loads == 2:
            step.store.load = real_load
            await _stop(step)
        return run

    if stopped_by == "signal":
        step.store.load = stop_after_first_load
        result = await step.kernel().run(
            step.run_id, signal=TrippedSignal(), lifecycle=step.room.lifecycle
        )
    else:

        async def canceled_by_the_client(invocation, acceptance, *, signal):
            await _stop(step)
            raise ClientCancellationRequested

        step.runtime.execute = canceled_by_the_client
        result = await step.drive()

    assert result.outcome == "cancellation_pending"
    assert result.run.status == "canceling"


async def test_stop_before_replaying_a_surface_target_prevents_publication():
    from dataclasses import replace

    step = await _asked()
    step.runtime.publish_error = ProcessDied()
    with pytest.raises(ProcessDied):
        await step.drive()
    step.runtime.publish_error = None
    original = step.store.cas_mutate

    async def stop_at_replay(candidate, *, expected_state_version, command_id):
        result = await original(
            candidate,
            expected_state_version=expected_state_version,
            command_id=command_id,
        )
        if command_id.startswith("surface-target:"):
            assert result.outcome == "replayed"
            await _stop(step)
            # Mongo returns the latest Run, now exactly one version newer.
            current = await step.store.load(step.run_id)
            assert current.state_version == candidate.state_version
            return replace(result, run=current)
        return result

    step.store.cas_mutate = stop_at_replay
    result = await step.recover()
    assert result.outcome == "cancellation_pending"
    assert step.runtime.published == []


async def test_a_pass_whose_step_another_driver_ended_stops_quietly():
    step = await new_step()

    async def ended_during_the_call(invocation, acceptance, *, signal):
        await _end_elsewhere(step)
        raise ClientCancellationRequested

    step.runtime.execute = ended_during_the_call
    result = await step.drive()

    assert result.outcome == "failed"
    assert result.run.terminal_reason == "other_driver"
    assert result.run == await step.store.load(step.run_id)


async def test_a_cancel_signal_with_no_stored_cancel_is_a_conflict():
    step = await new_step(answer("never sent"))
    with pytest.raises(KernelConflict, match="signal observed without durable"):
        await step.kernel().run(step.run_id, signal=TrippedSignal())

    async def canceled_by_the_client(invocation, acceptance, *, signal):
        raise ClientCancellationRequested

    step.runtime.execute = canceled_by_the_client
    with pytest.raises(KernelConflict, match="control path observed without durable"):
        await step.drive()
    assert (await step.store.load(step.run_id)).status == "running"


async def test_a_tripped_signal_on_a_step_another_driver_ended_stops_quietly():
    step = await new_step()
    real_load = step.store.load
    loads = 0

    async def end_after_the_pass_read_it(run_id):
        nonlocal loads
        loads += 1
        run = await real_load(run_id)
        if loads == 2:
            step.store.load = real_load
            await _end_elsewhere(step)
        return run

    step.store.load = end_after_the_pass_read_it
    result = await step.kernel().run(step.run_id, signal=TrippedSignal())

    assert (result.outcome, result.run.terminal_reason) == ("failed", "other_driver")


# -- an end a crash interrupted -----------------------------------------------


async def _with_stored_end(step: Step, **pending: object):
    """The Step as a process leaves it that died while ending it."""
    run = await step.store.load(step.run_id)
    step.store.runs[step.run_id] = run.model_copy(
        update={
            "pending_termination": PendingTermination.model_validate(
                {
                    "status": "failed",
                    "reason": "first_reason",
                    "cancellation_cause": None,
                    **pending,
                }
            )
        }
    )


async def test_the_next_pass_finishes_a_stored_end():
    step = await new_step(answer("never sent"))
    await _with_stored_end(step)

    result = await step.drive()

    assert (result.outcome, result.run.terminal_reason) == ("failed", "first_reason")
    assert step.runtime.accept_log == []


async def test_an_observation_finishes_a_stored_end_and_is_not_applied():
    step = await _late_result()
    await _with_stored_end(
        step, status="canceled", reason="policy_end", cancellation_cause="policy"
    )

    result = await step.drive()

    run = result.run
    assert (run.status, run.terminal_reason) == ("canceled", "policy_end")
    assert run.cancellation_cause == "policy"
    entry = _agent_entry(run)
    assert entry.processed_observation_ids == []
    assert entry.buffered_terminal_result.status == "canceled"


async def test_a_second_end_keeps_the_first_stored_reason():
    step = await new_step()
    await _with_stored_end(step)

    result = await step.kernel().terminalize(
        step.run_id,
        status="canceled",
        reason="second_reason",
        cancellation_cause="shutdown",
        lifecycle=step.room.lifecycle,
    )

    run = result.run
    assert (run.status, run.terminal_reason) == ("failed", "first_reason")
    assert run.cancellation_cause is None


async def test_a_stop_after_a_stored_end_wins():
    step = await new_step()
    await _with_stored_end(step)
    await _stop(step)

    result = await step.kernel().terminalize(
        step.run_id,
        status="canceled",
        reason="user_requested",
        cancellation_cause="user_requested",
        lifecycle=step.room.lifecycle,
    )

    run = result.run
    assert (run.status, run.cancellation_cause) == ("canceled", "user_requested")
    assert run.terminal_reason == "user_requested"


async def test_ending_a_step_another_driver_ended_changes_nothing():
    step = await new_step()
    ended = await _end_elsewhere(step)

    result = await step.kernel().terminalize(
        step.run_id, status="canceled", reason="late", cancellation_cause="shutdown"
    )

    assert (result.outcome, result.run) == ("failed", ended)
    assert await step.store.load(step.run_id) == ended


async def test_a_step_ended_while_it_is_being_ended_stops_quietly():
    step = await new_step(question())
    await step.drive()
    real_abandon = step.runtime.abandon_parked_interaction

    async def ended_during_the_closeout(**target):
        step.runtime.abandon_parked_interaction = real_abandon
        await _end_elsewhere(step)
        return await real_abandon(**target)

    step.runtime.abandon_parked_interaction = ended_during_the_closeout
    result = await step.kernel().terminalize(
        step.run_id, status="canceled", reason="late", cancellation_cause="shutdown"
    )

    assert (result.outcome, result.run.terminal_reason) == ("failed", "other_driver")


# -- a call message without its batch -----------------------------------------


async def _torn_step(*, transcript_tail=()):
    """A dispatched Step whose call message is stored and its batch is not."""
    step = await new_step(answer("done"))

    async def die_at_the_message(event_type, run, payload):
        if event_type == "message_started":
            raise ProcessDied
        await step.room.lifecycle(event_type, run, payload)

    with pytest.raises(ProcessDied):
        await step.drive(die_at_the_message)
    run = await step.store.load(step.run_id)
    (batch,) = run.tool_batches
    step.store.runs[step.run_id] = run.model_copy(
        update={
            "tool_batches": [],
            "active_internal_turn_id": None,
            "active_assistant_message_id": None,
            "active_attempt": None,
            "transcript": [*run.transcript, *transcript_tail],
        }
    )
    return step, batch


async def test_a_call_message_without_its_batch_gets_it_back():
    step, batch = await _torn_step()

    result = await step.kernel().run(step.run_id, signal=SIGNAL)

    assert result.outcome == "final_answer"
    rebuilt = result.run.tool_batches[0]
    assert rebuilt.assistant_message_id == batch.assistant_message_id
    assert [entry.call_id for entry in rebuilt.entries] == [
        entry.call_id for entry in batch.entries
    ]
    assert step.runtime.execute_log == [batch.entries[0].call_id]


async def test_an_active_call_message_without_its_batch_gets_it_back():
    """The crash is inside the open message, so recovery closes it as well."""
    step = await new_step(answer("done"))

    async def die_after_the_message_start(event_type, run, payload):
        await step.room.lifecycle(event_type, run, payload)
        if event_type == "message_started":
            raise ProcessDied

    with pytest.raises(ProcessDied):
        await step.drive(die_after_the_message_start)
    run = await step.store.load(step.run_id)
    step.store.runs[step.run_id] = run.model_copy(update={"tool_batches": []})

    result = await step.recover()

    assert result.outcome == "final_answer"
    assert len(step.runtime.execute_log) == 1
    end = await _end_of(step, result)
    assert (end["room_state"], end["room_final"]) == ("completed", "done")


# -- observations that do not fit ---------------------------------------------


async def test_an_observation_for_no_call_of_the_step_is_refused():
    step = await _late_result()
    step.observation = step.observation.model_copy(update={"invocation_id": "other"})
    before = await step.store.load(step.run_id)

    with pytest.raises(KeyError):
        await step.drive()
    assert await step.store.load(step.run_id) == before


@pytest.mark.parametrize("wrong", ["result", "suspension"])
async def test_an_observation_about_another_call_is_refused(wrong):
    step = await _late_result()
    outcome = (
        step.observation.outcome.model_copy(update={"call_id": "other-call"})
        if wrong == "result"
        else question().model_copy(update={"invocation_id": "other-call"})
    )
    step.observation = step.observation.model_copy(update={"outcome": outcome})
    before = await step.store.load(step.run_id)

    with pytest.raises(ValueError, match="does not correlate"):
        await step.drive()
    assert await step.store.load(step.run_id) == before


async def test_a_repeated_observation_on_an_ended_step_returns_its_end():
    step = await _late_result()
    ended = await step.drive()
    assert ended.outcome == "final_answer"

    again = await step.drive()

    assert (again.outcome, again.run) == ("final_answer", ended.run)


async def test_a_new_observation_on_an_ended_step_is_refused():
    step = await _late_result()
    ended = await step.drive()
    step.observation = step.observation.model_copy(
        update={"observation_id": "observation-2"}
    )

    with pytest.raises(KernelConflict, match="terminal Run cannot accept"):
        await step.drive()
    assert await step.store.load(step.run_id) == ended.run


@pytest.mark.parametrize("applied", [False, True])
@pytest.mark.parametrize("settlement", ["pending", "before_replay", "after_replay"])
async def test_stop_racing_an_observation_respects_the_stored_result(
    applied, settlement
):
    """Stop wins either before the write or between the write and its replay."""
    from execution.repository.orchestrator.run_store import MongoOrchestratorRunStore
    from tests.test_orchestrator_a2a_mongo_parity import FakeCollection

    step = await _late_result()
    suspended = await step.store.load(step.run_id)
    step.store = MongoOrchestratorRunStore(FakeCollection(), FakeCollection())
    await step.store.create(suspended, command_id="create")
    original = step.store.cas_mutate

    async def settle():
        await step.kernel().terminalize(
            step.run_id,
            status="canceled",
            reason="cancellation requested",
            cancellation_cause="user_requested",
            lifecycle=step.room.lifecycle,
        )

    async def race(candidate, **kwargs):
        step.store.cas_mutate = original
        if applied:
            written = await original(candidate, **kwargs)
            assert written.outcome == "accepted"
        await _stop(step)
        if settlement == "before_replay":
            await settle()
        result = await original(candidate, **kwargs)
        if settlement == "after_replay":
            await settle()
        return result

    step.store.cas_mutate = race
    settled = settlement != "pending"
    if applied:
        result = await step.drive()
        assert result.outcome == ("aborted" if settled else "cancellation_pending")
    else:
        with pytest.raises(KernelConflict, match="Run cannot accept"):
            await step.drive()

    current = await step.store.load(step.run_id)
    assert current.status == ("canceled" if settled else "canceling")
    assert _agent_entry(current).processed_observation_ids == (
        [step.observation.observation_id] if applied else []
    )


async def test_an_observation_on_a_canceling_step_is_refused():
    step = await _late_result()
    await _stop(step)

    with pytest.raises(KernelConflict, match="canceling Run cannot accept"):
        await step.drive()


async def test_an_observation_while_the_step_runs_is_refused():
    step = await _late_result()
    run = await step.store.load(step.run_id)
    step.store.runs[step.run_id] = run.model_copy(update={"status": "running"})

    with pytest.raises(KernelRunBusy, match="require a suspended Run"):
        await step.drive()


# -- a room log that contradicts the stored message ---------------------------


async def _crashed_in_the_call_message(event: str, *, after: bool):
    step = await new_step(answer("never sent"))

    async def die(event_type, run, payload):
        if event_type == event and not after:
            raise ProcessDied
        await step.room.lifecycle(event_type, run, payload)
        if event_type == event:
            raise ProcessDied

    with pytest.raises(ProcessDied):
        await step.drive(die)
    return step


async def _rewrite_room(step: Step, kind: str, **payload: object):
    """Change the public payload of the one stored event of this kind."""
    read = step.room.read

    async def contradicting(conversation_id, run_id):
        records = []
        for record in await read(conversation_id, run_id):
            public = record["payload_public"]
            if public.get("type") == kind:
                public = {**public, "payload": {**public["payload"], **payload}}
            records.append({**record, "payload_public": public})
        return records

    step.room.read = contradicting


@pytest.mark.parametrize(
    "stored_end", [{"disposition": "final"}, {"text": "not what is stored"}]
)
async def test_a_stored_message_end_that_contradicts_the_call_stops_the_pass(
    stored_end,
):
    step = await _crashed_in_the_call_message("message_completed", after=True)
    await _rewrite_room(step, "message_end", **stored_end)

    with pytest.raises(KernelConflict, match="contradicts checkpointed Assistant"):
        await step.recover()
    assert step.runtime.accept_log == []


async def test_public_text_the_call_message_never_had_stops_the_pass():
    step = await _crashed_in_the_call_message("message_completed", after=False)
    read = step.room.read

    async def with_text(conversation_id, run_id):
        records = await read(conversation_id, run_id)
        start = next(
            record
            for record in records
            if record["payload_public"].get("type") == "message_start"
        )
        public = start["payload_public"]
        update = {
            **start,
            "room_seq": start["room_seq"] + 1,
            "payload_public": {
                **public,
                "type": "message_update",
                "payload": {
                    "internal_turn_id": public["payload"]["internal_turn_id"],
                    "message_id": public["payload"]["message_id"],
                    "assistant_message_event": {
                        "delta": "words",
                        "start_offset": 0,
                        "end_offset": 5,
                    },
                },
            },
        }
        return [*records, update]

    step.room.read = with_text

    with pytest.raises(KernelConflict, match="contradicts assembled public deltas"):
        await step.recover()
    assert step.runtime.accept_log == []
