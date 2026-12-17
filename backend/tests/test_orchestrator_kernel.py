from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace

import pytest

from execution.orchestrator.budget import BudgetExceeded, BudgetPolicy
from execution.orchestrator.kernel import KernelConflict, OrchestratorKernel
from execution.orchestrator.models import (
    AssistantMessage,
    TextPart,
    ToolBatchEntry,
    ToolCall,
    ToolCallBatch,
    ToolInvocation,
    ToolObservation,
    ToolResult,
    ToolResultMessage,
    ToolSuspension,
)
from execution.orchestrator.public_projection import canonical_settlement_payload
from execution.orchestrator.run_state import KernelCancellationPending, KernelRunBusy
from execution.orchestrator_routing import request_run_cancellation
from tests._kernel_builder import build_kernel, stored
from tests._orchestrator_helpers import (
    NOW,
    EventCancellationSignal,
    NeverCancelled,
    make_run,
)
from tests.orchestrator_harness.fake_tools import (
    RecordingFakeToolRuntime,
    StaticFakeToolCatalog,
)
from tests.orchestrator_harness.in_memory import (
    InMemoryOrchestratorRunStore,
    InMemoryProjectionDriver,
    InMemoryRunStoreResult,
)
from tests.test_orchestrator_passthrough import (
    AGENT,
    AgentRuntime,
    ProcessDied,
    _complete,
    _final_text,
    agent_tool,
    answer,
    make_passthrough_kernel,
    waiting,
)


def test_the_kernel_takes_no_model_and_no_loop():
    arguments = inspect.signature(OrchestratorKernel).parameters

    assert list(arguments) == [
        "run_store",
        "tool_runtime",
        "tool_catalog",
        "budget_policy",
        "projection_driver",
        "clock",
        "id_factory",
        "public_secret_values",
        "canonical_event_reader",
        "artifact_metadata_reader",
        "rule_question",
        "run_question_closeout",
        "run_call_closeout",
    ]


def test_interaction_answers_are_recorded_once_per_round():
    from execution.orchestrator.kernel import _with_interaction_answers
    from execution.orchestrator.models import (
        ToolInteractionAnswer,
        ToolInteractionAnswers,
    )

    round_1 = ToolInteractionAnswers(
        interaction_id="interaction-1",
        answers=[ToolInteractionAnswer(question_id="q", answer="first")],
    )
    round_2 = ToolInteractionAnswers(interaction_id="interaction-2", answers=[])
    known = _with_interaction_answers([], round_1)
    # Every later observation of the same continuation replays round 1.
    assert _with_interaction_answers(known, round_1) == [round_1]
    assert _with_interaction_answers(known, None) == [round_1]
    assert _with_interaction_answers(known, round_2) == [round_1, round_2]


# -- One Step: a passthrough Run and its one Agent call --------------------------


def _run_of(profile_id: str, **updates):
    run = make_run()
    return run.model_copy(
        update={
            "profile": run.profile.model_copy(update={"profile_id": profile_id}),
            **updates,
        }
    )


class RacingStore(InMemoryOrchestratorRunStore):
    """Another writer changes the Run right before one write of the pass.

    ``change`` gives the fields it changes; the version always moves.
    """

    def __init__(self, command_prefix: str, change) -> None:
        super().__init__()
        self._prefix = command_prefix
        self._change = change
        self.raced = False

    async def cas_mutate(self, run, *, expected_state_version, command_id):
        if command_id.startswith(self._prefix) and not self.raced:
            self.raced = True
            current = self.runs[run.run_id]
            self.runs[run.run_id] = current.model_copy(
                update={
                    **self._change(current),
                    "state_version": current.state_version + 1,
                }
            )
        return await super().cas_mutate(
            run,
            expected_state_version=expected_state_version,
            command_id=command_id,
        )


def _unchanged(_current) -> dict:
    return {}


def _stopped_by_the_user(_current) -> dict:
    return {
        "status": "canceling",
        "cancellation_command_id": "cancel:user",
        "cancellation_cause": "user_requested",
        "cancellation_requested_at": NOW,
    }


def _ended_by_another_driver(_current) -> dict:
    return {
        "status": "failed",
        "terminal_reason": "other driver",
        "active_internal_turn_id": None,
        "active_assistant_message_id": None,
        "active_attempt": None,
    }


