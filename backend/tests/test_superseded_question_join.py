"""#332 path B at a model Run's join (test 9c and the join cases of test 10).

The owner answered X; the answer's response parked Y and abandoned X as
superseded; the model replies to Y; the reply's response asks X again. The
join fails the parent with ``agent_question_repeated`` and returns that result
under the join's own call id and tool name, so the kernel's correlation check
passes. The real ``A2AAgentToolRuntime`` answers the join under the kernel.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

import execution.orchestrator.a2a_runtime.runtime as runtime_module
import execution.orchestrator.kernel as kernel_module
from execution.orchestrator.a2a_runtime.errors import (
    RecoverableAdapterError,
    RecoverableCheckpointError,
)
from execution.orchestrator.a2a_runtime.in_memory import RunCheckpointReader
from execution.orchestrator.a2a_runtime.ingress import A2AObservationProcessor
from execution.orchestrator.a2a_runtime.interaction_outcome import _digest_json
from execution.orchestrator.a2a_runtime.models import (
    A2ADispatchReceipt,
    NormalizedA2AObservation,
)
from execution.orchestrator.a2a_runtime.recovery import A2ACallRecoveryService
from execution.orchestrator.models import ToolInteractionQuestion, ToolSuspension
from tests._orchestrator_a2a_helpers import invocation as make_invocation
from tests._orchestrator_a2a_helpers import ledger_record
from tests._orchestrator_helpers import (
    NeverCancelled,
    final_events,
    make_kernel,
    make_run,
    tool_events,
)
from tests._reply_harness import question_spec
from tests.test_orchestrator_a2a_runtime import Dispatch, setup
from tests.test_orchestrator_model_first_kernel import InteractionRuntime

X = "interaction-1"
Y = "interaction-2"
X_SPEC = question_spec(X)
Y_SPEC = question_spec(Y, prompt="Which date?")


def _fingerprint(spec) -> str:
    return _digest_json(spec.model_dump(mode="json"))


def _re_ask(parent, observation_id: str = "re-ask-x") -> A2ADispatchReceipt:
    return A2ADispatchReceipt(
        outcome="interaction",
        task_id=parent.a2a_task_id,
        context_id=parent.a2a_context_id,
        interaction_observation=NormalizedA2AObservation(
            observation_id=observation_id,
            call_record_id=parent.call_record_id,
            source_kind="direct",
            source_identity=f"direct:{observation_id}",
            binding_scope=parent.endpoint_scope_digest,
            event_kind="input_required",
            observed_at=datetime.now(UTC),
            task_id=parent.a2a_task_id,
            context_id=parent.a2a_context_id,
            interaction_spec=X_SPEC.model_dump(mode="json"),
        ),
    )


class JoinThroughTheRealRuntime(InteractionRuntime):
    """A fake executor for the parent; the real A2A runtime for the join."""

    def __init__(self, real) -> None:
        super().__init__()
        self.real = real

    async def dispatch_model_reply(
        self, invocation, *, parent_call_record_id, interaction_fingerprint, signal
    ):
        self.model_reply_calls.append(
            (invocation.invocation_id, parent_call_record_id, interaction_fingerprint)
        )
        # The fake tool's schema has no ``task``; the Agent tool input does.
        reply = invocation.model_copy(update={"arguments": {"task": "Rome"}})
        return await self.real.dispatch_model_reply(
            reply,
            parent_call_record_id=parent_call_record_id,
            interaction_fingerprint=interaction_fingerprint,
            signal=signal,
        )


class Harness:
    """The parent parked on Y, X abandoned as superseded, under a model Run."""

    @classmethod
    async def start(cls, *, scripts=None) -> Harness:  # noqa: C901
        self = cls()
        run = make_run()
        self.dispatch = Dispatch()
        real, ledger, _authorization, dispatch, ingress = await setup(
            dispatch=self.dispatch
        )
        self.real, self.ledger, self.ingress = real, ledger, ingress
        self.hitl = real.hitl
        parent = ledger_record(run_id=run.run_id, state="input_required").model_copy(
            update={
                # The parent entry's tool, so its results correlate.
                "tool_name": "fake_agent_pause",
                "a2a_task_id": "task-1",
                "a2a_context_id": "context-1",
                "pending_interaction_id": Y,
                "interaction_revision": 1,
                "interaction_fingerprint": _fingerprint(Y_SPEC),
            }
        )
        assert await ledger.insert(parent) == "accepted"
        await self.hitl.create_or_replay(
            call=parent,
            interaction=X_SPEC,
            interaction_fingerprint=_fingerprint(X_SPEC),
        )
        assert await self.hitl.abandon(
            X,
            call_record_id=parent.call_record_id,
            reason="superseded_by_new_interaction",
        ) in {"accepted", "replayed"}
        await self.hitl.create_or_replay(
            call=parent,
            interaction=Y_SPEC,
            interaction_fingerprint=_fingerprint(Y_SPEC),
        )
        self.parent = parent
        self.dispatch.model_reply_receipt = _re_ask(parent)
        self.tools = JoinThroughTheRealRuntime(real)
        self.tools.suspensions["call-1"] = ToolSuspension(
            invocation_id="call-1",
            status="input_required",
            call_record_id=parent.call_record_id,
            interaction_id=Y,
            interaction_fingerprint=_fingerprint(Y_SPEC),
            questions=[
                ToolInteractionQuestion(
                    question_id="q1", prompt="Which date?", answer_kind="text"
                )
            ],
        )
        self.kernel, self.store, self.model, _ = await make_kernel(
            scripts
            or [
                tool_events(
                    ("call-1", "fake_agent_pause", '{"status":"input_required"}')
                ),
                tool_events(
                    ("call-2", "fake_agent_pause", '{"status":"input_required"}')
                ),
                final_events("done"),
            ],
            run=run,
            tool_runtime=self.tools,
            supervisor_hitl=object(),
        )
        self.run_id = run.run_id
        return self

    async def drive(self):
        return await self.kernel.run(
            self.run_id, signal=NeverCancelled(), lifecycle=None
        )

    async def parent_now(self):
        return await self.ledger.load_by_record_id(self.parent.call_record_id)

    def replies_sent(self) -> int:
        return sum(
            1
            for command in self.dispatch.commands
            if type(command).__name__ == "A2AModelReplyCommand"
        )

    def processor(self) -> A2AObservationProcessor:
        kernel = self.kernel

        class Sink:
            async def deliver(self, run_id, observation):
                await kernel.observe_tool(
                    run_id, observation, signal=NeverCancelled(), lifecycle=None
                )

        class Artifacts:
            async def materialize(self, *args, **kwargs):
                return []

            async def materialize_inbound_artifacts(self, **kwargs):
                return list(kwargs["artifact_refs"])

        checkpoints = RunCheckpointReader(self.store)
        return A2AObservationProcessor(
            inbox=self.ingress.inbox,
            conflicts=self.ingress.conflicts,
            ledger=self.ledger,
            room_epochs=self.real.room_epochs,
            artifacts=Artifacts(),
            hitl=self.hitl,
            sink=Sink(),
            checkpoint_reader=checkpoints,
            outcome_reader=checkpoints,
            observations=self.ingress,
        )

    async def drain(self) -> None:
        processor = self.processor()
        for _ in range(3):
            for row in await self.ingress.inbox.list_due(
                due_at=datetime.now(UTC) + timedelta(hours=1), limit=100
            ):
                await processor.process(row.observation_id)

    def entries(self, run):
        return {
            entry.call_id: entry
            for batch in run.tool_batches
            for entry in batch.entries
        }


# -- Test 9c ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_join_whose_response_asks_a_superseded_question_fails_the_parent():
    harness = await Harness.start()

    result = await harness.drive()

    assert result.outcome == "final_answer"
    assert harness.replies_sent() == 1
    parent = await harness.parent_now()
    assert parent.state == "failed"
    assert parent.error_code == "agent_question_repeated"
    entries = harness.entries(result.run)
    join = entries["call-2"].buffered_terminal_result
    assert (join.call_id, join.tool_name) == ("call-2", "fake_agent_pause")
    assert join.status == "failed"
    assert join.error_code == "agent_question_repeated"
    # Three-way consumption: the parked parent entry ends with the join's
    # result, so the Run does not wait for it.
    assert entries["call-1"].state == "terminal"
    assert (
        entries["call-1"].buffered_terminal_result.error_code
        == "agent_question_repeated"
    )
    # The join marks no executor outcome; the row stays for the ingress.
    row = await harness.ingress.inbox.load("question-repeated-re-ask-x")
    assert (row.delivery_route, row.state) == ("unresolved", "pending")
    assert await harness.ingress.inbox.load("re-ask-x") is None


# -- Test 10, the join's cases ---------------------------------------------------


@pytest.mark.asyncio
async def test_a_failed_read_at_the_join_defers_and_call_recovery_ends_the_parent(
    monkeypatch,
):
    """Q11 (a): the join settles model_reply_dispatch_failed; the parent's
    failure comes after it, through call recovery's inspection."""
    monkeypatch.setattr(kernel_module, "JOIN_DISPATCH_RETRY_BACKOFF_SECONDS", 0)
    emitted: list[tuple[str, dict]] = []
    emit = runtime_module.logger.emit

    def recording(spec, /, **fields):
        emitted.append((spec.name, fields))
        return emit(spec, **fields)

    monkeypatch.setattr(runtime_module.logger, "emit", recording)
    harness = await Harness.start(
        scripts=[
            tool_events(("call-1", "fake_agent_pause", '{"status":"input_required"}')),
            tool_events(("call-2", "fake_agent_pause", '{"status":"input_required"}')),
            # The model reads "could not deliver" and forwards the question.
            tool_events(("call-3", "surface_agent_questions", "{}")),
            final_events("done"),
        ]
    )
    real_read = harness.hitl.abandonment
    reads = []

    async def transient(interaction_id):
        reads.append(interaction_id)
        raise RecoverableAdapterError("transient secret detail")

    harness.hitl.abandonment = transient

    result = await harness.drive()

    assert reads == [X]
    deferred = [
        fields for name, fields in emitted if name == "a2a_model_reply_join_deferred"
    ]
    assert len(deferred) == 1
    assert deferred[0]["error_type"] == "RecoverableAdapterError"
    assert "transient secret detail" not in repr(deferred[0])
    entries = harness.entries(result.run)
    assert (
        entries["call-2"].buffered_terminal_result.error_code
        == "model_reply_dispatch_failed"
    )
    parent = await harness.parent_now()
    assert parent.state == "resuming"
    assert harness.replies_sent() == 1

    # Call recovery inspects the resuming parent and sees X again.
    harness.hitl.abandonment = real_read
    harness.dispatch.receipt = _re_ask(parent, "poll-x")
    recovery = A2ACallRecoveryService(
        ledger=harness.ledger,
        checkpoints=RunCheckpointReader(harness.store),
        room_epochs=harness.real.room_epochs,
        dispatch=harness.dispatch,
        observations=harness.ingress,
        recover_dispatch=lambda record: None,
        hitl=harness.hitl,
    )
    due = parent.model_copy(
        update={
            "next_attempt_at": datetime.now(UTC),
            "state_version": parent.state_version + 1,
        }
    )
    assert (
        await harness.ledger.cas(due, expected_state_version=parent.state_version)
        == "accepted"
    )
    await recovery.recover_call(due, now=datetime.now(UTC))

    parent = await harness.parent_now()
    assert parent.state == "failed"
    assert parent.error_code == "agent_question_repeated"
    await harness.drain()
    run = await harness.store.load(harness.run_id)
    assert (
        harness.entries(run)["call-1"].buffered_terminal_result.error_code
        == "agent_question_repeated"
    )


