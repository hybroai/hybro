"""A kernel with no model loop ends a model-loop Run instead of running it.

Room chat runs on the bundled orchestrator, so production builds kernels with
no model loop. A ``fast`` or ``ultimate`` Run that an answer, an observation,
a parked answer or a recovery still reaches ends ``failed`` ``interrupted``,
and the kernel makes no model turn and no tool call for it. A ``passthrough``
Run needs no loop; a ``canceling``, terminal, pending-termination or
``finalizing`` Run keeps its own branch.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from execution.orchestrator.kernel import (
    held_call_answer_observation,
    supervisor_answer_observation,
)
from execution.orchestrator.models import (
    AssistantMessage,
    PendingTermination,
    SessionNotice,
    TextPart,
    ToolBatchEntry,
    ToolCall,
    ToolObservation,
    ToolResult,
)
from tests._kernel_builder import build_kernel, stored
from tests._model_loop_runs import stored_run
from tests._orchestrator_helpers import NOW, NeverCancelled, make_run
from tests.test_orchestrator_model_first_kernel import InteractionRuntime
from tests.test_orchestrator_passthrough import question


async def _kernel(run):
    """A kernel on a store that holds ``run``, and its tools."""
    store = await stored(run)
    tools = InteractionRuntime()
    return build_kernel(store, tool_runtime=tools), store, tools


def _run_of(profile_id: str, **updates):
    return make_run(profile_id=profile_id).model_copy(update=updates)


def _assert_interrupted(result, tools):
    assert result.outcome == "failed"
    assert result.run.status == "failed"
    assert result.run.terminal_reason == "interrupted"
    assert tools.accept_log == []
    assert tools.execute_log == []
    for batch in result.run.tool_batches:
        assert all(entry.state == "terminal" for entry in batch.entries)


@pytest.mark.parametrize("profile_id", ["fast", "ultimate"])
async def test_a_model_loop_run_ends_interrupted(profile_id):
    run = _run_of(profile_id)
    kernel, _store, tools = await _kernel(run)

    result = await kernel.run(run.run_id, signal=NeverCancelled())

    _assert_interrupted(result, tools)
    assert len(result.run.transcript) == 1


PARKED = (
    "0_4_10_fast_waiting_external",
    "0_4_10_ultimate_ask",
    "0_4_10_ultimate_agent_question",
    "fast_rule_hold",
)


@pytest.mark.parametrize("name", PARKED)
async def test_a_parked_model_loop_run_reached_again_ends_interrupted(name):
    """A recovery reaches the parked Run."""
    run = stored_run(name)
    assert run.status in {"awaiting_user", "waiting_external"}
    kernel, _store, tools = await _kernel(run)

    result = await kernel.run(run.run_id, signal=NeverCancelled())

    _assert_interrupted(result, tools)


def _late_result(run) -> ToolObservation:
    return ToolObservation(
        observation_id="late-1",
        invocation_id="call-1",
        outcome=ToolResult(
            call_id="call-1",
            tool_name="fake_agent_pause",
            status="completed",
            content=[TextPart(text="a late reply")],
            artifact_refs=[],
        ),
        observed_at=NOW,
    )


def _ask_answer(run) -> ToolObservation:
    return supervisor_answer_observation(run.run_id, "ask-1", "Rome", NOW)


def _approval(run) -> ToolObservation:
    return held_call_answer_observation(run.run_id, "call-1", "Approve", NOW)


@pytest.mark.parametrize(
    ("name", "observation"),
    [
        ("0_4_10_fast_waiting_external", _late_result),
        ("0_4_10_ultimate_ask", _ask_answer),
        ("0_4_10_ultimate_agent_question", _late_result),
        ("fast_rule_hold", _approval),
    ],
)
async def test_an_observation_or_an_answer_ends_the_parked_run(name, observation):
    """It reaches the Run before the upgrade step does; it starts no turn."""
    run = stored_run(name)
    kernel, store, tools = await _kernel(run)
    ends: list[dict] = []

    async def record(event_type, _run, payload):
        if event_type == "tool_execution_completed":
            ends.append(payload)

    result = await kernel.observe_tool(
        run.run_id, observation(run), signal=NeverCancelled(), lifecycle=record
    )

    _assert_interrupted(result, tools)
    assert (await store.load(run.run_id)).status == "failed"
    if observation is _ask_answer:
        # The person's answer is private: the call's end does not carry it.
        assert [payload["result_text"] for payload in ends] == [""]


def _held_beside(*siblings: dict[str, object]):
    """A stored Run whose batch holds the asked call and its siblings."""
    run = stored_run("fast_rule_hold")
    batch = run.tool_batches[0]
    added = [
        ToolBatchEntry(
            assistant_message_id=batch.assistant_message_id,
            source_index=index,
            tool_name="fake_agent_echo",
            **sibling,
        )
        for index, sibling in enumerate(siblings, start=1)
    ]
    calls = [
        ToolCall(call_id=entry.call_id, tool_name=entry.tool_name, arguments={})
        for entry in added
    ]
    transcript = [
        item.model_copy(update={"tool_calls": [*item.tool_calls, *calls]})
        if isinstance(item, AssistantMessage)
        else item
        for item in run.transcript
    ]
    batch = batch.model_copy(update={"entries": [*batch.entries, *added]})
    return run.model_copy(update={"transcript": transcript, "tool_batches": [batch]})


def _refusal(run) -> ToolObservation:
    return held_call_answer_observation(run.run_id, "call-1", "Reject", NOW)


async def test_a_refusal_beside_a_call_that_waited_for_the_rule_ends_the_run():
    """The Run does not go back to waiting on the batch's working Agent."""
    run = _held_beside(
        {"call_id": "call-2", "state": "pending", "rule_deferred": True},
        {"call_id": "call-3", "state": "waiting_external"},
    )
    kernel, _store, tools = await _kernel(run)

    result = await kernel.observe_tool(
        run.run_id, _refusal(run), signal=NeverCancelled(), lifecycle=None
    )

    _assert_interrupted(result, tools)


