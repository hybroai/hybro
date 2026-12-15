"""A Run's parked Agent questions, and the checks its ending makes.

A stored chat Run of an earlier version still ends here, with each of its parked
calls closed first. A Step parks on its Agent's question, shows it to the owner,
and goes on from the answer.
"""

from __future__ import annotations

import pytest

from common.dto.hitl import HITLQuestionAnswer
from execution.orchestrator.a2a_runtime.errors import RecoverableCheckpointError
from execution.orchestrator.kernel import (
    KernelConflict,
    _surface_agent_questions_tool_definition,
)
from execution.orchestrator.models import (
    AssistantMessage,
    PendingTermination,
    TextPart,
    ToolAcceptance,
    ToolBatchEntry,
    ToolCallBatch,
    ToolInteractionMessage,
    ToolInteractionQuestion,
    ToolResult,
    ToolSuspension,
)
from execution.orchestrator.ports import ParkedInteractionCloseout
from tests._kernel_builder import build_kernel, stored
from tests._orchestrator_a2a_helpers import invocation as _a2a_invocation
from tests._orchestrator_helpers import NOW, NeverCancelled, make_run
from tests._reply_harness import (
    Flow,
    completed_receipt,
    question_receipt,
    question_spec,
)
from tests._rule_ask_helpers import RoomLog
from tests.orchestrator_harness.fake_tools import RecordingFakeToolRuntime
from tests.test_orchestrator_passthrough import (
    AGENT,
    AgentRuntime,
    _complete,
    make_passthrough_kernel,
    question,
)


def _chat_run():
    """A stored Run of chat's old model loop."""
    return make_run(profile_id="ultimate")


def test_surface_tool_schema_uses_singleton_and_multiple_private_presentations():
    singleton = _chat_run().model_copy(
        update={
            "tool_batches": [
                ToolCallBatch(
                    assistant_message_id="assistant-1",
                    internal_turn_id="turn-1",
                    entries=[
                        ToolBatchEntry(
                            call_id="call-1",
                            assistant_message_id="assistant-1",
                            source_index=0,
                            tool_name="agent-a",
                            state="input_required",
                            presented=True,
                            presentation_id="prs_one",
                            interaction_id="agent-alias-1",
                            interaction_fingerprint="fp-1",
                        )
                    ],
                )
            ]
        }
    )
    single_definition = _surface_agent_questions_tool_definition(singleton)
    assert single_definition.input_schema == {
        "type": "object",
        "additionalProperties": False,
        "properties": {},
    }

    second_batch = ToolCallBatch(
        assistant_message_id="assistant-2",
        internal_turn_id="turn-1",
        entries=[
            ToolBatchEntry(
                call_id="call-2",
                assistant_message_id="assistant-2",
                source_index=0,
                tool_name="agent-b",
                state="input_required",
                presented=True,
                presentation_id="prs_two",
                interaction_id="agent-alias-2",
                interaction_fingerprint="fp-2",
            )
        ],
    )
    multiple = singleton.model_copy(
        update={"tool_batches": [*singleton.tool_batches, second_batch]}
    )
    multiple_definition = _surface_agent_questions_tool_definition(multiple)
    assert multiple_definition.input_schema["required"] == ["presentation_id"]
    assert multiple_definition.input_schema["properties"]["presentation_id"][
        "enum"
    ] == ["prs_one", "prs_two"]
    serialized = str(multiple_definition.input_schema)
    assert "agent-alias" not in serialized
    assert "call-" not in serialized


class InteractionRuntime(RecordingFakeToolRuntime):
    """Fake runtime that closes parked questions and answers replies to them."""

    def __init__(self) -> None:
        super().__init__()
        self.model_replies: dict[str, ToolResult | ToolSuspension] = {}
        self.model_reply_calls: list[tuple[str, str, str | None]] = []
        self.published: list[tuple[str, str]] = []
        self.abandoned: list[tuple[str, str]] = []
        self.parked_calls: dict[str, tuple[str, str]] = {}
        self.closeout_winners: dict[str, ParkedInteractionCloseout] = {}

    async def dispatch_model_reply(
        self,
        invocation,
        *,
        parent_call_record_id: str,
        interaction_fingerprint: str | None,
        signal,
    ):
        self.model_reply_calls.append(
            (invocation.invocation_id, parent_call_record_id, interaction_fingerprint)
        )
        outcome = self.model_replies.get(invocation.invocation_id)
        if outcome is not None:
            return outcome
        return await super().dispatch_model_reply(
            invocation,
            parent_call_record_id=parent_call_record_id,
            interaction_fingerprint=interaction_fingerprint,
            signal=signal,
        )

    async def publish_parked_interaction(
        self, *, call_record_id: str, interaction_id: str
    ) -> None:
        self.published.append((call_record_id, interaction_id))

    async def abandon_parked_interaction(
        self, *, call_record_id: str, interaction_id: str
    ) -> ParkedInteractionCloseout:
        self.abandoned.append((call_record_id, interaction_id))
        winner = self.closeout_winners.get(call_record_id)
        if winner is not None:
            return winner
        call_id, tool_name = self.parked_calls.get(
            call_record_id,
            (call_record_id.replace("parent", "call", 1), "fake_agent_pause"),
        )
        return ParkedInteractionCloseout(
            result=ToolResult(
                call_id=call_id,
                tool_name=tool_name,
                status="canceled",
                content=[],
                artifact_refs=[],
                error_code="canceled",
            ),
            local_cancellation_won=True,
        )


