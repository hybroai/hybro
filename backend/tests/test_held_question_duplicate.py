"""A held client question stays held when its first park is delivered again.

The executor path parks the call and leaves the park's inbox row due. The
next observations phase delivers it to the kernel a second time. For a
question held for its client, that duplicate must change nothing: the Run
stays ``waiting_external`` and a pass on is accepted.
"""

from __future__ import annotations

import pytest

from execution.orchestrator.kernel import KernelConflict
from execution.orchestrator.models import (
    ToolInteractionQuestion,
    ToolObservation,
    ToolResult,
    ToolSuspension,
)
from execution.orchestrator.run_state import client_question_action_observation
from tests.test_orchestrator_passthrough import (
    AGENT,
    _agent_entry,
    _opted_in_run,
    make_passthrough_kernel,
    question,
)

from ._orchestrator_helpers import NOW, NeverCancelled


def _duplicate(entry, *, observation_id="park-row-1", **changes) -> ToolObservation:
    outcome = ToolSuspension(
        invocation_id=entry.invocation.invocation_id,
        status=changes.pop("status", entry.state),
        call_record_id=entry.suspended_call_record_id,
        interaction_id=changes.pop("interaction_id", entry.interaction_id),
        interaction_fingerprint=changes.pop(
            "interaction_fingerprint", entry.interaction_fingerprint
        ),
        questions=changes.pop("questions", entry.interaction_questions),
    )
    assert not changes
    return ToolObservation(
        observation_id=observation_id,
        invocation_id=entry.invocation.invocation_id,
        outcome=outcome,
        observed_at=NOW,
    )


def _pass_on(entry) -> ToolObservation:
    return client_question_action_observation(
        call_id=entry.call_id,
        interaction_id="interaction-1",
        interaction_revision=1,
        observed_at=NOW,
    )


async def _held(*, status="input_required", kinds=("questionnaire",)):
    kernel, store, _model, runtime, history, run_id = await make_passthrough_kernel(
        run=_opted_in_run(kinds)
    )
    runtime.answers[AGENT] = [question(status=status, kinds=kinds)]
    held = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    assert held.outcome == "waiting_external"
    return kernel, store, runtime, history, run_id, held.run


def _command_ids(run, prefix: str) -> list[str]:
    return [item for item in run.processed_command_ids if item.startswith(prefix)]


@pytest.mark.parametrize(
    ("status", "kinds"),
    [
        ("input_required", ("questionnaire",)),
        ("auth_required", ("auth_challenge",)),
    ],
)
async def test_a_duplicate_first_park_keeps_the_held_question_held(status, kinds):
    kernel, store, runtime, history, run_id, held = await _held(
        status=status, kinds=kinds
    )
    entry = _agent_entry(held)

    result = await kernel.observe_tool(
        run_id,
        _duplicate(entry),
        signal=NeverCancelled(),
        lifecycle=history.lifecycle,
    )

    stored = await store.load(run_id)
    assert result.outcome == "waiting_external"
    assert stored.status == "waiting_external"
    kept = _agent_entry(stored)
    assert "park-row-1" in kept.processed_observation_ids
    assert kept.held_interaction_id == "interaction-1"
    assert kept.state == status
    # One checkpoint: the observation's own.
    assert stored.state_version == held.state_version + 1
    assert runtime.published == []

    # The same row delivered again returns early on the recorded id.
    again = await kernel.observe_tool(
        run_id,
        _duplicate(entry),
        signal=NeverCancelled(),
        lifecycle=history.lifecycle,
    )
    assert again.outcome == "waiting_external"
    assert (await store.load(run_id)).state_version == stored.state_version

    passed_on = await kernel.observe_tool(
        run_id,
        _pass_on(entry),
        signal=NeverCancelled(),
        lifecycle=history.lifecycle,
    )
    assert passed_on.outcome == "awaiting_user"
    assert runtime.published == [("parent-1", "interaction-1")]
    assert [record["action"] for record in runtime.client_questions] == [
        "held",
        "passed_on",
    ]


async def test_a_stranded_held_run_reaches_waiting_external_on_its_next_drive():
    kernel, store, runtime, history, run_id, held = await _held()
    entry = _agent_entry(held)
    # As today's code leaves it: running, the old wait id already consumed.
    old_wait_id = f"passthrough-wait-client:{entry.call_id}:interaction-1"
    store.runs[run_id] = held.model_copy(
        update={
            "status": "running",
            "processed_command_ids": [
                *(item for item in held.processed_command_ids if item != old_wait_id),
                old_wait_id,
            ],
            "state_version": held.state_version + 1,
        }
    )

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "waiting_external"
    assert (await store.load(run_id)).status == "waiting_external"
    passed_on = await kernel.observe_tool(
        run_id,
        _pass_on(entry),
        signal=NeverCancelled(),
        lifecycle=history.lifecycle,
    )
    assert passed_on.outcome == "awaiting_user"
    assert runtime.published == [("parent-1", "interaction-1")]


