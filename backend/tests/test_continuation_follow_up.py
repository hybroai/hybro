"""A bounded follow-up after an acknowledged answer.

When the Agent answers a continuation with ``working``, only the recovery
cycle polled the call, so a completion one second later reached the Run up
to 30 s late. The follow-up probes the call at 1, 3, 7 and 15 s and runs the
answer's wake once the call leaves ``working``.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from execution.orchestrator.a2a_runtime.errors import RecoverableTransportError
from execution.orchestrator.a2a_runtime.follow_up import ContinuationFollowUps
from execution.orchestrator.a2a_runtime.models import (
    A2ADispatchReceipt,
    NormalizedA2AObservation,
)
from execution.orchestrator.models import ToolResult
from execution.orchestrator_routing import DualRuntimeRouter
from tests.test_orchestrator_a2a_hitl_recovery_auth import Authorization
from tests.test_refused_continuation import answer, load_call, setup
from tests.test_stale_progress_rows import RecordingArtifacts

from ._orchestrator_helpers import NOW


class ScriptedAgent:
    """Acknowledges the answer; each ``GetTask`` returns the next receipt."""

    def __init__(self, *inspections):
        self.inspections = list(inspections)
        self.commands = []
        self.inspected = 0
        self.during_inspection = None

    async def continue_task(self, command):
        self.commands.append(command)
        return A2ADispatchReceipt(outcome="accepted")

    async def inspect_continuation(self, command):
        self.inspected += 1
        hook, self.during_inspection = self.during_inspection, None
        if hook is not None:
            await hook()
        outcome = self.inspections.pop(0) if self.inspections else "working"
        if isinstance(outcome, Exception):
            raise outcome
        if outcome == "working":
            return A2ADispatchReceipt(outcome="accepted")
        status, refs = outcome
        return A2ADispatchReceipt(
            outcome="terminal",
            terminal_observation=NormalizedA2AObservation(
                observation_id=f"get-task-{status}",
                call_record_id=command.call_record_id,
                source_kind="inspection",
                source_identity=f"get-task:{status}",
                binding_scope="endpoint",
                event_kind="terminal",
                observed_at=NOW,
                task_id=command.task_id,
                context_id=command.context_id,
                status=status,
                artifact_refs=list(refs),
            ),
        )


class Runs:
    def __init__(self, status="waiting_external"):
        self.status = status

    async def load(self, run_id):
        return SimpleNamespace(run_id=run_id, status=self.status)


class Clock:
    """A patched sleep that first makes the call due, as a real wait would."""

    def __init__(self, h):
        self.h = h
        self.sleeps = []
        self.before = {}
        self.block = None

    async def sleep(self, seconds):
        index = len(self.sleeps)
        self.sleeps.append(seconds)
        if self.block is not None:
            await self.block.wait()
        hook = self.before.get(index)
        if hook is not None:
            await hook()
        call = await load_call(self.h)
        if call.next_attempt_at is not None and call.claim_owner is None:
            due = call.model_copy(
                update={
                    "next_attempt_at": datetime.now(UTC) - timedelta(seconds=1),
                    "state_version": call.state_version + 1,
                }
            )
            await self.h["ledger"].cas(due, expected_state_version=call.state_version)


async def acknowledged(agent, *, runs=None):
    h = await setup(dispatch=agent, authorization=Authorization())
    h["processor"].artifacts = RecordingArtifacts()
    assert await answer(h) == "working"
    # Bound after the answer: only the Run's status matters from here.
    h["coordinator"].run_store = runs or Runs()
    acked = await load_call(h)
    assert acked.continuation_state == "accepted"
    runtime = SimpleNamespace(
        call_ledger=h["ledger"],
        observation_inbox=h["inbox"],
        observation_processor=h["processor"],
    )
    router = DualRuntimeRouter(runtime=runtime)
    clock = Clock(h)
    follow_ups = ContinuationFollowUps(
        continuation=h["coordinator"],
        call_ledger=h["ledger"],
        run_store=h["coordinator"].run_store,
        sleep=clock.sleep,
    )
    h.update(router=router, clock=clock, follow_ups=follow_ups)
    return h


def start(h, wake=None):
    h["follow_ups"].start(
        h["call"].call_record_id,
        answered_interaction_id="interaction-1",
        wake=wake or h["router"]._wake_after_hitl_resume,
    )


async def settle(h):
    await asyncio.gather(*list(h["follow_ups"]._tasks), return_exceptions=True)


def results(h) -> list[ToolResult]:
    return [
        value.outcome
        for _run_id, value in h["sink"].values
        if isinstance(value.outcome, ToolResult)
    ]


async def test_a_completion_on_the_second_probe_reaches_the_run():
    agent = ScriptedAgent("working", ("completed", ()))
    h = await acknowledged(agent)

    start(h)
    await settle(h)

    assert agent.inspected == 2
    assert (await load_call(h)).state == "completed"
    [result] = results(h)
    assert result.status == "completed"
    assert h["clock"].sleeps[:1] and len(h["clock"].sleeps) == 2


async def test_a_completion_with_an_artifact_ref_is_materialized_by_the_wake():
    agent = ScriptedAgent(("completed", ("remote-file",)))
    h = await acknowledged(agent)

    start(h)
    await settle(h)

    call = await load_call(h)
    assert call.state == "completed"
    [result] = results(h)
    assert result.artifact_refs == ["room-file:remote-file"]


async def test_an_agent_still_working_after_the_fourth_probe_is_left_to_the_cycle():
    agent = ScriptedAgent()
    h = await acknowledged(agent)
    wake = AsyncMock()

    start(h, wake)
    await settle(h)

    assert agent.inspected == 4
    call = await load_call(h)
    assert call.state == "working"
    assert call.continuation_state == "accepted"
    wake.assert_not_awaited()


async def test_a_failed_inspection_stops_after_one_probe_and_runs_the_wake():
    agent = ScriptedAgent(RecoverableTransportError("down"))
    h = await acknowledged(agent)
    wake = AsyncMock()

    start(h, wake)
    await settle(h)

    assert agent.inspected == 1
    call = await load_call(h)
    assert call.state == "working"
    assert call.continuation_state == "delivery_uncertain"
    assert call.continuation_attempts == 1
    wake.assert_awaited_once_with(
        h["call"].call_record_id, answered_interaction_id="interaction-1"
    )


async def test_a_probe_while_another_owner_holds_the_claim_goes_on():
    agent = ScriptedAgent(("completed", ()))
    h = await acknowledged(agent)

    async def cycle_holds_the_claim():
        call = await load_call(h)
        held = call.model_copy(
            update={
                "continuation_state": "delivery_uncertain",
                "claim_owner": "recovery-cycle",
                "claim_expires_at": datetime.now(UTC) + timedelta(minutes=1),
                "next_attempt_at": None,
                "state_version": call.state_version + 1,
            }
        )
        assert (
            await h["ledger"].cas(held, expected_state_version=call.state_version)
            == "accepted"
        )

    async def cycle_lets_it_go():
        call = await load_call(h)
        released = call.model_copy(
            update={
                "continuation_state": "accepted",
                "claim_owner": None,
                "claim_expires_at": None,
                "next_attempt_at": datetime.now(UTC) - timedelta(seconds=1),
                "state_version": call.state_version + 1,
            }
        )
        assert (
            await h["ledger"].cas(released, expected_state_version=call.state_version)
            == "accepted"
        )

    h["clock"].before = {0: cycle_holds_the_claim, 1: cycle_lets_it_go}

    start(h)
    await settle(h)

    assert agent.inspected == 1
    assert len(h["clock"].sleeps) == 2
    assert (await load_call(h)).state == "completed"


async def test_a_retried_answer_starts_one_follow_up():
    agent = ScriptedAgent()
    h = await acknowledged(agent)
    h["clock"].block = asyncio.Event()

    start(h)
    start(h)
    assert len(h["follow_ups"]._tasks) == 1

    h["follow_ups"].close()
    await settle(h)


async def test_a_canceling_run_stops_without_the_wake():
    agent = ScriptedAgent()
    runs = Runs()
    h = await acknowledged(agent, runs=runs)
    wake = AsyncMock()
    runs.status = "canceling"

    start(h, wake)
    await settle(h)

    assert agent.inspected == 0
    wake.assert_not_awaited()


@pytest.mark.parametrize("status", ["canceled", "completed", "failed"])
async def test_an_ended_run_stops_without_the_wake(status):
    agent = ScriptedAgent()
    runs = Runs()
    h = await acknowledged(agent, runs=runs)
    wake = AsyncMock()
    runs.status = status

    start(h, wake)
    await settle(h)

    wake.assert_not_awaited()


async def test_an_agent_task_that_ends_canceled_runs_the_wake():
    agent = ScriptedAgent(("canceled", ()))
    h = await acknowledged(agent)
    wake = AsyncMock()

    start(h, wake)
    await settle(h)

    assert (await load_call(h)).state == "canceled"
    wake.assert_awaited_once()


async def test_close_cancels_a_sleeping_probe_and_starts_no_more():
    agent = ScriptedAgent()
    h = await acknowledged(agent)
    h["clock"].block = asyncio.Event()
    start(h)
    await asyncio.sleep(0)

    h["follow_ups"].close()
    await settle(h)
    start(h)

    assert agent.inspected == 0
    assert h["follow_ups"]._tasks == set()


async def test_close_during_an_inspection_lets_it_finish_and_probes_no_more():
    agent = ScriptedAgent()
    h = await acknowledged(agent)

    async def close_mid_inspection():
        h["follow_ups"].close()
        await asyncio.sleep(0)

    agent.during_inspection = close_mid_inspection
    start(h)
    await settle(h)

    assert agent.inspected == 1
    call = await load_call(h)
    assert call.continuation_state == "accepted"
    assert call.claim_owner is None


async def test_close_during_an_inspection_that_ends_the_call_runs_no_wake():
    agent = ScriptedAgent(("completed", ()))
    h = await acknowledged(agent)
    wake = AsyncMock()

    async def close_mid_inspection():
        h["follow_ups"].close()

    agent.during_inspection = close_mid_inspection
    start(h, wake)
    await settle(h)

    assert (await load_call(h)).state == "completed"
    wake.assert_not_awaited()


async def test_the_cap_starts_no_follow_up_past_32():
    agent = ScriptedAgent()
    h = await acknowledged(agent)
    h["clock"].block = asyncio.Event()

    for index in range(33):
        h["follow_ups"].start(
            f"call-{index}",
            answered_interaction_id="interaction-1",
            wake=AsyncMock(),
        )

    assert len(h["follow_ups"]._tasks) == 32
    h["follow_ups"].close()
    await settle(h)


async def test_a_due_time_past_the_last_probe_leaves_the_call_to_the_cycle():
    agent = ScriptedAgent()
    h = await acknowledged(agent)
    call = await load_call(h)
    later = call.model_copy(
        update={
            "next_attempt_at": datetime.now(UTC) + timedelta(seconds=60),
            "state_version": call.state_version + 1,
        }
    )
    assert (
        await h["ledger"].cas(later, expected_state_version=call.state_version)
        == "accepted"
    )
    wake = AsyncMock()

    start(h, wake)
    await settle(h)

    assert agent.inspected == 0
    assert h["clock"].sleeps == []
    wake.assert_not_awaited()


async def test_a_failing_probe_is_logged_without_its_text(caplog):
    agent = ScriptedAgent()
    h = await acknowledged(agent)

    async def broken_wake(*args, **kwargs):
        raise RuntimeError("secret-token-value")

    agent.inspections = [("completed", ())]
    start(h, broken_wake)
    await settle(h)

    assert "hitl_continuation_follow_up_failed" in caplog.text
    assert "secret-token-value" not in caplog.text


# -- the answer route starts it ----------------------------------------------


def _router(call):
    follow_ups = SimpleNamespace(start=lambda *args, **kwargs: started.append(kwargs))
    started: list = []
    runtime = SimpleNamespace(
        continuation=SimpleNamespace(resume=AsyncMock(return_value=call.state)),
        call_ledger=SimpleNamespace(load_by_record_id=AsyncMock(return_value=call)),
        continuation_follow_ups=follow_ups,
    )
    router = DualRuntimeRouter(runtime=runtime)
    router._wake_after_hitl_resume = AsyncMock()
    return router, started


@pytest.mark.parametrize(
    ("state", "continuation_state", "starts"),
    [
        ("working", "accepted", True),
        ("working", "delivery_uncertain", False),
        ("completed", "accepted", False),
        ("input_required", None, False),
    ],
)
async def test_the_answer_starts_a_follow_up_only_for_an_acknowledged_call(
    state, continuation_state, starts
):
    call = SimpleNamespace(
        state=state,
        continuation_state=continuation_state,
        pending_interaction_id=None,
        interaction_revision=None,
        answer_applied=None,
    )
    router, started = _router(call)

    await router._resume_hitl_answer(
        interaction_id="interaction-1",
        answers=[],
        responder_id="user-1",
        route=SimpleNamespace(
            call_record_id="record-1", interaction_revision=1, fingerprint="fp"
        ),
        run=SimpleNamespace(status="waiting_external"),
        answered_by_client_id=None,
    )

    assert len(started) == (1 if starts else 0)
    if starts:
        assert started[0]["answered_interaction_id"] == "interaction-1"
        assert started[0]["wake"] == router._wake_after_hitl_resume


async def test_a_failed_call_load_after_the_answer_starts_no_follow_up(caplog):
    call = SimpleNamespace(
        state="working",
        continuation_state="accepted",
        pending_interaction_id=None,
        interaction_revision=None,
        answer_applied=None,
    )
    router, started = _router(call)
    router._runtime.call_ledger.load_by_record_id = AsyncMock(
        side_effect=RuntimeError("secret-token-value")
    )

    state = await router._resume_hitl_answer(
        interaction_id="interaction-1",
        answers=[],
        responder_id="user-1",
        route=SimpleNamespace(
            call_record_id="record-1", interaction_revision=1, fingerprint="fp"
        ),
        run=SimpleNamespace(status="waiting_external"),
        answered_by_client_id=None,
    )

    assert state == "working"
    assert started == []
    assert "hitl_continuation_follow_up_failed" in caplog.text
    assert "secret-token-value" not in caplog.text