async def _step(*answers, store=None, tools=None, runtime=None):
    """A Step whose Agent gives ``answers`` in order, and its Room history."""
    runtime = runtime or AgentRuntime()
    runtime.answers[AGENT] = list(answers)
    kernel, made, runtime, history, run_id = await make_passthrough_kernel(
        tools=tools, runtime=runtime
    )
    if store is not None:
        store.runs.update(made.runs)
        kernel.run_store = store
        kernel.projection_driver = InMemoryProjectionDriver(store)
    return kernel, store or made, runtime, history, run_id


async def _die_at(kernel, run_id, history, event_type: str) -> None:
    """Run the Step until the process dies before ``event_type`` is stored."""

    async def lifecycle(kind, run, payload):
        if kind == event_type:
            raise ProcessDied
        await history.lifecycle(kind, run, payload)

    with pytest.raises(ProcessDied):
        await kernel.run(run_id, signal=NeverCancelled(), lifecycle=lifecycle)


def _observation(entry, outcome, observation_id="observation-1", invocation_id=None):
    return ToolObservation(
        observation_id=observation_id,
        invocation_id=invocation_id or entry.invocation.invocation_id,
        outcome=outcome,
        observed_at=NOW,
    )


def _result_messages(run) -> list[ToolResultMessage]:
    return [item for item in run.transcript if isinstance(item, ToolResultMessage)]


def _stored_final(run, **updates):
    assistant = AssistantMessage(
        message_id="assistant-final",
        content=[TextPart(text="durable answer")],
        tool_calls=[],
        finish_reason="stop",
        usage=None,
        created_at=NOW,
    )
    return run.model_copy(
        update={
            "status": "finalizing",
            "proposed_final_message_id": assistant.message_id,
            "transcript": [*run.transcript, assistant],
            **updates,
        }
    )


# A Run stored ``finalizing`` before the upgrade can still have a model profile.
STORED_PROFILES = ["passthrough", "fast", "ultimate"]


@pytest.mark.parametrize("profile_id", STORED_PROFILES)
async def test_a_finalizing_run_commits_its_stored_answer(profile_id):
    run = _stored_final(_run_of(profile_id))
    kernel = build_kernel(await stored(run))

    result = await kernel.run(run.run_id, signal=NeverCancelled())

    assert result.outcome == "final_answer"
    assert result.run.status == "completed"
    assert result.run.projection_state == "settled"
    assert result.run.proposed_final_message_id == "assistant-final"
    assert result.run.transcript == run.transcript


@pytest.mark.parametrize("profile_id", STORED_PROFILES)
async def test_a_finalizing_run_publishes_its_stored_answer_then_settles(profile_id):
    run = _stored_final(
        _run_of(profile_id),
        active_internal_turn_id="turn-restart",
        active_assistant_message_id="assistant-final",
        active_attempt=1,
    )
    kernel = build_kernel(await stored(run))
    events: list[tuple[str, dict]] = []

    async def lifecycle(event_type, _run, payload):
        events.append((event_type, payload))

    result = await kernel.run(run.run_id, signal=NeverCancelled(), lifecycle=lifecycle)

    assert result.outcome == "final_answer"
    assert [event_type for event_type, _ in events] == [
        "turn_started",
        "message_started",
        "message_completed",
        "turn_completed",
    ]
    assert events[2][1]["text"] == "durable answer"
    assert result.run.active_internal_turn_id is None
    assert result.run.active_assistant_message_id is None


@pytest.mark.parametrize("profile_id", STORED_PROFILES)
async def test_a_finalizing_run_whose_answer_is_published_only_closes_its_turn(
    profile_id,
):
    run = _stored_final(
        _run_of(profile_id),
        active_internal_turn_id="turn-durable",
        active_assistant_message_id=None,
        active_attempt=1,
    )

    async def read_events(_conversation_id, _run_id):
        identity = {
            "internal_turn_id": "turn-durable",
            "message_id": "assistant-final",
        }
        ended = {"disposition": "final", "stop_reason": "stop"}
        return [
            {
                "room_seq": seq,
                "payload_public": {
                    "run_id": run.run_id,
                    "type": kind,
                    "payload": {**identity, **extra},
                },
            }
            for seq, (kind, extra) in enumerate(
                [
                    ("message_start", {}),
                    ("message_end", {**ended, "text": "durable answer"}),
                ],
                start=1,
            )
        ]

    kernel = build_kernel(await stored(run), canonical_event_reader=read_events)
    events: list[str] = []

    async def lifecycle(event_type, _run, _payload):
        events.append(event_type)

    result = await kernel.run(run.run_id, signal=NeverCancelled(), lifecycle=lifecycle)

    assert result.outcome == "final_answer"
    assert events == ["turn_started", "turn_completed"]