@pytest.mark.asyncio
async def test_successful_finalization_closes_historical_owner_before_final_fold():
    from delivery.snapshot import RoomEventFold
    from execution.orchestrator.lifecycle import SessionEvent
    from execution.orchestrator.public_projection import PublicProjectionTranslator

    base = _chat_run()
    final = AssistantMessage(
        message_id="assistant-final",
        content=[TextPart(text="done")],
        tool_calls=[],
        finish_reason="stop",
        usage=None,
        created_at=NOW,
    )
    batches = []
    runtime = InteractionRuntime()
    for owner, suffix in (("turn-historical", "historical"), ("turn-final", "final")):
        call_id = f"call-{suffix}"
        assistant_id = f"assistant-{suffix}-tools"
        invocation = _a2a_invocation(run_id=base.run_id, call_id=call_id).model_copy(
            update={
                "assistant_message_id": assistant_id,
                "causation_id": assistant_id,
            }
        )
        acceptance = ToolAcceptance(
            acceptance_id=f"accept-{suffix}",
            invocation_id=call_id,
            idempotency_key=invocation.idempotency_key,
            accepted_at=NOW,
        )
        call_record_id = f"parent-{suffix}"
        runtime.parked_calls[call_record_id] = (call_id, "fake_agent_pause")
        batches.append(
            ToolCallBatch(
                assistant_message_id=assistant_id,
                internal_turn_id=owner,
                entries=[
                    ToolBatchEntry(
                        call_id=call_id,
                        assistant_message_id=assistant_id,
                        source_index=0,
                        tool_name="fake_agent_pause",
                        state="input_required",
                        invocation=invocation,
                        acceptance=acceptance,
                        presented=True,
                        suspended_call_record_id=call_record_id,
                        interaction_id=f"interaction-{suffix}",
                        interaction_fingerprint=f"fp-{suffix}",
                        opaque_public_call_id=(
                            "inv_final000" if suffix == "final" else "inv_historical"
                        ),
                    )
                ],
            )
        )
    run = base.model_copy(
        update={
            "status": "finalizing",
            "transcript": [*base.transcript, final],
            "tool_batches": batches,
            "proposed_final_message_id": final.message_id,
            "active_internal_turn_id": "turn-final",
            "active_assistant_message_id": final.message_id,
            "active_attempt": 1,
            "active_public_text": "done",
            "greatest_public_text_offset": 4,
        }
    )
    store = await stored(run)
    kernel = build_kernel(store, tool_runtime=runtime)
    events: list[tuple[str, dict[str, object]]] = []

    async def lifecycle(event_type, _run, payload):
        events.append((event_type, payload))

    result = await kernel.run(run.run_id, signal=NeverCancelled(), lifecycle=lifecycle)

    assert result.outcome == "final_answer"
    turn_ends = [payload for kind, payload in events if kind == "turn_completed"]
    assert [payload["internal_turn_id"] for payload in turn_ends] == [
        "turn-historical",
        "turn-final",
    ]
    assert turn_ends[0]["message_id"] == "assistant-historical-tools"
    assert turn_ends[0]["tool_call_ids"] == ["inv_historical"]
    assert turn_ends[1]["message_id"] == final.message_id
    assert turn_ends[1]["tool_call_ids"] == ["inv_final000"]
    historical_end_position = next(
        index
        for index, (kind, payload) in enumerate(events)
        if kind == "turn_completed" and payload["internal_turn_id"] == "turn-historical"
    )
    final_message_position = next(
        index
        for index, (kind, payload) in enumerate(events)
        if kind == "message_completed" and payload.get("disposition") == "final"
    )
    assert historical_end_position < final_message_position

    fold = RoomEventFold()
    fold.turns[run.run_id] = {
        "run_id": run.run_id,
        "client_request_id": run.client_request_id,
        "user_message_id": run.request.user_message_id,
        "state": "running",
        "started_at": NOW.isoformat(),
        "settled_at": None,
        "duration_ms": None,
        "terminal_code": None,
        "terminal_summary": None,
        "internal_turns": [
            {
                "internal_turn_id": "turn-historical",
                "attempt": 1,
                "message_ids": ["assistant-historical-tools"],
                "tool_call_ids": ["inv_historical"],
                "status": "active",
            },
            {
                "internal_turn_id": "turn-final",
                "attempt": 1,
                "message_ids": [final.message_id],
                "tool_call_ids": ["inv_final000"],
                "status": "active",
            },
        ],
        "activity": [
            {
                "kind": "tool",
                "tool_call_id": "inv_historical",
                "internal_turn_id": "turn-historical",
                "status": "running",
                "execution_kind": "tool",
            },
            {
                "kind": "tool",
                "tool_call_id": "inv_final000",
                "internal_turn_id": "turn-final",
                "status": "running",
                "execution_kind": "tool",
            },
        ],
        "current_assistant": {
            "message_id": final.message_id,
            "internal_turn_id": "turn-final",
            "text": "done",
            "status": "streaming",
            "content_index": 0,
            "next_delta_index": 1,
            "end_offset": 4,
            "order": 1,
        },
        "final_answer": None,
        "final_committed": False,
        "hitl_interactions": [],
        "active_interaction_id": None,
        "agent_call_message_ids": [],
    }
    translator = PublicProjectionTranslator()
    room_sequence = 0
    closeout_started = False
    for sequence, (event_type, payload) in enumerate(events, start=1):
        if event_type == "tool_execution_completed":
            closeout_started = True
        if not closeout_started:
            continue
        projected = translator.translate(
            SessionEvent(
                event_type=event_type,
                session_id=run.session_id,
                run_id=run.run_id,
                causation_id=run.request.user_message_id,
                sequence=sequence,
                timestamp=NOW,
                payload=payload,
                conversation_id=run.conversation_id,
                user_message_id=run.request.user_message_id,
                client_request_id=run.client_request_id,
            ),
            catalog=run.tool_catalog,
        )
        if projected is None:
            continue
        room_sequence += 1
        record = {
            "room_id": run.conversation_id,
            "room_seq": room_sequence,
            "kind": "run_event",
            "ts": NOW.isoformat(),
            "payload_public": {
                "event_id": projected.event_id,
                "run_id": projected.run_id,
                "seq": projected.seq,
                "type": projected.kind,
                "payload": projected.payload,
                "correlation_id": projected.client_request_id,
            },
        }
        assert fold.apply(record), projected.payload
    folded = fold.state(room_seq=room_sequence)["turns"][0]
    assert [turn["status"] for turn in folded["internal_turns"]] == [
        "completed",
        "completed",
    ]
    assert folded["final_answer"]["message_id"] == final.message_id


@pytest.mark.asyncio
async def test_termination_abandons_parked_interaction():
    from execution.orchestrator.models import ToolBatchEntry, ToolCallBatch

    run = _chat_run()
    run = run.model_copy(
        update={
            "active_internal_turn_id": "turn-1",
            "tool_batches": [
                ToolCallBatch(
                    assistant_message_id="assistant-1",
                    internal_turn_id="turn-1",
                    entries=[
                        ToolBatchEntry(
                            call_id="call-1",
                            assistant_message_id="assistant-1",
                            source_index=0,
                            tool_name="fake_agent_pause",
                            state="input_required",  # type: ignore[arg-type]
                            presented=True,
                            suspended_call_record_id="parent-1",
                            interaction_id="interaction-1",
                            interaction_fingerprint="fp-1",
                            opaque_public_call_id="inv_call-1",
                        ),
                    ],
                ),
            ],
        }
    )
    runtime = InteractionRuntime()
    store = await stored(run)
    kernel = build_kernel(store, tool_runtime=runtime)

    result = await kernel.terminalize(
        next(iter(store.runs)),
        status="failed",
        reason="test termination",
    )

    assert result.outcome == "failed"
    assert runtime.abandoned == [("parent-1", "interaction-1")]
    parked = [
        entry
        for batch in result.run.tool_batches
        for entry in batch.entries
        if entry.call_id == "call-1"
    ][0]
    assert parked.state == "terminal"
    assert parked.buffered_terminal_result is not None
    assert parked.buffered_terminal_result.error_code == "interaction_abandoned"


@pytest.mark.asyncio
async def test_terminal_preflight_rejects_orphan_active_turn_without_effects():
    from execution.orchestrator.models import ToolBatchEntry, ToolCallBatch

    run = _chat_run().model_copy(
        update={
            "active_internal_turn_id": "turn-orphan",
            "active_assistant_message_id": None,
            "tool_batches": [
                ToolCallBatch(
                    assistant_message_id="assistant-historical",
                    internal_turn_id="turn-historical",
                    entries=[
                        ToolBatchEntry(
                            call_id="call-historical",
                            assistant_message_id="assistant-historical",
                            source_index=0,
                            tool_name="fake_agent_pause",
                            state="input_required",
                            presented=True,
                            suspended_call_record_id="parent-historical",
                            interaction_id="interaction-historical",
                            interaction_fingerprint="fp-historical",
                            opaque_public_call_id="inv-historical",
                        )
                    ],
                )
            ],
        }
    )
    runtime = InteractionRuntime()
    store = await stored(run)
    kernel = build_kernel(store, tool_runtime=runtime)
    before = await store.load(run.run_id)
    events = []

    async def lifecycle(event_type, _run, payload):
        events.append((event_type, payload))

    with pytest.raises(
        KernelConflict, match="canonical active turn has no durable assistant message"
    ):
        await kernel.terminalize(
            run.run_id,
            status="failed",
            reason="legacy recovery",
            lifecycle=lifecycle,
        )

    assert await store.load(run.run_id) == before
    assert runtime.abandoned == []
    assert events == []