async def test_a_refusal_beside_a_working_agent_leaves_the_run_waiting_on_it():
    run = _held_beside({"call_id": "call-2", "state": "waiting_external"})
    kernel, store, tools = await _kernel(run)

    result = await kernel.observe_tool(
        run.run_id, _refusal(run), signal=NeverCancelled(), lifecycle=None
    )

    assert result.outcome == "waiting_external"
    assert (await store.load(run.run_id)).status == "waiting_external"
    assert tools.accept_log == []


def _with_an_earlier_batch(entry_update: dict[str, object]):
    """A stored Run whose open turn also holds an earlier, unfinished batch."""
    run = stored_run("0_4_10_fast_waiting_external")
    batch = run.tool_batches[0]
    [entry] = batch.entries
    earlier = batch.model_copy(
        update={
            "assistant_message_id": "assistant-0",
            "entries": [
                entry.model_copy(
                    update={
                        "call_id": "call-0",
                        "assistant_message_id": "assistant-0",
                        "invocation": None,
                        "acceptance": None,
                        "opaque_public_call_id": "inv_call-0",
                        **entry_update,
                    }
                )
            ],
        }
    )
    [assistant] = [
        item for item in run.transcript if isinstance(item, AssistantMessage)
    ]
    first = assistant.model_copy(
        update={
            "message_id": "assistant-0",
            "tool_calls": [
                assistant.tool_calls[0].model_copy(update={"call_id": "call-0"})
            ],
        }
    )
    return run.model_copy(
        update={
            "transcript": [run.transcript[0], first, assistant],
            "tool_batches": [earlier, batch],
        }
    )


async def test_a_result_beside_another_working_batch_leaves_the_run_waiting():
    run = _with_an_earlier_batch({"state": "waiting_external"})
    kernel, store, tools = await _kernel(run)

    result = await kernel.observe_tool(
        run.run_id, _late_result(run), signal=NeverCancelled(), lifecycle=None
    )

    assert result.outcome == "waiting_external"
    assert (await store.load(run.run_id)).status == "waiting_external"
    assert tools.accept_log == []


def _late_question(run) -> ToolObservation:
    return ToolObservation(
        observation_id="late-question-1",
        invocation_id="call-1",
        outcome=question().model_copy(
            update={"invocation_id": "call-1", "call_record_id": "record-1"}
        ),
        observed_at=NOW,
    )


@pytest.mark.parametrize("observation", [_late_result, _late_question])
async def test_an_observation_beside_a_question_the_model_held_ends_the_run(
    observation,
):
    run = _with_an_earlier_batch(
        {
            "state": "input_required",
            "presented": True,
            "interaction_id": "interaction-0",
            "interaction_fingerprint": "fp-0",
            "suspended_call_record_id": "record-0",
        }
    )
    kernel, _store, tools = await _kernel(run)
    tools.parked_calls["record-0"] = ("call-0", "fake_agent_pause")
    tools.parked_calls["record-1"] = ("call-1", "fake_agent_pause")

    result = await kernel.observe_tool(
        run.run_id, observation(run), signal=NeverCancelled(), lifecycle=None
    )

    _assert_interrupted(result, tools)