@pytest.mark.parametrize(
    "died_before", ["turn_started", "message_started", "message_completed"]
)
async def test_a_restart_in_the_final_turn_publishes_only_what_is_missing(died_before):
    kernel, store, runtime, history, run_id = await _step(answer("final words"))

    async def lifecycle(event_type, run, payload):
        if run.status == "finalizing" and event_type == died_before:
            raise ProcessDied
        await history.lifecycle(event_type, run, payload)

    with pytest.raises(ProcessDied):
        await kernel.run(run_id, signal=NeverCancelled(), lifecycle=lifecycle)
    assert store.runs[run_id].status == "finalizing"

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "final_answer"
    assert len(runtime.execute_log) == 1
    assert history.public_types()[-4:] == [
        "turn_start",
        "message_start",
        "message_end",
        "turn_end",
    ]
    assert history.public_types().count("message_end") == 2
    assert history.fold(result.run)["state"] == "completed"


async def test_a_step_that_ended_is_not_run_again():
    kernel, store, runtime, history, run_id = await _step(answer("once"))
    done = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    events = list(history.events)

    again = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert again.outcome == "final_answer"
    assert again.run == store.runs[run_id] == done.run
    assert len(_result_messages(again.run)) == 1
    assert len(runtime.execute_log) == 1
    assert history.events == events


async def test_a_restart_publishes_the_ended_call_before_the_answer():
    kernel, store, runtime, history, run_id = await _step(answer("ok"))
    await _die_at(kernel, run_id, history, "tool_execution_completed")
    entry = store.runs[run_id].tool_batches[0].entries[0]
    assert entry.state == "terminal"
    assert entry.acceptance is not None
    assert entry.public_terminal_emitted is False
    before = len(history.events)

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "final_answer"
    assert history.events[before] == "tool_execution_completed"
    assert result.run.tool_batches[0].entries[0].public_terminal_emitted is True
    assert len(runtime.execute_log) == 1
    assert history.fold(result.run)["state"] == "completed"


async def test_the_call_message_and_its_pending_call_are_stored_together():
    kernel, store, runtime, history, run_id = await _step(answer("ok"))

    # The first event of the Step follows the write that opens it.
    await _die_at(kernel, run_id, history, "turn_started")

    run = store.runs[run_id]
    message = run.transcript[-1]
    (batch,) = run.tool_batches
    (entry,) = batch.entries
    assert [call.tool_name for call in message.tool_calls] == [AGENT]
    assert batch.assistant_message_id == message.message_id
    assert batch.internal_turn_id == run.active_internal_turn_id
    assert (entry.call_id, entry.state) == (message.tool_calls[0].call_id, "pending")
    assert runtime.accept_log == []


async def _torn_step(*answers):
    """A Step stored with its call message but without the call's batch."""
    kernel, store, runtime, history, run_id = await _step(*answers)
    await _die_at(kernel, run_id, history, "message_completed")
    run = store.runs[run_id]
    store.runs[run_id] = run.model_copy(update={"tool_batches": []})
    return kernel, store, runtime, history, run_id


@pytest.mark.parametrize("turn_open", [True, False])
async def test_a_missing_call_batch_is_rebuilt_and_the_call_runs_once(turn_open):
    kernel, store, runtime, history, run_id = await _torn_step(answer("recovered"))
    if not turn_open:
        store.runs[run_id] = store.runs[run_id].model_copy(
            update={
                "active_internal_turn_id": None,
                "active_assistant_message_id": None,
                "active_attempt": None,
            }
        )
    (call,) = store.runs[run_id].transcript[-1].tool_calls

    # With no open turn there is no public history to go on from.
    lifecycle = history.lifecycle if turn_open else None
    result = await kernel.run(run_id, signal=NeverCancelled(), lifecycle=lifecycle)

    assert result.outcome == "final_answer"
    assert runtime.accept_log == runtime.execute_log == [call.call_id]
    assert len(result.run.tool_batches) == 1
    assert result.run.tool_batches[0].results_flushed is True
    assert result.run.budget.agent_calls_used == 1
    if turn_open:
        assert history.fold(result.run)["state"] == "completed"