@pytest.mark.asyncio
async def test_terminal_abandonment_failure_is_mutation_free_and_retries_exactly():
    from execution.orchestrator.models import ToolBatchEntry, ToolCallBatch

    class FailsOnceRuntime(InteractionRuntime):
        def __init__(self):
            super().__init__()
            self.failures_remaining = 1

        async def abandon_parked_interaction(self, **kwargs):
            if self.failures_remaining:
                self.failures_remaining -= 1
                raise RecoverableCheckpointError("HITL store unavailable")
            return await super().abandon_parked_interaction(**kwargs)

    run = _chat_run().model_copy(
        update={
            "active_internal_turn_id": "turn-1",
            "tool_batches": [
                ToolCallBatch(
                    assistant_message_id="assistant-1",
                    internal_turn_id="turn-1",
                    entries=[
                        ToolBatchEntry(
                            call_id="call-1",
                            assistant_message_id="assistant-1",
                            source_index=0,
                            tool_name="fake_agent_pause",
                            state="input_required",
                            presented=True,
                            suspended_call_record_id="parent-1",
                            interaction_id="interaction-1",
                            interaction_fingerprint="fp-1",
                            opaque_public_call_id="inv-call-1",
                        )
                    ],
                )
            ],
        }
    )
    runtime = FailsOnceRuntime()
    store = await stored(run)
    kernel = build_kernel(store, tool_runtime=runtime)
    before = await store.load(run.run_id)
    events = []

    async def lifecycle(event_type, _run, payload):
        events.append((event_type, payload))

    with pytest.raises(RecoverableCheckpointError, match="HITL store unavailable"):
        await kernel.terminalize(
            run.run_id,
            status="failed",
            reason="legacy recovery",
            lifecycle=lifecycle,
        )

    assert await store.load(run.run_id) == before
    assert runtime.abandoned == []
    assert events == []

    result = await kernel.terminalize(
        run.run_id,
        status="failed",
        reason="legacy recovery",
        lifecycle=lifecycle,
    )
    assert result.outcome == "failed"
    assert runtime.abandoned == [("parent-1", "interaction-1")]


async def _terminal_public_tool_replay_fixture(status):
    from execution.orchestrator.lifecycle import SessionEvent
    from execution.orchestrator.models import ToolAcceptance
    from execution.orchestrator.public_projection import PublicProjectionTranslator

    base = _chat_run()
    invocation = _a2a_invocation(run_id=base.run_id, call_id="call-private")
    acceptance = ToolAcceptance(
        acceptance_id="accepted-private",
        invocation_id=invocation.invocation_id,
        idempotency_key=invocation.idempotency_key,
        accepted_at=NOW,
    )
    result = ToolResult(
        call_id="call-private",
        tool_name="fake_agent_pause",
        status=status,
        content=[],
        artifact_refs=[],
        error_code=None if status == "completed" else "terminal",
        error_message=None,
    )
    entry = ToolBatchEntry(
        call_id="call-private",
        assistant_message_id="assistant-public-owner",
        source_index=0,
        tool_name="fake_agent_pause",
        state="terminal",
        invocation=invocation,
        acceptance=acceptance,
        opaque_public_call_id="inv-public",
        buffered_terminal_result=result,
    )
    run = base.model_copy(
        update={
            "status": "running",
            "active_internal_turn_id": None,
            "active_assistant_message_id": None,
            "tool_batches": [
                ToolCallBatch(
                    assistant_message_id="assistant-public-owner",
                    internal_turn_id="turn-public-owner",
                    entries=[entry],
                )
            ],
        }
    )
    runtime = InteractionRuntime()
    store = await stored(run)
    kernel = build_kernel(store, tool_runtime=runtime)
    projected = PublicProjectionTranslator().translate(
        SessionEvent(
            event_type="tool_execution_completed",
            session_id=run.session_id,
            run_id=run.run_id,
            causation_id=run.request.user_message_id,
            sequence=1,
            timestamp=NOW,
            payload={
                "public_event_id": "public-existing-tool-end",
                "call_id": entry.call_id,
                "public_call_id": entry.opaque_public_call_id,
                "internal_turn_id": "turn-public-owner",
                "status": status,
                "result_status": status,
                "tool_name": entry.tool_name,
                "agent_label": kernel._tool_label(run, entry.tool_name),
                "duration_ms": 0,
                "result_text": "",
            },
            conversation_id=run.conversation_id,
            user_message_id=run.request.user_message_id,
            client_request_id=run.client_request_id,
        ),
        catalog=run.tool_catalog,
    )
    assert projected is not None
    record = {
        "payload_public": {
            "run_id": run.run_id,
            "type": "tool_execution_end",
            "payload": dict(projected.payload),
        }
    }
    return kernel, store, runtime, run, record


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("completed", ("completed", False, None)),
        ("canceled", ("canceled", False, None)),
        ("failed", ("failed", True, "execution")),
        ("rejected", ("failed", True, "rejected")),
        ("expired", ("failed", True, "expired")),
    ],
)
async def test_terminal_preflight_reconciles_exact_public_outcome_for_all_statuses(
    status, expected
):
    kernel, store, runtime, run, record = await _terminal_public_tool_replay_fixture(
        status
    )
    payload = record["payload_public"]["payload"]
    expected_outcome, expected_is_error, expected_failure = expected
    assert payload["outcome"] == expected_outcome
    assert payload["is_error"] is expected_is_error
    if expected_failure is None:
        assert "failure_reason" not in payload
        # Existing room-event translators may serialize an absent optional
        # failure as JSON null. It is semantically equivalent to omission.
        payload["failure_reason"] = None
    else:
        assert payload["failure_reason"] == expected_failure

    async def canonical_event_reader(_conversation_id, _run_id):
        return [record]

    emissions = []

    async def lifecycle(event_type, _run, event_payload):
        emissions.append((event_type, event_payload))

    kernel.canonical_event_reader = canonical_event_reader
    terminal = await kernel.terminalize(
        run.run_id,
        status="failed",
        reason="legacy recovery",
        lifecycle=lifecycle,
    )

    assert terminal.outcome == "failed"
    assert terminal.run.tool_batches[0].entries[0].public_terminal_emitted is True
    assert runtime.abandoned == []
    assert not any(
        event_type == "tool_execution_completed"
        and event_payload.get("public_call_id") == "inv-public"
        for event_type, event_payload in emissions
    )
    assert await store.load(run.run_id) == terminal.run


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("private_status", "mutation"),
    [
        ("failed", {"outcome": "completed"}),
        ("failed", {"outcome": 1}),
        ("failed", {"__delete__": "outcome"}),
        ("failed", {"is_error": False}),
        ("failed", {"is_error": 1}),
        ("failed", {"__delete__": "is_error"}),
        ("failed", {"failure_reason": "expired"}),
        ("failed", {"failure_reason": None}),
        ("failed", {"__delete__": "failure_reason"}),
        ("completed", {"failure_reason": "execution"}),
        ("failed", {"internal_turn_id": None}),
        ("failed", {"internal_turn_id": 1}),
        ("failed", {"internal_turn_id": "turn-unknown"}),
        ("failed", {"tool_call_id": None}),
        ("failed", {"tool_call_id": 1}),
        ("failed", {"__malformed_payload__": True}),
        ("failed", {"tool_name": "Wrong public label"}),
        ("failed", {"tool_name": 1}),
    ],
)
async def test_terminal_preflight_rejects_malformed_public_tool_end_before_effects(
    private_status, mutation
):
    kernel, store, runtime, run, record = await _terminal_public_tool_replay_fixture(
        private_status
    )
    delete_key = mutation.get("__delete__")
    if mutation.get("__malformed_payload__"):
        record["payload_public"]["payload"] = None
    elif delete_key is None:
        record["payload_public"]["payload"].update(mutation)
    else:
        record["payload_public"]["payload"].pop(delete_key)

    async def canonical_event_reader(_conversation_id, _run_id):
        return [record]

    kernel.canonical_event_reader = canonical_event_reader
    before = await store.load(run.run_id)
    emissions = []

    async def lifecycle(event_type, _run, payload):
        emissions.append((event_type, payload))

    with pytest.raises(KernelConflict):
        await kernel.terminalize(
            run.run_id,
            status="failed",
            reason="legacy recovery",
            lifecycle=lifecycle,
        )

    assert await store.load(run.run_id) == before
    assert runtime.abandoned == []
    assert emissions == []


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", ["unknown", "misowned", "duplicate"])
async def test_terminal_preflight_rejects_contradictory_public_tool_end_before_effects(
    conflict,
):
    from execution.orchestrator.lifecycle import SessionEvent
    from execution.orchestrator.models import ToolAcceptance
    from execution.orchestrator.public_projection import PublicProjectionTranslator

    base = _chat_run()
    invocation = _a2a_invocation(run_id=base.run_id, call_id="call-private")
    acceptance = ToolAcceptance(
        acceptance_id="accepted-private",
        invocation_id=invocation.invocation_id,
        idempotency_key=invocation.idempotency_key,
        accepted_at=NOW,
    )
    result = ToolResult(
        call_id="call-private",
        tool_name="fake_agent_pause",
        status="failed",
        content=[],
        artifact_refs=[],
        error_code="run_failed",
        error_message=None,
    )
    entry = ToolBatchEntry(
        call_id="call-private",
        assistant_message_id="assistant-public-owner",
        source_index=0,
        tool_name="fake_agent_pause",
        state="terminal" if conflict == "duplicate" else "input_required",
        invocation=invocation,
        acceptance=acceptance,
        presented=True,
        suspended_call_record_id="parent-private",
        interaction_id="interaction-private",
        interaction_fingerprint="fp-private",
        opaque_public_call_id="inv-public",
        buffered_terminal_result=result if conflict == "duplicate" else None,
    )
    run = base.model_copy(
        update={
            "status": "running",
            "active_internal_turn_id": None,
            "active_assistant_message_id": None,
            "tool_batches": [
                ToolCallBatch(
                    assistant_message_id="assistant-public-owner",
                    internal_turn_id="turn-public-owner",
                    entries=[entry],
                )
            ],
        }
    )
    runtime = InteractionRuntime()
    store = await stored(run)
    kernel = build_kernel(store, tool_runtime=runtime)
    translator = PublicProjectionTranslator()
    projected = translator.translate(
        SessionEvent(
            event_type="tool_execution_completed",
            session_id=run.session_id,
            run_id=run.run_id,
            causation_id=run.request.user_message_id,
            sequence=1,
            timestamp=NOW,
            payload={
                "public_event_id": "public-existing-tool-end",
                "call_id": "call-private",
                "public_call_id": "inv-public",
                "internal_turn_id": "turn-public-owner",
                "status": "failed",
                "result_status": "failed",
                "tool_name": "fake_agent_pause",
                "agent_label": kernel._tool_label(run, "fake_agent_pause"),
                "duration_ms": 0,
                "result_text": "",
            },
            conversation_id=run.conversation_id,
            user_message_id=run.request.user_message_id,
            client_request_id=run.client_request_id,
        ),
        catalog=run.tool_catalog,
    )
    assert projected is not None
    public_payload = dict(projected.payload)
    assert "call_id" not in public_payload
    if conflict == "unknown":
        public_payload["tool_call_id"] = "inv-unknown"
    elif conflict == "misowned":
        public_payload["internal_turn_id"] = "turn-wrong-owner"
    record = {
        "payload_public": {
            "run_id": run.run_id,
            "type": "tool_execution_end",
            "payload": public_payload,
        }
    }
    canonical_records = [record, record] if conflict == "duplicate" else [record]

    async def canonical_event_reader(_conversation_id, _run_id):
        return canonical_records

    kernel.canonical_event_reader = canonical_event_reader
    before = await store.load(run.run_id)
    emissions = []

    async def lifecycle(event_type, _run, payload):
        emissions.append((event_type, payload))

    with pytest.raises(KernelConflict):
        await kernel.terminalize(
            run.run_id,
            status="failed",
            reason="legacy recovery",
            lifecycle=lifecycle,
        )

    assert await store.load(run.run_id) == before
    assert runtime.abandoned == []
    assert emissions == []