class ProcessDied(BaseException):
    pass


@pytest.mark.asyncio
async def test_a_crash_at_the_join_after_the_record_is_finished_by_the_ingress(
    monkeypatch,
):
    """Q11 (a): the replay settles the join model_reply_dispatch_failed; the
    ingress then drains the failure row and fails the parent's entry."""
    monkeypatch.setattr(kernel_module, "JOIN_DISPATCH_RETRY_BACKOFF_SECONDS", 0)
    harness = await Harness.start(
        scripts=[
            tool_events(("call-1", "fake_agent_pause", '{"status":"input_required"}')),
            tool_events(("call-2", "fake_agent_pause", '{"status":"input_required"}')),
            # The model reads "could not deliver" and forwards the question.
            tool_events(("call-3", "surface_agent_questions", "{}")),
            final_events("done"),
        ]
    )
    cas = harness.ledger.cas
    died: list[bool] = []

    async def die_at_the_failure_cas(record, *, expected_state_version):
        if record.state == "failed" and not died:
            died.append(True)
            raise ProcessDied
        return await cas(record, expected_state_version=expected_state_version)

    harness.ledger.cas = die_at_the_failure_cas
    with pytest.raises(ProcessDied):
        await harness.drive()
    harness.ledger.cas = cas
    assert (await harness.parent_now()).state == "resuming"
    row = await harness.ingress.inbox.load("question-repeated-re-ask-x")
    assert row.state == "pending"

    result = await harness.drive()

    entries = harness.entries(result.run)
    assert (
        entries["call-2"].buffered_terminal_result.error_code
        == "model_reply_dispatch_failed"
    )
    assert harness.replies_sent() == 1
    await harness.drain()
    parent = await harness.parent_now()
    assert parent.state == "failed"
    assert parent.error_code == "agent_question_repeated"
    run = await harness.store.load(harness.run_id)
    assert (
        harness.entries(run)["call-1"].buffered_terminal_result.error_code
        == "agent_question_repeated"
    )


