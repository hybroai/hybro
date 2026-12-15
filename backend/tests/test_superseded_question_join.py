"""A reply to a held question whose response asks an answered question again.

The owner answered X; the answer's response parked Y and abandoned X as
superseded; the reply to Y gets X asked again. ``dispatch_model_reply`` fails the
parent call with ``agent_question_repeated``, and a store error on the way
suspends the reply so that its retry resolves it.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

import execution.orchestrator.a2a_runtime.runtime as runtime_module
from execution.orchestrator.a2a_runtime.errors import (
    RecoverableAdapterError,
    RecoverableCheckpointError,
)
from execution.orchestrator.a2a_runtime.interaction_outcome import _digest_json
from execution.orchestrator.a2a_runtime.models import (
    A2ADispatchReceipt,
    NormalizedA2AObservation,
)
from execution.orchestrator.models import ToolSuspension
from tests._orchestrator_a2a_helpers import invocation as make_invocation
from tests._orchestrator_a2a_helpers import ledger_record
from tests._orchestrator_helpers import NeverCancelled
from tests._reply_harness import question_spec
from tests.test_orchestrator_a2a_runtime import Dispatch, setup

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


class Harness:
    """The parent parked on Y, X abandoned as superseded, for one Run id."""

    @classmethod
    async def start(cls) -> Harness:
        self = cls()
        self.dispatch = Dispatch()
        real, ledger, _authorization, dispatch, ingress = await setup(
            dispatch=self.dispatch
        )
        self.real, self.ledger, self.ingress = real, ledger, ingress
        self.hitl = real.hitl
        parent = ledger_record(state="input_required").model_copy(
            update={
                # Not the reply's tool, so a result under this name is the parent's.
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
        self.run_id = parent.run_id
        return self

    async def parent_now(self):
        return await self.ledger.load_by_record_id(self.parent.call_record_id)

    def replies_sent(self) -> int:
        return sum(
            1
            for command in self.dispatch.commands
            if type(command).__name__ == "A2AModelReplyCommand"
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