@pytest.mark.asyncio
async def test_termination_closes_each_historical_turn_under_its_own_owner():
    from execution.orchestrator.models import ToolAcceptance

    base = _chat_run()
    batches = []
    for index in (1, 2):
        invocation = _a2a_invocation(
            run_id=base.run_id, call_id=f"call-{index}"
        ).model_copy(
            update={
                "assistant_message_id": f"assistant-{index}",
                "causation_id": f"assistant-{index}",
            }
        )
        acceptance = ToolAcceptance(
            acceptance_id=f"accepted-{index}",
            invocation_id=invocation.invocation_id,
            idempotency_key=invocation.idempotency_key,
            accepted_at=NOW,
        )
        batches.append(
            ToolCallBatch(
                assistant_message_id=f"assistant-{index}",
                internal_turn_id=f"turn-{index}",
                entries=[
                    ToolBatchEntry(
                        call_id=f"call-{index}",
                        assistant_message_id=f"assistant-{index}",
                        source_index=0,
                        tool_name="fake_agent_pause",
                        state="input_required",
                        invocation=invocation,
                        acceptance=acceptance,
                        presented=True,
                        suspended_call_record_id=f"parent-{index}",
                        interaction_id=f"interaction-{index}",
                        interaction_fingerprint=f"fp-{index}",
                        opaque_public_call_id=f"inv-{index}",
                    )
                ],
            )
        )
    run = base.model_copy(
        update={
            "status": "running",
            "active_internal_turn_id": None,
            "active_assistant_message_id": None,
            "tool_batches": batches,
        }
    )
    runtime = InteractionRuntime()
    store = await stored(run)
    kernel = build_kernel(store, tool_runtime=runtime)
    events = []

    async def lifecycle(event_type, _run, payload):
        events.append((event_type, payload))

    terminal = await kernel.terminalize(
        run.run_id,
        status="failed",
        reason="legacy recovery",
        lifecycle=lifecycle,
    )

    assert terminal.outcome == "failed"
    assert runtime.abandoned == [
        ("parent-1", "interaction-1"),
        ("parent-2", "interaction-2"),
    ]
    ends = [payload for kind, payload in events if kind == "tool_execution_completed"]
    assert [(item["call_id"], item["internal_turn_id"]) for item in ends] == [
        ("call-1", "turn-1"),
        ("call-2", "turn-2"),
    ]
    turn_ends = [payload for kind, payload in events if kind == "turn_completed"]
    assert [item["internal_turn_id"] for item in turn_ends] == ["turn-1", "turn-2"]
    assert [item["message_id"] for item in turn_ends] == [
        "assistant-1",
        "assistant-2",
    ]
    assert [item["tool_call_ids"] for item in turn_ends] == [["inv-1"], ["inv-2"]]