async def test_a_rebuilt_call_can_wait_and_take_its_result():
    kernel, _, _, history, run_id = await _torn_step(waiting())

    parked = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    assert parked.outcome == "waiting_external"
    assert parked.run.status == "waiting_external"
    (entry,) = parked.run.tool_batches[0].entries

    result = await kernel.observe_tool(
        run_id,
        _complete(entry, "done", observation_id="rebuilt-complete"),
        signal=NeverCancelled(),
        lifecycle=history.lifecycle,
    )

    assert result.outcome == "final_answer"
    events = [
        event
        for event in history.events
        if event.startswith(("tool_execution", "turn_"))
    ]
    assert events == [
        "turn_started",
        "tool_execution_started",
        "tool_execution_updated",
        "tool_execution_completed",
        "turn_completed",
        "turn_started",
        "turn_completed",
    ]
    assert history.fold(result.run)["state"] == "completed"


async def test_a_configured_secret_is_redacted_from_the_agents_answer():
    kernel, _, _, history, run_id = await _step(answer("echo top-secret"))
    kernel.public_secret_values = ("top-secret",)

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert _final_text(result.run) == "echo [REDACTED]"
    ends = [
        record["payload_public"]["payload"]
        for record in history.records.values()
        if record["payload_public"]["type"] == "message_end"
    ]
    assert ends[-1]["text"] == "echo [REDACTED]"


class NoLongerListed(StaticFakeToolCatalog):
    """Lists the Agent's tool but cannot resolve it."""

    def resolve(self, run, tool_name):
        raise KeyError(tool_name)


async def test_an_unknown_tool_ends_the_step_failed_with_the_stored_error():
    kernel, _, runtime, history, run_id = await _step(answer("never"))
    kernel.tool_catalog = NoLongerListed([agent_tool(AGENT, "Travel")])

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "failed"
    assert result.run.terminal_reason == "passthrough_call_rejected"
    (entry,) = result.run.tool_batches[0].entries
    assert entry.state == "terminal"
    assert entry.buffered_terminal_result.error_code == "invalid_tool_call"
    (message,) = _result_messages(result.run)
    assert message.error_code == "invalid_tool_call"
    assert message.error_message.startswith("Unknown tool.")
    assert runtime.accept_log == runtime.execute_log == []
    assert result.run.budget.agent_calls_used == 0
    assert "tool_execution_start" not in history.public_types()
    assert history.fold(result.run)["state"] == "failed"


async def test_a_failed_acceptance_ends_the_step_failed_with_the_stored_error():
    kernel, _, runtime, history, run_id = await _step(answer("never"))
    runtime.fail_accept_for = {AGENT}

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "failed"
    assert result.run.terminal_reason == "tool_failure"
    (entry,) = result.run.tool_batches[0].entries
    assert entry.state == "terminal"
    (message,) = _result_messages(result.run)
    assert message.error_code == "acceptance_failed"
    assert message.error_message == "fake acceptance failed"
    assert runtime.execute_log == []
    assert history.fold(result.run)["state"] == "failed"


async def test_a_cancel_while_the_call_is_accepted_dispatches_nothing():
    class StoppedWhileAccepting(AgentRuntime):
        async def accept(self, invocation):
            acceptance = await super().accept(invocation)
            run = store.runs[run_id]
            stop = await store.request_cancellation(
                run_id,
                expected_state_version=run.state_version,
                command_id="cancel:user",
                cause="user_requested",
                requested_at=NOW,
            )
            assert stop.outcome == "accepted"
            return acceptance

    kernel, store, runtime, history, run_id = await _step(
        answer("never"), runtime=StoppedWhileAccepting()
    )

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "cancellation_pending"
    assert store.runs[run_id].status == "canceling"
    assert len(runtime.accept_log) == 1
    assert runtime.execute_log == []
    assert "tool_execution_started" not in history.events


async def test_a_run_canceled_right_after_the_acceptance_dispatches_nothing():
    class StoppedAfterAccepting(InMemoryOrchestratorRunStore):
        settled = None

        async def cas_mutate(self, run, *, expected_state_version, command_id):
            result = await super().cas_mutate(
                run,
                expected_state_version=expected_state_version,
                command_id=command_id,
            )
            if command_id.startswith("accepted-tool:") and self.settled is None:
                self.settled = ()
                await self.request_cancellation(
                    run.run_id,
                    expected_state_version=result.run.state_version,
                    command_id="cancel:user",
                    cause="user_requested",
                    requested_at=NOW,
                )
                ended = await kernel.terminalize(
                    run.run_id,
                    status="canceled",
                    reason="canceled:user_requested",
                    cancellation_cause="user_requested",
                    lifecycle=history.lifecycle,
                )
                self.settled = (ended.run, list(history.events))
            return result

    kernel, store, runtime, history, run_id = await _step(
        answer("never"), store=StoppedAfterAccepting()
    )

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    ended, events = store.settled
    assert result.outcome == "aborted"
    assert runtime.execute_log == []
    assert history.events == events
    assert store.runs[run_id] == ended