def _recorded(monkeypatch) -> list[tuple[str, dict]]:
    emitted: list[tuple[str, dict]] = []
    emit = runtime_module.logger.emit

    def recording(spec, /, **fields):
        emitted.append((spec.name, fields))
        return emit(spec, **fields)

    monkeypatch.setattr(runtime_module.logger, "emit", recording)
    return emitted


def _failure_deferred(emitted) -> list[dict]:
    return [
        fields
        for name, fields in emitted
        if name == "a2a_question_repeated_failure_deferred"
    ]


@pytest.mark.asyncio
async def test_a_failed_finalize_at_the_join_suspends_and_its_retry_resolves(
    monkeypatch,
):
    emitted = _recorded(monkeypatch)
    harness = await Harness.start()
    finalize = harness.real.terminal_finalizer.finalize
    failed: list[bool] = []

    async def fails_once(call):
        if not failed:
            failed.append(True)
            raise RecoverableCheckpointError("finalizer unavailable")
        return await finalize(call)

    harness.real.terminal_finalizer.finalize = fails_once
    join = make_invocation(run_id=harness.run_id, call_id="join-1")

    first = await harness.real.dispatch_model_reply(
        join,
        parent_call_record_id=harness.parent.call_record_id,
        interaction_fingerprint=None,
        signal=NeverCancelled(),
    )

    assert isinstance(first, ToolSuspension)
    assert first.status == "waiting_external"
    assert (await harness.parent_now()).state == "failed"
    (deferred,) = _failure_deferred(emitted)
    assert deferred["error_type"] == "RecoverableCheckpointError"
    assert "finalizer unavailable" not in repr(deferred)

    retry = await harness.real.dispatch_model_reply(
        join,
        parent_call_record_id=harness.parent.call_record_id,
        interaction_fingerprint=None,
        signal=NeverCancelled(),
    )

    assert retry.call_id == "join-1"
    assert retry.tool_name == join.tool.definition.name
    assert retry.error_code == "agent_question_repeated"
    assert harness.replies_sent() == 1