@pytest.mark.asyncio
async def test_terminal_recovery_rejects_incomplete_child_of_closed_legacy_turn():
    from execution.orchestrator.models import ToolAcceptance

    base = _chat_run()
    invocation = _a2a_invocation(run_id=base.run_id, call_id="call-legacy")
    acceptance = ToolAcceptance(
        acceptance_id="accepted-legacy",
        invocation_id=invocation.invocation_id,
        idempotency_key=invocation.idempotency_key,
        accepted_at=NOW,
    )
    run = base.model_copy(
        update={
            "status": "running",
            "active_internal_turn_id": None,
            "active_assistant_message_id": None,
            "tool_batches": [
                ToolCallBatch(
                    assistant_message_id="assistant-legacy",
                    internal_turn_id="turn-legacy",
                    entries=[
                        ToolBatchEntry(
                            call_id="call-legacy",
                            assistant_message_id="assistant-legacy",
                            source_index=0,
                            tool_name="fake_agent_pause",
                            state="input_required",
                            invocation=invocation,
                            acceptance=acceptance,
                            presented=True,
                            suspended_call_record_id="parent-legacy",
                            interaction_id="interaction-legacy",
                            interaction_fingerprint="fp-legacy",
                            opaque_public_call_id="inv-legacy",
                        )
                    ],
                )
            ],
        }
    )

    async def canonical_event_reader(_conversation_id, _run_id):
        return [
            {
                "room_seq": 9,
                "payload_public": {
                    "run_id": run.run_id,
                    "type": "turn_end",
                    "payload": {
                        "internal_turn_id": "turn-legacy",
                        "message_id": "assistant-legacy",
                        "tool_call_ids": ["inv-legacy"],
                        "status": "error",
                    },
                },
            }
        ]

    runtime = InteractionRuntime()
    store = await stored(run)
    kernel = build_kernel(store, tool_runtime=runtime)
    kernel.canonical_event_reader = canonical_event_reader

    with pytest.raises(
        KernelConflict,
        match="canonical closed turn retains an incomplete Tool child",
    ):
        await kernel.terminalize(
            run.run_id,
            status="failed",
            reason="legacy recovery",
        )

    assert runtime.abandoned == []


@pytest.mark.asyncio
async def test_ensure_tool_batch_reconstructs_mixed_presented_batch():
    from execution.orchestrator.models import AssistantMessage, ToolCall

    run = _chat_run()
    assistant = AssistantMessage(
        message_id="assistant-mixed",
        content=[],
        tool_calls=[
            ToolCall(
                call_id="call-presented",
                tool_name="fake_agent_pause",
                arguments={"status": "input_required"},
            ),
            ToolCall(
                call_id="call-pending",
                tool_name="fake_agent_echo",
                arguments={"value": "ok"},
            ),
        ],
        finish_reason="tool_calls",
        usage=None,
        created_at=NOW,
    )
    interaction_message = ToolInteractionMessage(
        message_id="interaction:call-presented:fp-1",
        call_id="call-presented",
        tool_name="fake_agent_pause",
        interaction_id="interaction-1",
        interaction_fingerprint="fp-1",
        questions=[
            ToolInteractionQuestion(
                question_id="q1", prompt="Which?", answer_kind="text"
            )
        ],
        artifact_refs=[],
        agent_label="Fake Pausing Agent",
        created_at=NOW,
    )
    run = run.model_copy(
        update={
            "transcript": [*run.transcript, assistant, interaction_message],
            "active_internal_turn_id": "turn-1",
        }
    )
    store = await stored(run)
    kernel = build_kernel(store)

    loaded = await store.load(next(iter(store.runs)))
    assert loaded is not None
    recovered = await kernel._ensure_tool_batch(loaded, assistant)
    # Reconstruction succeeds for a batch whose presented call is already
    # surfaced (ToolInteractionMessage) and whose other call is still unresolved.
    assert any(
        batch.assistant_message_id == assistant.message_id
        for batch in recovered.tool_batches
    )


@pytest.mark.asyncio
async def test_restart_mid_join_redispatch_is_idempotent():
    """A join entry checkpointed before dispatch re-dispatches on re-entry.

    The join invocation is durable without an acceptance (join dispatch never
    goes through ToolRuntime.accept). Re-entering ``_execute_tool_batch`` after
    a restart must not raise ``KernelConflict`` and must re-dispatch the SAME
    invocation through ``dispatch_model_reply``.
    """
    from execution.orchestrator.models import (
        AssistantMessage,
        ToolBatchEntry,
        ToolCall,
        ToolCallBatch,
    )

    runtime = InteractionRuntime()
    runtime.model_replies["call-2"] = ToolResult(
        call_id="call-2",
        tool_name="fake_agent_pause",
        status="completed",
        content=[TextPart(text="done")],
        artifact_refs=[],
    )

    run = _chat_run()
    assistant = AssistantMessage(
        message_id="assistant-join",
        content=[],
        tool_calls=[
            ToolCall(
                call_id="call-1",
                tool_name="fake_agent_pause",
                arguments={"status": "input_required"},
            ),
            ToolCall(
                call_id="call-2",
                tool_name="fake_agent_pause",
                arguments={"status": "input_required"},
            ),
        ],
        finish_reason="tool_calls",
        usage=None,
        created_at=NOW,
    )
    interaction_message = ToolInteractionMessage(
        message_id="interaction:call-1:fp-1",
        call_id="call-1",
        tool_name="fake_agent_pause",
        interaction_id="interaction-1",
        interaction_fingerprint="fp-1",
        questions=[
            ToolInteractionQuestion(
                question_id="q1", prompt="Which cloud provider?", answer_kind="text"
            )
        ],
        artifact_refs=[],
        agent_label="Fake Pausing Agent",
        created_at=NOW,
    )
    join_invocation = _a2a_invocation(run_id=run.run_id, call_id="call-2")
    run = run.model_copy(
        update={
            "transcript": [*run.transcript, assistant, interaction_message],
            "active_internal_turn_id": "turn-1",
            "tool_batches": [
                ToolCallBatch(
                    assistant_message_id="assistant-join",
                    internal_turn_id="turn-1",
                    entries=[
                        ToolBatchEntry(
                            call_id="call-1",
                            assistant_message_id="assistant-join",
                            source_index=0,
                            tool_name="fake_agent_pause",
                            state="input_required",  # type: ignore[arg-type]
                            presented=True,
                            suspended_call_record_id="parent-1",
                            interaction_id="interaction-1",
                            interaction_fingerprint="fp-1",
                            opaque_public_call_id="inv_call-1",
                        ),
                        ToolBatchEntry(
                            call_id="call-2",
                            assistant_message_id="assistant-join",
                            source_index=1,
                            tool_name="fake_agent_pause",
                            state="accepted",  # type: ignore[arg-type]
                            invocation=join_invocation,
                            acceptance=None,
                            opaque_public_call_id="inv_call-2",
                        ),
                    ],
                ),
            ],
        }
    )
    store = await stored(run)
    kernel = build_kernel(store, tool_runtime=runtime)
    loaded = await store.load(run.run_id)
    assert loaded is not None

    result = await kernel._execute_tool_batch(
        loaded, assistant, signal=NeverCancelled(), lifecycle=None
    )

    # No KernelConflict; the join re-dispatches the same invocation.
    assert runtime.model_reply_calls == [("call-2", "parent-1", None)]
    assert result is None
    recovered = await store.load(run.run_id)
    assert recovered is not None
    batch = next(
        b for b in recovered.tool_batches if b.assistant_message_id == "assistant-join"
    )
    by_call = {entry.call_id: entry for entry in batch.entries}
    assert by_call["call-1"].state == "terminal"
    assert by_call["call-2"].state == "terminal"
    assert by_call["call-2"].buffered_terminal_result is not None
    assert by_call["call-2"].buffered_terminal_result.status == "completed"

    # The surface tool did not publish the unknown target; the later no-tool
    # answer closes the real parked parent without exposing it.


# -- A chat Run stored by an earlier version --------------------------------------