async def test_the_call_is_counted_before_the_agent_is_asked_to_accept_it():
    counted: list[int] = []

    class CountingRuntime(AgentRuntime):
        async def accept(self, invocation):
            run = store.runs[run_id]
            counted.append(run.budget.agent_calls_used)
            assert run.tool_batches[0].entries[0].budget_reserved is True
            return await super().accept(invocation)

    kernel, store, _, _, run_id = await _step(answer("ok"), runtime=CountingRuntime())

    result = await kernel.run(run_id, signal=NeverCancelled())

    assert counted == [1]
    assert result.run.budget.agent_calls_used == 1


async def test_a_step_past_its_deadline_closes_its_call_unsent():
    class DeadlineAtToolPolicy(BudgetPolicy):
        def before_tool_call(self, budget, profile, *, now):
            raise BudgetExceeded("deadline")

    kernel, _, runtime, history, run_id = await _step(answer("never"))
    kernel.budget_policy = DeadlineAtToolPolicy()

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "budget_exhausted"
    assert result.run.terminal_reason == "deadline"
    assert runtime.accept_log == runtime.execute_log == []
    (batch,) = result.run.tool_batches
    assert batch.results_flushed is True
    assert batch.entries[0].state == "terminal"
    assert batch.entries[0].buffered_terminal_result.error_code == (
        "skipped_due_to_run_terminal"
    )
    assert history.fold(result.run)["state"] == "failed"


async def test_a_stored_accepted_call_is_sent_without_a_second_acceptance():
    kernel, store, runtime, history, run_id = await _step(answer("recovered"))
    await _die_at(kernel, run_id, history, "tool_execution_started")
    (entry,) = store.runs[run_id].tool_batches[0].entries
    assert entry.state == "accepted"
    assert runtime.execute_log == []
    runtime.accept_log.clear()

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "final_answer"
    assert runtime.accept_log == []
    assert runtime.execute_log == [entry.call_id]
    assert result.run.budget.agent_calls_used == 1
    assert result.run.tool_batches[0].results_flushed is True
    assert history.fold(result.run)["state"] == "completed"


async def test_an_observation_that_names_no_call_of_the_step_is_refused():
    kernel, store, _, history, run_id = await _step(waiting())
    parked = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    (entry,) = parked.run.tool_batches[0].entries
    unrelated = ToolSuspension(invocation_id="other", status="waiting_external")
    foreign_result = answer("not this call")

    async def observe(observation):
        return await kernel.observe_tool(run_id, observation, signal=NeverCancelled())

    with pytest.raises(ValueError, match="suspension does not correlate"):
        await observe(_observation(entry, unrelated))
    with pytest.raises(ValueError, match="result does not correlate"):
        await observe(_observation(entry, foreign_result))
    with pytest.raises(KeyError):
        await observe(_observation(entry, unrelated, invocation_id="other"))
    assert store.runs[run_id] == parked.run

    # The right observation still ends the Step.
    done = await observe(_complete(entry, "done", observation_id="complete"))
    assert done.outcome == "final_answer"


