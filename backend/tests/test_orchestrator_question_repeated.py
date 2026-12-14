"""#332 path A in the kernel: a question already shown, asked again after a reply.

A passthrough Run whose surface showed a presentation at round ``r`` fails
with ``agent_question_repeated`` when that same presentation comes back at a
later round. ``surfaced_round`` is written only after a successful publish.
"""

from __future__ import annotations

import pytest

from execution.orchestrator.kernel import SURFACE_AGENT_QUESTIONS_TOOL_NAME
from execution.orchestrator.models import TextPart, ToolObservation, ToolResult
from execution.orchestrator.ports import InvalidParkedInteractionTarget
from tests._orchestrator_helpers import NOW, NeverCancelled
from tests.test_orchestrator_passthrough import (
    AGENT,
    ProcessDied,
    _agent_entry,
    make_passthrough_kernel,
    question,
)


def _surface(run):
    [surface] = [
        entry
        for batch in run.tool_batches
        for entry in batch.entries
        if entry.tool_name == SURFACE_AGENT_QUESTIONS_TOOL_NAME
    ]
    return surface


def _surfaces(run):
    return [
        entry
        for batch in run.tool_batches
        for entry in batch.entries
        if entry.tool_name == SURFACE_AGENT_QUESTIONS_TOOL_NAME
    ]


async def _shown_and_answered(*, surfaced_round, call_round):
    """X surfaced and answered; the call entry back on X at ``call_round``.

    The surface entry is terminal with ``surfaced_round``; the call entry is
    presented again on the same presentation, as the re-ask's observation
    leaves it after the kernel presents it.
    """
    kernel, store, model, runtime, history, run_id = await make_passthrough_kernel()
    runtime.answers[AGENT] = [question()]
    parked = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    run = parked.run
    surface = _surface(run)
    assert surface.state == "input_required"
    batches = list(run.tool_batches)
    agent_batch = batches[0]
    agent_entry = agent_batch.entries[0]
    assert agent_entry.presented
    batches[0] = agent_batch.model_copy(
        update={
            "entries": [
                agent_entry.model_copy(update={"client_question_round": call_round})
            ]
        }
    )
    surface_batch = batches[1]
    batches[1] = surface_batch.model_copy(
        update={
            "entries": [
                surface.model_copy(
                    update={
                        "state": "terminal",
                        "surfaced_round": surfaced_round,
                        "buffered_terminal_result": ToolResult(
                            call_id=surface.call_id,
                            tool_name=surface.tool_name,
                            status="completed",
                            content=[TextPart(text="The user's answers were applied.")],
                            artifact_refs=[],
                        ),
                    }
                )
            ]
        }
    )
    changed = run.model_copy(
        update={
            "status": "running",
            "tool_batches": batches,
            "state_version": run.state_version + 1,
        }
    )
    stored = await store.cas_mutate(
        changed,
        expected_state_version=run.state_version,
        command_id="test:re-ask",
    )
    assert stored.outcome == "accepted"
    return kernel, store, model, runtime, history, run_id


# -- Test 4: the rule ---------------------------------------------------------


@pytest.mark.asyncio
async def test_a_presentation_shown_at_an_earlier_round_fails_the_step():
    kernel, _store, model, runtime, history, run_id = await _shown_and_answered(
        surfaced_round=0, call_round=1
    )

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "failed"
    assert result.run.status == "failed"
    assert result.run.terminal_reason == "agent_question_repeated"
    # The termination abandons the parked interaction.
    assert runtime.abandoned == [("parent-1", "interaction-1")]
    assert model.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("surfaced_round", "call_round"),
    [(None, 1), (1, 1), (0, 0)],
    ids=["unknown-round", "same-round", "round-zero"],
)
async def test_a_presentation_not_shown_at_an_earlier_round_waits(
    surfaced_round, call_round
):
    kernel, _store, _model, runtime, history, run_id = await _shown_and_answered(
        surfaced_round=surfaced_round, call_round=call_round
    )

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "waiting_external"
    assert result.run.status == "waiting_external"
    assert runtime.abandoned == []


# -- Test 5: when the round is written ----------------------------------------


@pytest.mark.asyncio
async def test_a_successful_surface_records_the_parked_round():
    kernel, _store, _model, runtime, history, run_id = await make_passthrough_kernel()
    runtime.answers[AGENT] = [question()]
    parked = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    assert _surface(parked.run).surfaced_round == 0
    entry = _agent_entry(parked.run)

    # A reply's response at round 2 asks another question: a new
    # presentation, surfaced at round 2.
    follow_up = question(interaction_id="interaction-2", fingerprint="fp-2")
    again = await kernel.observe_tool(
        run_id,
        ToolObservation(
            observation_id="obs-round-2",
            invocation_id=entry.invocation.invocation_id,
            outcome=follow_up.model_copy(
                update={
                    "invocation_id": entry.invocation.invocation_id,
                    "reply_round": 2,
                }
            ),
            observed_at=NOW,
        ),
        signal=NeverCancelled(),
        lifecycle=history.lifecycle,
    )

    first, second = _surfaces(again.run)
    assert first.state == "terminal"
    assert first.surfaced_round == 0
    assert second.state == "input_required"
    assert second.surfaced_round == 2


@pytest.mark.asyncio
async def test_a_refused_publication_records_no_round():
    kernel, _store, _model, runtime, history, run_id = await make_passthrough_kernel()
    runtime.answers[AGENT] = [question()]
    runtime.publish_error = InvalidParkedInteractionTarget("refused")

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    surface = _surface(result.run)
    assert surface.state == "terminal"
    assert surface.surfaced_round is None


# -- Test 7: a crash between the re-ask's checkpoint and the failure ----------


@pytest.mark.asyncio
async def test_a_crash_before_the_failure_is_finished_by_the_next_drive(
    monkeypatch,
):
    kernel, _store, _model, runtime, history, run_id = await _shown_and_answered(
        surfaced_round=0, call_round=1
    )
    original = kernel._passthrough_fail
    crashed = False

    async def die_once(run, **kwargs):
        nonlocal crashed
        if not crashed:
            crashed = True
            raise ProcessDied
        return await original(run, **kwargs)

    monkeypatch.setattr(kernel, "_passthrough_fail", die_once)
    with pytest.raises(ProcessDied):
        await kernel.run(run_id, signal=NeverCancelled(), lifecycle=history.lifecycle)
    events_before = len(history.events)

    recovered = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert recovered.outcome == "failed"
    assert recovered.run.terminal_reason == "agent_question_repeated"
    after = history.events[events_before:]
    # One failure Turn and one settlement.
    assert after.count("turn_started") == 1
    # The lifecycle names no settlement; the Run's commands do: one failure
    # Turn's command and one termination.
    commands = recovered.run.processed_command_ids
    assert sum(c.startswith("passthrough-failure:") for c in commands) == 1
    assert commands.count(f"terminate-intent:{run_id}") == 1
    assert runtime.abandoned == [("parent-1", "interaction-1")]
    again = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    assert again.outcome == "failed"
    assert history.events[events_before:] == after