def _parked_calls(run, count: int) -> list[ToolBatchEntry]:
    """Calls of one model message, each parked on a question of its Agent."""
    entries = []
    for number in range(1, count + 1):
        invocation = _a2a_invocation(run_id=run.run_id, call_id=f"call-{number}")
        entries.append(
            ToolBatchEntry(
                call_id=f"call-{number}",
                assistant_message_id="assistant-tools",
                source_index=number - 1,
                tool_name="fake_agent_pause",
                state="input_required",
                invocation=invocation,
                acceptance=ToolAcceptance(
                    acceptance_id=f"accepted-{number}",
                    invocation_id=invocation.invocation_id,
                    idempotency_key=invocation.idempotency_key,
                    accepted_at=NOW,
                ),
                presented=True,
                suspended_call_record_id=f"parent-{number}",
                interaction_id=f"interaction-{number}",
                interaction_fingerprint=f"fp-{number}",
                opaque_public_call_id=f"inv_public_{number}",
            )
        )
    return entries


async def _chat_kernel(run, runtime):
    """A kernel on the stored ``run``, and a Room that shows its open turn."""
    (batch,) = run.tool_batches
    turn = {"internal_turn_id": "turn-1"}
    room = RoomLog()
    await room.lifecycle("run_started", run, {"mode": run.profile.profile_id})
    await room.lifecycle("turn_started", run, {**turn, "attempt": 1})
    message = {**turn, "message_id": "assistant-tools"}
    await room.lifecycle("message_started", run, message)
    await room.lifecycle(
        "message_completed",
        run,
        {**message, "stop_reason": "tool_use", "disposition": "commentary", "text": ""},
    )
    for entry in batch.entries:
        if entry.opaque_public_call_id is not None:
            await room.lifecycle(
                "tool_execution_started",
                run,
                {
                    **turn,
                    "call_id": entry.call_id,
                    "public_call_id": entry.opaque_public_call_id,
                    "tool_name": entry.tool_name,
                    "agent_label": None,
                    "arguments": {},
                },
            )
    if run.active_assistant_message_id == "assistant-final":
        final = {**turn, "message_id": "assistant-final"}
        await room.lifecycle("message_started", run, final)
    room.emitted.clear()
    store = await stored(run)
    kernel = build_kernel(store, tool_runtime=runtime)
    kernel.canonical_event_reader = room.read
    return kernel, store, room


async def _with_a_final_answer(runtime, *, parked: int = 1):
    """A chat Run whose final answer was stored, with ``parked`` calls open."""
    run = _chat_run()
    final = AssistantMessage(
        message_id="assistant-final",
        content=[TextPart(text="done")],
        tool_calls=[],
        finish_reason="stop",
        usage=None,
        created_at=NOW,
    )
    run = run.model_copy(
        update={
            "status": "finalizing",
            "transcript": [*run.transcript, final],
            "proposed_final_message_id": final.message_id,
            "active_internal_turn_id": "turn-1",
            "active_assistant_message_id": final.message_id,
            "active_attempt": 1,
            "active_public_text": "",
            "tool_batches": [
                ToolCallBatch(
                    assistant_message_id="assistant-tools",
                    internal_turn_id="turn-1",
                    entries=_parked_calls(run, parked),
                )
            ],
        }
    )
    kernel, store, room = await _chat_kernel(run, runtime)

    async def drive():
        return await kernel.run(
            run.run_id, signal=NeverCancelled(), lifecycle=room.lifecycle
        )

    return store, room, run.run_id, drive


def _positions(emitted, event_type, **fields) -> list[int]:
    return [
        index
        for index, (kind, payload) in enumerate(emitted)
        if kind == event_type
        and all(payload.get(key) == value for key, value in fields.items())
    ]


@pytest.mark.parametrize("parked", [1, 2])
async def test_a_stored_answer_closes_its_parked_calls_before_it_is_published(parked):
    runtime = InteractionRuntime()
    _store, room, _run_id, drive = await _with_a_final_answer(runtime, parked=parked)

    result = await drive()

    assert result.outcome == "final_answer"
    assert result.run.status == "completed"
    assert runtime.published == []
    assert runtime.abandoned == [
        (f"parent-{n}", f"interaction-{n}") for n in range(1, parked + 1)
    ]
    entries = result.run.tool_batches[0].entries
    for entry in entries:
        assert entry.state == "terminal"
        assert entry.result_flushed
        assert entry.public_terminal_emitted
        assert entry.buffered_terminal_result.error_code == "interaction_abandoned"
    ends = _positions(room.emitted, "tool_execution_completed")
    (answer_at,) = _positions(room.emitted, "message_completed", disposition="final")
    (turn_at,) = _positions(room.emitted, "turn_completed")
    assert len(ends) == parked
    assert max(ends) < answer_at < turn_at
    public_ids = [entry.opaque_public_call_id for entry in entries]
    assert room.emitted[turn_at][1]["tool_call_ids"] == public_ids
    assert not {"hitl_request", "run_waiting_input"} & set(await room.public_types())
    await room.settle(result.run)
    turn = await room.snapshot_turn(result.run)
    assert turn["state"] == "completed"
    assert turn["internal_turns"][0]["tool_call_ids"] == public_ids


async def test_a_stored_answers_closeout_keeps_a_result_that_came_first():
    runtime = InteractionRuntime()
    runtime.closeout_winners["parent-1"] = ParkedInteractionCloseout(
        result=ToolResult(
            call_id="call-1",
            tool_name="fake_agent_pause",
            status="completed",
            content=[TextPart(text="completed concurrently")],
            artifact_refs=[],
        ),
        local_cancellation_won=False,
    )
    _store, room, _run_id, drive = await _with_a_final_answer(runtime)

    result = await drive()

    assert result.outcome == "final_answer"
    kept = result.run.tool_batches[0].entries[0].buffered_terminal_result
    assert kept.status == "completed"
    assert kept.content == [TextPart(text="completed concurrently")]
    assert kept.error_code is None
    (end_at,) = _positions(room.emitted, "tool_execution_completed")
    assert room.emitted[end_at][1]["call_id"] == "call-1"
    assert room.emitted[end_at][1]["result_status"] == "completed"


async def test_a_stored_answer_waits_while_a_parked_call_cannot_be_closed():
    class FailsSecond(InteractionRuntime):
        attempts = 0

        async def abandon_parked_interaction(self, **kwargs):
            self.attempts += 1
            if self.attempts == 2:
                raise RecoverableCheckpointError("second HITL closeout failed")
            return await super().abandon_parked_interaction(**kwargs)

    store, room, run_id, drive = await _with_a_final_answer(FailsSecond(), parked=3)

    with pytest.raises(RecoverableCheckpointError, match="second HITL closeout"):
        await drive()

    waiting = await store.load(run_id)
    assert waiting.status == "finalizing"
    assert waiting.projection_state != "settled"
    assert not _positions(room.emitted, "message_completed", disposition="final")
    assert not _positions(room.emitted, "turn_completed", status="completed")

    # The next pass closes all three and publishes the answer.
    result = await drive()
    assert result.run.status == "completed"
    assert len(_positions(room.emitted, "tool_execution_completed")) == 3


class Restarted(RuntimeError):
    """The process ended between two writes."""


def _crash(lifecycle, *points: tuple[str, str]):
    """``lifecycle`` that ends the process at each of ``points`` in turn.

    A point is ``before`` or ``after`` the event of that type is stored.
    """
    left = list(points)

    async def crashing(event_type, run, payload):
        at = (
            "final_message"
            if event_type == "message_completed"
            and payload.get("disposition") == "final"
            else event_type
        )
        if left and left[0] == ("before", at):
            left.pop(0)
            raise Restarted
        await lifecycle(event_type, run, payload)
        if left and left[0] == ("after", at):
            left.pop(0)
            raise Restarted

    return crashing