@pytest.mark.asyncio
async def test_a_join_whose_failure_cas_loses_to_a_live_winner_suspends(
    monkeypatch,
):
    """A call that moved between the join's read and its failure CAS (call
    recovery's claim) is not failed over it; the join suspends and retries."""
    emitted = _recorded(monkeypatch)
    harness = await Harness.start()
    cas = harness.ledger.cas
    moved: list[int] = []

    async def claimed_first(record, *, expected_state_version):
        if record.state == "failed" and not moved:
            current = await harness.parent_now()
            claimed = current.model_copy(
                update={
                    "claim_owner": "call-recovery",
                    "state_version": current.state_version + 1,
                }
            )
            assert (
                await cas(claimed, expected_state_version=current.state_version)
                == "accepted"
            )
            moved.append(claimed.state_version)
        return await cas(record, expected_state_version=expected_state_version)

    harness.ledger.cas = claimed_first
    join = make_invocation(run_id=harness.run_id, call_id="join-1")

    first = await harness.real.dispatch_model_reply(
        join,
        parent_call_record_id=harness.parent.call_record_id,
        interaction_fingerprint=None,
        signal=NeverCancelled(),
    )

    assert isinstance(first, ToolSuspension)
    parent = await harness.parent_now()
    assert parent.state_version == moved[0]
    assert parent.state != "failed"
    assert _failure_deferred(emitted) == []