async def test_a_checkpointed_tool_terminal_is_published_before_the_end():
    """The process stopped with a call's result stored and not yet shown."""
    run = stored_run("0_4_10_fast_waiting_external")
    batch = run.tool_batches[0]
    entry = batch.entries[0].model_copy(
        update={
            "state": "terminal",
            "buffered_terminal_result": _late_result(run).outcome,
        }
    )
    assert not entry.public_terminal_emitted
    run = run.model_copy(
        update={
            "status": "running",
            "tool_batches": [batch.model_copy(update={"entries": [entry]})],
        }
    )
    kernel, _store, tools = await _kernel(run)
    events: list[tuple[str, dict]] = []

    async def record(event_type, _run, payload):
        events.append((event_type, payload))

    result = await kernel.run(run.run_id, signal=NeverCancelled(), lifecycle=record)

    _assert_interrupted(result, tools)
    (ended,) = [
        payload for kind, payload in events if kind == "tool_execution_completed"
    ]
    assert ended["status"] == "completed"


async def test_a_canceling_run_keeps_its_own_branch():
    run = _run_of(
        "fast",
        status="canceling",
        cancellation_cause="user_requested",
        cancellation_command_id="stop-1",
        cancellation_requested_at=NOW,
    )
    kernel, store, _tools = await _kernel(run)

    result = await kernel.run(run.run_id, signal=NeverCancelled())

    assert result.outcome == "cancellation_pending"
    assert (await store.load(run.run_id)).status == "canceling"


async def test_a_pending_termination_keeps_its_own_decision():
    run = _run_of(
        "fast",
        status="running",
        pending_termination=PendingTermination(
            status="failed", reason="model_error", cancellation_cause=None
        ),
    )
    kernel, store, _tools = await _kernel(run)

    result = await kernel.run(run.run_id, signal=NeverCancelled())

    assert result.run.status == "failed"
    assert result.run.terminal_reason == "model_error"


async def test_a_finalizing_run_completes_and_skips_an_overflow_resume():
    assistant = AssistantMessage(
        message_id="pending-final",
        content=[TextPart(text="durable answer")],
        tool_calls=[],
        finish_reason="stop",
        usage=None,
        created_at=NOW,
    )
    notice = SessionNotice(
        notice_id="context-overflow:1",
        code="context_overflow",
        content="The context was too long.",
        created_at=NOW,
    )
    base = _run_of("ultimate")
    run = base.model_copy(
        update={
            "status": "finalizing",
            "proposed_final_message_id": assistant.message_id,
            "transcript": [*base.transcript, notice, assistant],
        }
    )
    kernel, store, _tools = await _kernel(run)

    result = await kernel.run(run.run_id, signal=NeverCancelled())

    assert result.outcome == "final_answer"
    assert result.run.status == "completed"
    assert f"resumed:{notice.notice_id}" not in result.run.processed_command_ids


async def test_a_passthrough_run_is_not_guarded():
    from tests.orchestrator_harness.fake_tools import StaticFakeToolCatalog
    from tests.test_orchestrator_passthrough import (
        AGENT,
        AgentRuntime,
        agent_tool,
        answer,
        make_passthrough_run,
    )

    run = make_passthrough_run()
    runtime = AgentRuntime()
    runtime.answers[AGENT] = [answer("Works were voted in 2023.")]
    kernel = build_kernel(
        await stored(run),
        tool_runtime=runtime,
        tool_catalog=StaticFakeToolCatalog([agent_tool(AGENT, "Agent A")]),
    )

    result = await kernel.run(run.run_id, signal=NeverCancelled())

    assert result.outcome == "final_answer"
    assert result.run.status == "completed"
    assert runtime.tasks == ["hello"]


async def test_the_guard_closes_an_open_card_and_the_room_folds(monkeypatch):
    """A recovery reaches a Run waiting on a card; its end leaves no open row."""
    from tests._reply_harness import ModelLoopWorld

    world = await ModelLoopWorld.start(monkeypatch, "world_ask_card")
    run = await world.run()
    assert run.status == "awaiting_user"
    assert len(await world.pending_approval_rows()) == 1
    due = run.recovery_claim.model_copy(
        update={"next_attempt_at": datetime.now(UTC) - timedelta(seconds=1)}
    )
    world.store.runs[run.run_id] = run.model_copy(update={"recovery_claim": due})

    await world.runtime.recovery_cycle.run_once()
    await world.runtime.projection_worker.run_once()

    ended = await world.run()
    assert ended.status == "failed"
    assert ended.terminal_reason == "interrupted"
    assert await world.pending_approval_rows() == []
    snapshot = await world.snapshot()
    (turn,) = snapshot["turns"]
    assert turn["state"] == "failed"
    assert turn["active_interaction_id"] is None