@pytest.mark.parametrize(
    ("crash_at", "ends_sent"), [("tool_execution_completed", 2), ("final_message", 1)]
)
async def test_a_stored_answers_closeout_restarts_without_a_second_row(
    crash_at, ends_sent
):
    store, room, run_id, drive = await _with_a_final_answer(InteractionRuntime())
    room.lifecycle = _crash(room.lifecycle, ("after", crash_at))

    with pytest.raises(Restarted):
        await drive()
    crashed = await store.load(run_id)
    assert crashed.status == "finalizing"
    assert crashed.proposed_final_message_id is not None
    result = await drive()

    assert result.outcome == "final_answer"
    assert result.run.status == "completed"
    # The end is sent again only when its own checkpoint was lost, under the
    # same id, so the Room keeps one.
    assert len(_positions(room.emitted, "tool_execution_completed")) == ends_sent
    kinds = await room.public_types()
    assert kinds.count("tool_execution_end") == 1
    assert kinds.count("message_end") == 2
    assert kinds.count("turn_end") == 1
    assert not {"hitl_request", "run_waiting_input"} & set(kinds)
    await room.settle(result.run)
    turn = await room.snapshot_turn(result.run)
    assert turn["state"] == "completed"
    assert turn["internal_turns"][0]["tool_call_ids"] == ["inv_public_1"]


async def test_a_stored_failure_closes_the_parked_call_beside_a_refused_one():
    runtime = InteractionRuntime()
    run = _chat_run()
    (parked,) = _parked_calls(run, 1)
    # The sibling's acceptance failed, so it never had a row in the Room.
    refused = ToolBatchEntry(
        call_id="call-2",
        assistant_message_id="assistant-tools",
        source_index=1,
        tool_name="fake_agent_pause",
        state="terminal",
        buffered_terminal_result=ToolResult(
            call_id="call-2",
            tool_name="fake_agent_pause",
            status="failed",
            content=[],
            artifact_refs=[],
            error_code="acceptance_failed",
        ),
    )
    run = run.model_copy(
        update={
            "status": "running",
            "pending_termination": PendingTermination(
                status="failed", reason="tool_acceptance_failed"
            ),
            "active_internal_turn_id": "turn-1",
            "tool_batches": [
                ToolCallBatch(
                    assistant_message_id="assistant-tools",
                    internal_turn_id="turn-1",
                    entries=[parked, refused],
                )
            ],
        }
    )
    kernel, _store, room = await _chat_kernel(run, runtime)

    result = await kernel.run(
        run.run_id, signal=NeverCancelled(), lifecycle=room.lifecycle
    )

    assert result.outcome == "failed"
    assert runtime.abandoned == [("parent-1", "interaction-1")]
    first, second = result.run.tool_batches[0].entries
    assert (first.state, second.state) == ("terminal", "terminal")
    assert first.buffered_terminal_result.error_code == "interaction_abandoned"
    assert second.buffered_terminal_result.error_code == "acceptance_failed"
    (turn_at,) = _positions(room.emitted, "turn_completed")
    assert room.emitted[turn_at][1]["tool_call_ids"] == ["inv_public_1"]
    await room.settle(result.run)
    assert (await room.snapshot_turn(result.run))["state"] == "failed"


# -- A Step whose Agent's question its owner sees -----------------------------------


async def _asked_step(emitted: list | None = None):
    """A Step that waits on its Agent's published question."""
    runtime = AgentRuntime()
    runtime.answers[AGENT] = [question()]
    kernel, store, _, history, run_id = await make_passthrough_kernel(runtime=runtime)

    async def lifecycle(event_type, run, payload):
        if emitted is not None:
            emitted.append((event_type, payload))
        await history.lifecycle(event_type, run, payload)

    waiting = await kernel.run(run_id, signal=NeverCancelled(), lifecycle=lifecycle)
    assert waiting.outcome == "awaiting_user"
    return kernel, store, runtime, history, waiting.run


async def _store(store, run, **updates) -> None:
    saved = await store.cas_mutate(
        run.model_copy(update={**updates, "state_version": run.state_version + 1}),
        expected_state_version=run.state_version,
        command_id="stored-by-the-test",
    )
    assert saved.outcome == "accepted"


def _public_call_ids(run) -> list[str]:
    return [
        entry.opaque_public_call_id
        for batch in run.tool_batches
        for entry in batch.entries
    ]


async def test_a_surfaced_question_tells_the_room_no_private_id():
    emitted: list = []
    _, _, runtime, history, run = await _asked_step(emitted)

    assert runtime.published == [("parent-1", "interaction-1")]
    (surface,) = run.tool_batches[1].entries
    assert surface.state == "input_required"
    assert surface.presented is False
    assert surface.surface_for_call_record_id == "parent-1"
    assert surface.interaction_id == "interaction-1"
    decisions = [
        record["payload_public"]["payload"]
        for record in history.records.values()
        if record["payload_public"]["type"] == "model_decision"
    ]
    (forwarded,) = [d for d in decisions if d["decision"] == "forwarded_to_user"]
    assert forwarded["question_summary"] == question().questions[0].prompt
    shown = repr([emitted, list(history.records.values())])
    assert "prs_" not in shown
    assert "interaction-1" not in shown
    assert "parent-1" not in shown