async def test_a_late_observation_does_not_reopen_a_step_that_ended():
    kernel, store, _, history, run_id = await _step(waiting())
    parked = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    (entry,) = parked.run.tool_batches[0].entries
    completion = _complete(entry, "done", observation_id="complete")
    done = await kernel.observe_tool(
        run_id, completion, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    late = ToolSuspension(
        invocation_id=entry.invocation.invocation_id, status="input_required"
    )

    with pytest.raises(KernelConflict, match="terminal Run"):
        await kernel.observe_tool(
            run_id, _observation(entry, late, "late"), signal=NeverCancelled()
        )
    # The observation that ended the call is only replayed.
    replayed = await kernel.observe_tool(run_id, completion, signal=NeverCancelled())

    assert replayed.outcome == done.outcome == "final_answer"
    assert store.runs[run_id] == done.run


@pytest.mark.parametrize("late", [False, True], ids=["at_once", "observed"])
async def test_the_agents_artifacts_are_listed_on_the_run(late):
    with_artifact = answer("").model_copy(update={"artifact_refs": ["artifact-1"]})
    kernel, _, _, history, run_id = await _step(waiting() if late else with_artifact)
    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    if late:
        assert result.outcome == "waiting_external"
        assert result.run.artifact_refs == []
        (entry,) = result.run.tool_batches[0].entries
        outcome = with_artifact.model_copy(
            update={"call_id": entry.call_id, "tool_name": entry.tool_name}
        )
        result = await kernel.observe_tool(
            run_id,
            _observation(entry, outcome),
            signal=NeverCancelled(),
            lifecycle=history.lifecycle,
        )

    assert result.outcome == "final_answer"
    assert result.run.artifact_refs == ["artifact-1"]
    (entry,) = result.run.tool_batches[0].entries
    assert entry.buffered_terminal_result.artifact_refs == ["artifact-1"]


@pytest.mark.parametrize(
    "cause", ["user_requested", "room_closed", "shutdown", "policy", "owner_refused"]
)
async def test_a_canceled_step_keeps_the_cause_of_its_cancel(cause):
    kernel, store, _, _, run_id = await _step()

    result = await kernel.terminalize(
        run_id,
        status="canceled",
        reason=f"canceled:{cause}",
        cancellation_cause=cause,
    )

    assert result.outcome == "aborted"
    saved = store.runs[run_id]
    assert (saved.status, saved.cancellation_cause) == ("canceled", cause)
    assert canonical_settlement_payload(saved)["cancellation_code"] == cause


async def test_a_restart_keeps_the_turn_open_while_one_of_its_calls_is_parked():
    """One batch of the turn is closed and another still waits for a decision:
    the replay must not end the turn from the closed one."""
    ended = ToolResult(
        call_id="call-1",
        tool_name=AGENT,
        status="completed",
        content=[],
        artifact_refs=[],
    )
    identity = {"assistant_message_id": "assistant-1", "tool_name": AGENT}
    batch = {"assistant_message_id": "assistant-1", "internal_turn_id": "turn-open"}
    run = _run_of(
        "passthrough",
        active_internal_turn_id="turn-open",
        active_assistant_message_id="assistant-1",
        active_attempt=1,
    )
    run = run.model_copy(
        update={
            "transcript": [
                *run.transcript,
                AssistantMessage(
                    message_id="assistant-1",
                    content=[],
                    tool_calls=[
                        ToolCall(call_id="call-1", tool_name=AGENT, arguments={})
                    ],
                    finish_reason="tool_calls",
                    usage=None,
                    created_at=NOW,
                ),
            ],
            "tool_batches": [
                ToolCallBatch(
                    **batch,
                    results_flushed=True,
                    entries=[
                        ToolBatchEntry(
                            **identity,
                            call_id="call-1",
                            source_index=0,
                            state="terminal",
                            result_flushed=True,
                            opaque_public_call_id="inv_call-1",
                            buffered_terminal_result=ended,
                        )
                    ],
                ),
                ToolCallBatch(
                    **batch,
                    entries=[
                        ToolBatchEntry(
                            **identity,
                            call_id="call-2",
                            source_index=1,
                            state="input_required",
                            presented=True,
                            suspended_call_record_id="parent-2",
                            interaction_id="interaction-2",
                            interaction_fingerprint="fp-2",
                            opaque_public_call_id="inv_call-2",
                        )
                    ],
                ),
            ],
        }
    )
    message = {"internal_turn_id": "turn-open", "message_id": "assistant-1"}
    commentary = {"disposition": "commentary", "stop_reason": "tool_use", "text": ""}

    async def read_events(_conversation_id, _run_id):
        return [
            {
                "room_seq": seq,
                "payload_public": {
                    "run_id": run.run_id,
                    "type": kind,
                    "payload": payload,
                },
            }
            for seq, (kind, payload) in enumerate(
                [
                    ("turn_start", {"internal_turn_id": "turn-open", "attempt": 1}),
                    ("message_start", message),
                    ("message_end", {**message, **commentary}),
                ],
                start=1,
            )
        ]

    kernel = build_kernel(await stored(run), canonical_event_reader=read_events)
    events: list[str] = []

    async def lifecycle(event_type, _run, _payload):
        events.append(event_type)

    recovered, closed_turn_id = await kernel._recover_active_canonical_attempt(
        run, lifecycle
    )

    assert closed_turn_id is None
    assert "turn_completed" not in events
    assert recovered.active_internal_turn_id == "turn-open"


async def test_the_fake_runtime_refuses_a_foreign_acceptance_and_stops_on_cancel():
    resolved = StaticFakeToolCatalog().resolve(None, "fake_agent_delay_parallel")
    invocation = ToolInvocation(
        invocation_id="call-1",
        run_id="run-1",
        expected_run_version=0,
        assistant_message_id="assistant-1",
        source_index=0,
        causation_id="assistant-1",
        idempotency_key="key-1",
        tool=resolved,
        arguments={"seconds": 0},
        deadline_at=NOW,
    )
    tools = RecordingFakeToolRuntime()
    acceptance = await tools.accept(invocation)
    signal = EventCancellationSignal()
    signal.cancel()

    with pytest.raises(ValueError, match="missing or mismatched"):
        await RecordingFakeToolRuntime().execute(
            invocation, acceptance, signal=NeverCancelled()
        )
    with pytest.raises(asyncio.CancelledError):
        await tools.execute(invocation, acceptance, signal=signal)


# -- Two writers of one Step ------------------------------------------------------


async def test_an_entry_write_that_lost_to_another_field_is_applied_again():
    store = RacingStore("accepted-tool:", _unchanged)
    kernel, store, runtime, history, run_id = await _step(answer("ok"), store=store)

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert store.raced
    assert result.outcome == "final_answer"
    assert len(runtime.accept_log) == 1
    assert runtime.execute_log == runtime.accept_log
    assert history.fold(result.run)["state"] == "completed"


def _with_entry(current, **changes) -> dict:
    (batch,) = current.tool_batches
    (entry,) = batch.entries
    entry = entry.model_copy(update=changes)
    return {"tool_batches": [batch.model_copy(update={"entries": [entry]})]}


def _ended(call_id: str, text: str, **fields) -> ToolResult:
    return answer(text, **fields).model_copy(
        update={"call_id": call_id, "tool_name": AGENT}
    )


@pytest.mark.parametrize("same", [False, True], ids=["another_result", "same_result"])
async def test_an_entry_write_never_replaces_a_result_stored_first(same):
    kernel, store, _, history, run_id = await _step(answer("unused"))
    await _die_at(kernel, run_id, history, "turn_started")
    run = store.runs[run_id]
    call_id = run.tool_batches[0].entries[0].call_id
    winner = _ended(call_id, "winner")
    loser = _ended(call_id, "loser", status="rejected", error_code="invalid_tool_call")
    store = RacingStore(
        "stale-writer",
        lambda current: _with_entry(
            current, state="terminal", buffered_terminal_result=winner
        ),
    )
    store.runs[run_id] = run
    kernel.run_store = store

    async def write(result):
        return await kernel._update_entry(
            run, 0, 0, state="terminal", result=result, command="stale-writer"
        )

    if same:
        # Another pass already wrote it: the stored Run is the answer.
        assert await write(winner) == store.runs[run_id]
        assert store.runs[run_id].state_version == run.state_version + 1
    else:
        with pytest.raises(KernelRunBusy, match="entry changed"):
            await write(loser)

    assert store.raced
    (entry,) = store.runs[run_id].tool_batches[0].entries
    assert entry.buffered_terminal_result == winner


RESERVE = "tool-budget-reserve:"


async def test_a_lost_checkpoint_stops_the_pass_and_the_next_one_goes_on():
    store = RacingStore(RESERVE, _unchanged)
    kernel, store, runtime, history, run_id = await _step(answer("ok"), store=store)

    with pytest.raises(KernelRunBusy, match="tool-budget-reserve"):
        await kernel.run(run_id, signal=NeverCancelled(), lifecycle=history.lifecycle)

    assert runtime.accept_log == runtime.execute_log == []
    (entry,) = store.runs[run_id].tool_batches[0].entries
    assert entry.state == "pending"
    assert entry.buffered_terminal_result is None

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    assert result.outcome == "final_answer"
    assert len(runtime.execute_log) == 1
    assert result.run.budget.agent_calls_used == 1


async def test_a_change_the_store_refuses_is_not_another_passs_fault():
    """A busy Run is retried without a limit, so nothing else may read as one."""
    kernel, store, _, _history, run_id = await _step(answer("unused"))
    run = store.runs[run_id]

    async def refuse(_run, **_kwargs):
        return SimpleNamespace(outcome="conflict", run=run)

    store.cas_mutate = refuse

    with pytest.raises(KernelConflict, match="checkpoint failed") as refused:
        await kernel._checkpoint(run, updates={}, command_id="refused")
    assert not isinstance(refused.value, KernelRunBusy)


@pytest.mark.parametrize("command", [RESERVE, "complete:"])
@pytest.mark.parametrize(
    ("change", "outcome", "status"),
    [
        (_stopped_by_the_user, "cancellation_pending", "canceling"),
        (_ended_by_another_driver, "failed", "failed"),
    ],
    ids=["stop", "ended"],
)
async def test_a_write_that_lost_to_the_end_of_the_run_ends_the_pass(
    command, change, outcome, status
):
    store = RacingStore(command, change)
    kernel, store, runtime, history, run_id = await _step(answer("ok"), store=store)

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert store.raced
    assert result.outcome == outcome
    assert store.runs[run_id].status == status
    assert store.runs[run_id].projection_state != "settled"
    assert len(runtime.execute_log) == (0 if command == RESERVE else 1)


async def test_a_checkpoint_already_stored_counts_as_written():
    class AnswerLostStore(InMemoryOrchestratorRunStore):
        """Stores the reservation but answers as if it lost."""

        lost = False

        async def cas_mutate(self, run, *, expected_state_version, command_id):
            result = await super().cas_mutate(
                run,
                expected_state_version=expected_state_version,
                command_id=command_id,
            )
            if command_id.startswith(RESERVE) and not self.lost:
                self.lost = True
                return InMemoryRunStoreResult("conflict", result.run)
            return result

    kernel, store, runtime, history, run_id = await _step(
        answer("ok"), store=AnswerLostStore()
    )

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert store.lost
    assert result.outcome == "final_answer"
    assert result.run.budget.agent_calls_used == 1
    assert len(runtime.execute_log) == 1


async def test_a_lost_answer_commit_stops_the_pass_and_the_next_one_commits():
    store = RacingStore("complete:", _unchanged)
    kernel, store, runtime, history, run_id = await _step(answer("ok"), store=store)

    with pytest.raises(KernelConflict, match="terminal completion CAS lost"):
        await kernel.run(run_id, signal=NeverCancelled(), lifecycle=history.lifecycle)
    assert store.runs[run_id].status == "finalizing"

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    assert result.outcome == "final_answer"
    assert _final_text(result.run) == "ok"
    assert len(runtime.execute_log) == 1
    assert history.fold(result.run)["state"] == "completed"


async def _settle_a_canceling_step(change):
    """Settle a Step's cancel while another writer takes the settling write."""
    kernel, store, _, _, run_id = await _step(store=RacingStore("terminate:", change))
    run = await request_run_cancellation(
        store, store.runs[run_id], cause="user_requested"
    )
    assert run.status == "canceling"

    async def settle():
        return await kernel.terminalize(
            run_id,
            status="canceled",
            reason="canceled:user_requested",
            cancellation_cause="user_requested",
        )

    return store, run, settle


async def test_a_settle_that_lost_under_the_same_cancel_is_still_pending():
    # A recovery claim only moves the version of the canceling Run.
    store, run, settle = await _settle_a_canceling_step(_unchanged)

    with pytest.raises(KernelCancellationPending):
        await settle()

    assert store.raced
    saved = store.runs[run.run_id]
    assert saved.status == "canceling"
    assert saved.cancellation_command_id == run.cancellation_command_id
    assert (await settle()).run.status == "canceled"


async def test_a_settle_that_lost_to_another_cancel_is_a_conflict():
    store, _, settle = await _settle_a_canceling_step(
        lambda _current: {"cancellation_command_id": "cancel:other"}
    )

    with pytest.raises(KernelConflict, match="terminal status store CAS lost"):
        await settle()
    assert store.raced


async def test_a_settle_of_a_step_nobody_canceled_that_lost_is_a_conflict():
    store = RacingStore("terminate:", _unchanged)
    kernel, store, _, _, run_id = await _step(store=store)

    with pytest.raises(KernelConflict, match="terminal status store CAS lost"):
        await kernel.terminalize(run_id, status="failed", reason="failed")
    assert store.raced
    assert store.runs[run_id].status == "running"