async def test_hold_command_ids_and_the_versioned_wait_id():
    kernel, store, _runtime, history, run_id, held = await _held()
    entry = _agent_entry(held)

    assert _command_ids(held, "passthrough-hold:") == [
        f"passthrough-hold:{entry.call_id}:interaction-1"
    ]
    [wait_id] = _command_ids(held, "passthrough-wait-client:")
    prefix = f"passthrough-wait-client:{entry.call_id}:interaction-1:"
    assert wait_id.startswith(prefix)
    assert wait_id[len(prefix) :].isdigit()

    # A drive after the wait checkpoint committed writes no second one.
    again = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    assert again.outcome == "waiting_external"
    stored = await store.load(run_id)
    assert _command_ids(stored, "passthrough-wait-client:") == [wait_id]
    assert stored.state_version == held.state_version

    passed_on = await kernel.observe_tool(
        run_id,
        _pass_on(entry),
        signal=NeverCancelled(),
        lifecycle=history.lifecycle,
    )
    assert passed_on.outcome == "awaiting_user"
    assert _command_ids(await store.load(run_id), "passthrough-passed-on:") == [
        f"passthrough-passed-on:{entry.call_id}:interaction-1"
    ]


async def test_a_surfaced_question_duplicate_still_returns_to_awaiting_user():
    kernel, store, _model, runtime, history, run_id = await make_passthrough_kernel()
    runtime.answers[AGENT] = [question()]
    surfaced = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    assert surfaced.outcome == "awaiting_user"
    entry = _agent_entry(surfaced.run)
    assert entry.held_interaction_id is None

    result = await kernel.observe_tool(
        run_id,
        _duplicate(entry),
        signal=NeverCancelled(),
        lifecycle=history.lifecycle,
    )

    stored = await store.load(run_id)
    assert result.outcome == "awaiting_user"
    assert stored.status == "awaiting_user"
    assert "park-row-1" in _agent_entry(stored).processed_observation_ids


async def test_a_terminal_result_while_held_takes_todays_path():
    kernel, store, _runtime, history, run_id, held = await _held()
    entry = _agent_entry(held)

    await kernel.observe_tool(
        run_id,
        ToolObservation(
            observation_id="terminal-1",
            invocation_id=entry.invocation.invocation_id,
            outcome=ToolResult(
                call_id=entry.call_id,
                tool_name=entry.tool_name,
                status="failed",
                content=[],
                artifact_refs=[],
                error_code="agent_failed",
            ),
            observed_at=NOW,
        ),
        signal=NeverCancelled(),
        lifecycle=history.lifecycle,
    )

    assert (await store.load(run_id)).status == "failed"


@pytest.mark.parametrize(
    "change",
    [
        {"interaction_id": "interaction-2", "interaction_fingerprint": "fp-2"},
        {
            "questions": [
                ToolInteractionQuestion(
                    question_id="q1",
                    prompt="Which city?",
                    answer_kind="text",
                    interaction_kind="questionnaire",
                )
            ]
        },
    ],
    ids=["new_interaction_id", "changed_questions"],
)
async def test_a_changed_interaction_while_held_takes_todays_path(change):
    kernel, store, _runtime, history, run_id, held = await _held()
    entry = _agent_entry(held)

    result = await kernel.observe_tool(
        run_id,
        _duplicate(entry, observation_id="park-row-2", **change),
        signal=NeverCancelled(),
        lifecycle=history.lifecycle,
    )

    # Today's path: a new interaction clears the hold before the kernel
    # decides on it again; the Run does not keep the old hold untouched.
    del result
    kept = _agent_entry(await store.load(run_id))
    assert "park-row-2" in kept.processed_observation_ids
    assert kept.interaction_questions == change.get(
        "questions", entry.interaction_questions
    )


async def test_a_duplicate_on_a_running_run_is_still_refused():
    kernel, store, _runtime, history, run_id, held = await _held()
    entry = _agent_entry(held)
    store.runs[run_id] = held.model_copy(update={"status": "running"})

    with pytest.raises(KernelConflict):
        await kernel.observe_tool(
            run_id,
            _duplicate(entry),
            signal=NeverCancelled(),
            lifecycle=history.lifecycle,
        )


async def test_a_stranded_held_run_heals_on_a_real_store():
    from datetime import timedelta

    from execution.orchestrator.models import RecoveryClaim
    from execution.orchestrator.ports import PendingCallInteraction
    from tests.test_execution_client_question_recovery import (
        AgentRuntime,
        _claim,
        _held_run,
        _kernel,
        _real_store,
    )

    held = await _held_run()
    entry = _agent_entry(held)
    old_wait_id = f"passthrough-wait-client:{entry.call_id}:interaction-1"
    stranded = held.model_copy(
        update={
            "status": "running",
            "processed_command_ids": [
                *(item for item in held.processed_command_ids if item != old_wait_id),
                old_wait_id,
            ],
            "recovery_claim": RecoveryClaim(next_attempt_at=NOW - timedelta(hours=1)),
        }
    )
    store = _real_store()
    await store.collection.insert_one(stranded.model_dump(mode="python"))
    await _claim(store, stranded.run_id)

    runtime = AgentRuntime()
    runtime.pending_interactions["parent-1"] = PendingCallInteraction(
        interaction_id="interaction-1", revision=1
    )

    result = await _kernel(store, runtime).run(stranded.run_id, signal=NeverCancelled())

    assert result.outcome == "waiting_external"
    assert (await store.load(stranded.run_id)).status == "waiting_external"