@pytest.mark.parametrize("clear_active_turn", [False, True])
async def test_an_expired_question_closes_a_steps_calls_once(clear_active_turn):
    """A suspended Run does not end at its deadline; the question's expiry ends it."""
    kernel, store, runtime, history, run = await _asked_step()
    turn_id = run.active_internal_turn_id
    assert turn_id is not None
    if clear_active_turn:
        await _store(
            store,
            run,
            active_internal_turn_id=None,
            active_assistant_message_id=None,
            active_attempt=None,
            active_public_text="",
            greatest_public_text_offset=0,
        )

    ended = await kernel.terminalize(
        run.run_id,
        status="failed",
        reason="Human input deadline expired",
        lifecycle=history.lifecycle,
    )

    assert ended.outcome == "failed"
    assert ended.run.status == "failed"
    assert ended.run.projection_state == "settled"
    assert all(item.status == "completed" for item in ended.run.projection_outbox)
    assert runtime.abandoned == [("parent-1", "interaction-1")]
    for batch in ended.run.tool_batches:
        assert batch.results_flushed
        for entry in batch.entries:
            assert entry.state == "terminal"
            assert entry.acceptance is None or entry.public_terminal_emitted
    public = [record["payload_public"] for record in history.records.values()]
    ends = [event["payload"] for event in public if event["type"].endswith("_end")]
    tool_ends = [end for end in ends if "outcome" in end]
    assert [end["internal_turn_id"] for end in tool_ends] == [turn_id, turn_id]
    (turn_end,) = [event["payload"] for event in public if event["type"] == "turn_end"]
    assert turn_end["internal_turn_id"] == turn_id
    assert turn_end["message_id"] == run.tool_batches[-1].assistant_message_id
    assert turn_end["tool_call_ids"] == _public_call_ids(run)

    sent = len(history.events)
    again = await kernel.run(
        run.run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    assert again.run.state_version == ended.run.state_version
    assert len(history.events) == sent
    assert runtime.abandoned == [("parent-1", "interaction-1")]
    turn = history.fold(ended.run)
    assert turn["state"] == "failed"
    assert turn["internal_turns"][0]["status"] == "error"


async def test_an_expired_step_does_not_repeat_a_tool_end_its_room_has():
    """The tool end was stored, and the process died before its checkpoint."""
    kernel, store, _, history, run = await _asked_step()
    (parent,) = run.tool_batches[0].entries
    result = ToolResult(
        call_id=parent.call_id,
        tool_name=parent.tool_name,
        status="failed",
        content=[],
        artifact_refs=[],
        error_code="run_failed",
    )
    await history.lifecycle(
        "tool_execution_completed",
        run,
        {
            "public_event_id": f"public:{run.run_id}:{parent.opaque_public_call_id}:end",
            "call_id": parent.call_id,
            "public_call_id": parent.opaque_public_call_id,
            "internal_turn_id": run.active_internal_turn_id,
            "status": "failed",
            "result_status": "failed",
            "tool_name": parent.tool_name,
            "agent_label": kernel._tool_label(run, parent.tool_name),
            "duration_ms": 0,
            "result_text": "",
        },
    )
    ended_parent = parent.model_copy(
        update={"state": "terminal", "buffered_terminal_result": result}
    )
    first = run.tool_batches[0].model_copy(update={"entries": [ended_parent]})
    await _store(store, run, tool_batches=[first, *run.tool_batches[1:]])
    emitted = []

    async def lifecycle(event_type, current, payload):
        emitted.append((event_type, payload))
        await history.lifecycle(event_type, current, payload)

    ended = await kernel.terminalize(
        run.run_id,
        status="failed",
        reason="Human input deadline expired",
        lifecycle=lifecycle,
    )

    assert ended.outcome == "failed"
    (recovered,) = ended.run.tool_batches[0].entries
    assert recovered.state == "terminal"
    assert recovered.public_terminal_emitted is True
    assert not _positions(
        emitted,
        "tool_execution_completed",
        public_call_id=parent.opaque_public_call_id,
    )
    turn = history.fold(ended.run)
    assert turn["state"] == "failed"
    assert turn["internal_turns"][0]["status"] == "error"


def _record_the_owners_answer(history, run) -> None:
    """The rows the approval service writes as the owner is asked and answers."""
    shared = {
        "interaction_id": "shown-question",
        "run_id": run.run_id,
        "client_request_id": run.client_request_id,
    }
    request = {
        **shared,
        "request_id": "q1",
        "message_id": f"orchestrator:{run.run_id}:inv_parent",
        "source": "agent",
        "question_index": 0,
        "question_count": 1,
        "related_user_message_id": run.request.user_message_id,
    }
    asked = {**request, "prompt": "May I ask?", "prompt_type": "text"}
    answered = {**request, "status": "responded", "answer_ref": "answer-q1"}
    for kind, payload in (
        ("hitl_request", asked),
        ("run_waiting_input", {"request_ids": ["q1"], "requested_at": NOW.isoformat()}),
        ("hitl_response", answered),
        (
            "run_resumed",
            {"resolved_request_ids": ["q1"], "resumed_at": NOW.isoformat()},
        ),
    ):
        is_hitl = kind.startswith("hitl")
        history.records[kind] = {
            "room_id": run.conversation_id,
            "room_seq": len(history.records) + 1,
            "kind": kind if is_hitl else "run_event",
            "ts": NOW.isoformat(),
            "payload_public": payload
            if is_hitl
            else {
                "event_id": kind,
                "run_id": run.run_id,
                "seq": len(history.records) + 1,
                "type": kind,
                "payload": {"interaction_id": "shown-question", **payload},
                "correlation_id": run.client_request_id,
            },
        }


async def test_a_step_restarted_after_its_owners_answer_writes_each_end_once():
    kernel, store, runtime, history, run = await _asked_step()
    turn_id = run.active_internal_turn_id
    (parent,) = run.tool_batches[0].entries
    _record_the_owners_answer(history, run)
    # The process dies after the answer's checkpoint, after the first tool end
    # and after the turn end, each time before the next checkpoint.
    lifecycle = _crash(
        history.lifecycle,
        ("before", "tool_execution_completed"),
        ("after", "tool_execution_completed"),
        ("after", "turn_completed"),
    )

    with pytest.raises(Restarted):
        await kernel.observe_tool(
            run.run_id,
            _complete(parent, "draft revision 2", observation_id="typed-answer"),
            signal=NeverCancelled(),
            lifecycle=lifecycle,
        )
    answered = await store.load(run.run_id)
    assert all(
        entry.state == "terminal"
        for batch in answered.tool_batches
        for entry in batch.entries
    )

    async def restart():
        restarted = build_kernel(
            store, tool_runtime=runtime, tool_catalog=kernel.tool_catalog
        )
        restarted.canonical_event_reader = history.read
        return await restarted.run(
            run.run_id, signal=NeverCancelled(), lifecycle=lifecycle
        )

    for _ in range(2):
        with pytest.raises(Restarted):
            await restart()
    done = await restart()

    assert done.outcome == "final_answer"
    assert runtime.tasks == ["hello"]
    public = [
        record["payload_public"]
        for record in history.records.values()
        if record["kind"] == "run_event"
        and record["payload_public"]["payload"].get("internal_turn_id") == turn_id
    ]
    (turn_end,) = [event["payload"] for event in public if event["type"] == "turn_end"]
    assert turn_end["message_id"] == run.tool_batches[1].assistant_message_id
    assert turn_end["tool_call_ids"] == _public_call_ids(run)
    assert [event["type"] for event in public].count("tool_execution_end") == 2
    # Tried three times for two calls: the lost checkpoint sends the first
    # end again under the id the Room already has.
    assert history.events.count("tool_execution_completed") == 3
    turn = history.fold(done.run)
    assert turn["state"] == "completed"
    assert turn["active_interaction_id"] is None
    (shown,) = turn["hitl_interactions"]
    assert shown["state"] == "resumed"
    assert [item["status"] for item in shown["requests"]] == ["responded"]


async def test_the_owners_answer_and_the_agents_next_question_reach_a_step():
    flow = await Flow.start(kinds=())
    asked = await flow.run()
    assert asked.status == "awaiting_user"

    async def answer(interaction_id: str) -> str:
        _interaction, route, _fingerprint = flow.hitl.read_interaction_for_test(
            interaction_id
        )
        return await flow.continuation.resume(
            call_record_id=(await flow.call()).call_record_id,
            interaction_id=interaction_id,
            interaction_revision=1,
            route_fingerprint=route.fingerprint,
            answers=[
                HITLQuestionAnswer.model_validate(
                    {"question_id": "q1", "answer": {"kind": "text", "text": "Rome"}}
                )
            ],
            authenticated_answerer_id="user-1",
        )

    async def shown() -> list[str]:
        return [
            interaction.interaction_id
            for interaction, *_ in await flow.hitl.get_published_interactions("room-1")
        ]

    second = question_spec("interaction-2", prompt="Which date?")
    flow.agent.continuations = [
        question_receipt(second, observation_id="second-ask"),
        completed_receipt(),
    ]

    assert await answer("interaction-1") == "input_required"
    assert (await flow.call()).pending_interaction_id == "interaction-2"
    assert await shown() == []
    await flow.observations_phase()

    run = await flow.run()
    assert run.status == "awaiting_user"
    parent = run.tool_batches[0].entries[0]
    assert parent.interaction_id == "interaction-2"
    # A new question gets a presentation of its own.
    first_presentation = asked.tool_batches[0].entries[0].presentation_id
    assert parent.presentation_id not in {None, first_presentation}
    surfaces = [batch.entries[0] for batch in run.tool_batches[1:]]
    assert [surface.state for surface in surfaces] == ["terminal", "input_required"]
    assert await shown() == ["interaction-2"]

    await answer("interaction-2")
    await flow.observations_phase()

    first_send, second_send = flow.agent.messages
    assert first_send.command_id != second_send.command_id
    assert first_send.task_id == second_send.task_id == "task-1"
    assert first_send.context_id == second_send.context_id == "context-1"
    assert (await flow.run()).status == "completed"