async def _join_once(harness):
    return await harness.real.dispatch_model_reply(
        make_invocation(run_id=harness.run_id, call_id="join-1"),
        parent_call_record_id=harness.parent.call_record_id,
        interaction_fingerprint=None,
        signal=NeverCancelled(),
    )


@pytest.mark.asyncio
async def test_a_transient_store_error_in_the_join_s_failure_write_suspends(
    monkeypatch,
):
    """A transient error recording the failure row is a suspension the
    kernel retries, not an immediate tool_execution_failed. Nothing was
    written, so the parent stays resuming: Q11 (a)'s outcome, where call
    recovery's inspection fails it later."""
    emitted = _recorded(monkeypatch)
    harness = await Harness.start()
    record = harness.real.observations.record
    failed: list[bool] = []

    async def transient_once(observation):
        if observation.observation_id.startswith("question-repeated-") and not failed:
            failed.append(True)
            raise RecoverableAdapterError("transient secret detail")
        return await record(observation)

    monkeypatch.setattr(harness.real.observations, "record", transient_once)

    first = await _join_once(harness)

    assert isinstance(first, ToolSuspension)
    assert first.status == "waiting_external"
    (deferred,) = _failure_deferred(emitted)
    assert deferred["error_type"] == "RecoverableAdapterError"
    assert "transient secret detail" not in repr(deferred)
    assert (await harness.parent_now()).state == "resuming"
    assert await harness.ingress.inbox.load("question-repeated-re-ask-x") is None
    retry = await _join_once(harness)
    assert isinstance(retry, ToolSuspension)
    assert harness.replies_sent() == 1


@pytest.mark.asyncio
async def test_a_transient_finalize_error_on_the_join_s_replay_suspends(
    monkeypatch,
):
    """The parent failed, then finalize met a transient store error twice:
    in the failure write, and in the replay of the joined, ended parent."""
    emitted = _recorded(monkeypatch)
    harness = await Harness.start()
    finalize = harness.real.terminal_finalizer.finalize
    failures: list[bool] = []

    async def transient_twice(call):
        if len(failures) < 2:
            failures.append(True)
            raise RecoverableAdapterError("transient secret detail")
        return await finalize(call)

    harness.real.terminal_finalizer.finalize = transient_twice

    first = await _join_once(harness)
    assert isinstance(first, ToolSuspension)
    assert (await harness.parent_now()).state == "failed"
    second = await _join_once(harness)
    assert isinstance(second, ToolSuspension)
    joins = [fields for name, fields in emitted if name.endswith("join_deferred")]
    assert [fields["error_type"] for fields in joins] == ["RecoverableAdapterError"]
    assert "transient secret detail" not in repr(joins)

    third = await _join_once(harness)
    assert third.error_code == "agent_question_repeated"
    assert harness.replies_sent() == 1
