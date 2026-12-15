"""Kernel integration tests for the canonical model-first HITL loop.

Covers join routing, per-fingerprint no-progress, explicit question forwarding,
successful parked-child closeout, and generic provider-error retry. These
exercise the kernel through ``kernel.run`` / ``kernel.observe_tool`` with a
deterministic fake runtime so assertions observe public events and durable entry
transitions.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from common.dto.hitl import HITLQuestionAnswer
from execution.model_loop import model_loop_for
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
from execution.orchestrator.ports import (
    InvalidParkedInteractionTarget,
    ParkedInteractionCloseout,
)
from tests._kernel_builder import build_kernel, stored
from tests._orchestrator_a2a_helpers import invocation as _a2a_invocation
from tests._orchestrator_helpers import (
    NOW,
    NeverCancelled,
    final_events,
    make_kernel,
    make_run,
    tool_events,
)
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


def _interaction_suspension(
    call_id: str,
    *,
    call_record_id: str = "parent-1",
    interaction_id: str = "interaction-1",
    fingerprint: str = "fp-1",
    prompt: str = "Which cloud provider?",
) -> ToolSuspension:
    return ToolSuspension(
        invocation_id=call_id,
        status="input_required",
        call_record_id=call_record_id,
        interaction_id=interaction_id,
        interaction_fingerprint=fingerprint,
        questions=[
            ToolInteractionQuestion(question_id="q1", prompt=prompt, answer_kind="text")
        ],
    )


def test_surface_tool_schema_uses_singleton_and_multiple_private_presentations():
    singleton = make_run().model_copy(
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
    """Fake runtime with configurable interaction suspensions and model replies."""

    def __init__(self) -> None:
        super().__init__()
        self.suspensions: dict[str, ToolSuspension] = {}
        self.model_replies: dict[str, ToolResult | ToolSuspension] = {}
        self.model_reply_calls: list[tuple[str, str, str | None]] = []
        self.published: list[tuple[str, str]] = []
        self.abandoned: list[tuple[str, str]] = []
        self.parked_calls: dict[str, tuple[str, str]] = {}
        self.closeout_winners: dict[str, ParkedInteractionCloseout] = {}

    async def execute(self, invocation, acceptance, *, signal):
        suspension = self.suspensions.get(invocation.invocation_id)
        if suspension is not None:
            self.execute_log.append(invocation.invocation_id)
            self.acceptances[invocation.idempotency_key] = acceptance
            if suspension.call_record_id is not None:
                self.parked_calls[suspension.call_record_id] = (
                    invocation.invocation_id,
                    invocation.tool.definition.name,
                )
            return suspension
        return await super().execute(invocation, acceptance, signal=signal)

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


class FatalMixedRuntime(InteractionRuntime):
    async def accept(self, invocation):
        if invocation.invocation_id == "call-2":
            raise RuntimeError("acceptance unavailable")
        return await super().accept(invocation)


def _decision_payloads(events):
    return [payload for event_type, payload in events if event_type == "model_decision"]


@pytest.mark.asyncio
async def test_fatal_mixed_batch_terminalizes_suspended_sibling_and_folds():
    runtime = FatalMixedRuntime()
    runtime.suspensions["call-1"] = _interaction_suspension("call-1")
    kernel, store, _, _ = await make_kernel(
        [
            tool_events(
                ("call-1", "fake_agent_pause", '{"status":"input_required"}'),
                ("call-2", "fake_agent_pause", '{"status":"input_required"}'),
            ),
            final_events("unexpected retry"),
        ],
        tool_runtime=runtime,
    )
    events: list[tuple[str, dict[str, object]]] = []

    async def lifecycle(event_type, _run, payload):
        events.append((event_type, payload))

    result = await kernel.run(
        next(iter(store.runs)), signal=NeverCancelled(), lifecycle=lifecycle
    )

    assert result.outcome == "failed"
    by_call = {
        entry.call_id: entry
        for batch in result.run.tool_batches
        for entry in batch.entries
    }
    assert by_call["call-1"].state == "terminal"
    assert by_call["call-1"].buffered_terminal_result.error_code == (
        "interaction_abandoned"
    )
    assert runtime.abandoned == [("parent-1", "interaction-1")]
    assert by_call["call-2"].state == "terminal"
    assert by_call["call-2"].buffered_terminal_result.error_code == (
        "acceptance_failed"
    )
    turn_ends = [payload for kind, payload in events if kind == "turn_completed"]
    assert len(turn_ends) == 1
    assert turn_ends[0]["tool_call_ids"] == [by_call["call-1"].opaque_public_call_id]

    from delivery.snapshot import RoomEventFold
    from execution.orchestrator.lifecycle import SessionEvent
    from execution.orchestrator.public_projection import PublicProjectionTranslator

    translator = PublicProjectionTranslator()
    fold = RoomEventFold()
    all_events = [
        (
            "run_started",
            {"mode": "ultimate"},
        ),
        *events,
    ]
    room_seq = 0
    for sequence, (event_type, payload) in enumerate(all_events, start=1):
        projected = translator.translate(
            SessionEvent(
                event_type=event_type,
                session_id=result.run.session_id,
                run_id=result.run.run_id,
                causation_id=result.run.request.user_message_id,
                sequence=sequence,
                timestamp=NOW,
                payload=payload,
                conversation_id=result.run.conversation_id,
                user_message_id=result.run.request.user_message_id,
                client_request_id=result.run.client_request_id,
            ),
            catalog=result.run.tool_catalog,
        )
        if projected is None:
            continue
        room_seq += 1
        assert fold.apply(
            {
                "room_id": result.run.conversation_id,
                "room_seq": room_seq,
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
        )


@pytest.mark.asyncio
async def test_model_first_join_routes_and_emits_answered_from_context():
    runtime = InteractionRuntime()
    runtime.suspensions["call-1"] = _interaction_suspension("call-1")
    runtime.model_replies["call-2"] = ToolResult(
        call_id="call-2",
        tool_name="fake_agent_pause",
        status="completed",
        content=[TextPart(text="done")],
        artifact_refs=[],
    )
    kernel, store, _, tools = await make_kernel(
        [
            tool_events(("call-1", "fake_agent_pause", '{"status":"input_required"}')),
            tool_events(("call-2", "fake_agent_pause", '{"status":"input_required"}')),
            final_events("done"),
        ],
        tool_runtime=runtime,
    )
    events: list[tuple[str, dict[str, object]]] = []

    async def lifecycle(event_type, _run, payload):
        events.append((event_type, payload))

    result = await kernel.run(
        next(iter(store.runs)), signal=NeverCancelled(), lifecycle=lifecycle
    )

    assert result.outcome == "final_answer"
    # call-1 executed normally; call-2 joined the parked interaction and did not
    # open a new task (no accept/execute for it).
    assert tools.execute_log == ["call-1"]
    assert "call-2" not in tools.accept_log
    assert runtime.model_reply_calls == [("call-2", "parent-1", None)]

    decisions = _decision_payloads(events)
    assert [d["decision"] for d in decisions] == [
        "interaction_received",
        "answered_from_context",
    ]
    answered = decisions[1]
    assert answered["agent_label"] == "fake_agent_pause"
    assert answered["question_summary"] == "Which cloud provider?"
    assert answered["source_summary"] == "from earlier messages and attachments"

    # Three-way consumption: the original parked entry is terminalized by the
    # join's terminal result. The model-first turn closes with both tool ids;
    # the subsequent final-answer turn closes separately with no tools.
    turn_end = [p for e, p in events if e == "turn_completed"]
    assert turn_end[0]["message_id"] == "assistant-2"
    assert len(turn_end[0]["tool_call_ids"]) == 2


@pytest.mark.asyncio
async def test_model_reply_join_ends_consumed_parent_tool_before_turn_end():
    """Regression: the parked parent's Tool end must precede the turn_end.

    The join's terminal result terminalizes the parent entry of an earlier
    batch; folds reject a turn_end whose inventory lists an open Tool.
    """

    runtime = InteractionRuntime()
    runtime.suspensions["call-1"] = _interaction_suspension("call-1")
    runtime.model_replies["call-2"] = ToolResult(
        call_id="call-2",
        tool_name="fake_agent_pause",
        status="completed",
        content=[TextPart(text="done")],
        artifact_refs=[],
    )
    kernel, store, _, _ = await make_kernel(
        [
            tool_events(("call-1", "fake_agent_pause", '{"status":"input_required"}')),
            tool_events(("call-2", "fake_agent_pause", '{"status":"input_required"}')),
            final_events("done"),
        ],
        tool_runtime=runtime,
    )
    events: list[tuple[str, dict[str, object]]] = []

    async def lifecycle(event_type, _run, payload):
        events.append((event_type, payload))

    result = await kernel.run(
        next(iter(store.runs)), signal=NeverCancelled(), lifecycle=lifecycle
    )

    assert result.outcome == "final_answer"
    turn_end_index = next(
        index for index, (kind, _) in enumerate(events) if kind == "turn_completed"
    )
    listed = events[turn_end_index][1]["tool_call_ids"]
    assert len(listed) == 2
    ended_before = [
        payload["public_call_id"]
        for kind, payload in events[:turn_end_index]
        if kind == "tool_execution_completed"
    ]
    assert sorted(ended_before) == sorted(listed)
    assert not [
        payload
        for kind, payload in events[turn_end_index:]
        if kind == "tool_execution_completed" and payload["public_call_id"] in listed
    ]

    from delivery.snapshot import RoomEventFold
    from execution.orchestrator.lifecycle import SessionEvent
    from execution.orchestrator.public_projection import PublicProjectionTranslator

    translator = PublicProjectionTranslator()
    fold = RoomEventFold()
    room_seq = 0
    for sequence, (event_type, payload) in enumerate(
        [("run_started", {"mode": "ultimate"}), *events], start=1
    ):
        projected = translator.translate(
            SessionEvent(
                event_type=event_type,
                session_id=result.run.session_id,
                run_id=result.run.run_id,
                causation_id=result.run.request.user_message_id,
                sequence=sequence,
                timestamp=NOW,
                payload=payload,
                conversation_id=result.run.conversation_id,
                user_message_id=result.run.request.user_message_id,
                client_request_id=result.run.client_request_id,
            ),
            catalog=result.run.tool_catalog,
        )
        if projected is None:
            continue
        room_seq += 1
        assert fold.apply(
            {
                "room_id": result.run.conversation_id,
                "room_seq": room_seq,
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
        ), (event_type, payload)


@pytest.mark.asyncio
async def test_model_first_per_fingerprint_bound_emits_no_progress():
    runtime = InteractionRuntime()
    runtime.suspensions["call-1"] = _interaction_suspension("call-1")
    runtime.model_replies["call-2"] = ToolResult(
        call_id="call-2",
        tool_name="fake_agent_pause",
        status="failed",
        content=[],
        artifact_refs=[],
        error_code="auto_reply_limit_reached",
        error_message="The platform will not auto-reply to the same Agent question.",
    )
    kernel, store, _, _ = await make_kernel(
        [
            tool_events(("call-1", "fake_agent_pause", '{"status":"input_required"}')),
            tool_events(("call-2", "fake_agent_pause", '{"status":"input_required"}')),
            final_events("done"),
        ],
        tool_runtime=runtime,
    )
    events: list[tuple[str, dict[str, object]]] = []

    async def lifecycle(event_type, _run, payload):
        events.append((event_type, payload))

    result = await kernel.run(
        next(iter(store.runs)), signal=NeverCancelled(), lifecycle=lifecycle
    )

    decisions = _decision_payloads(events)
    no_progress = [d for d in decisions if d["decision"] == "no_progress"]
    assert len(no_progress) == 1
    assert no_progress[0]["reason"] == "auto_reply_limit_reached"

    # The failed join leaves the parent parked until the subsequent no-tool
    # answer closes that unused interaction and completes the root successfully.
    parked = [
        entry
        for batch in result.run.tool_batches
        for entry in batch.entries
        if entry.call_id == "call-1"
    ][0]
    assert result.outcome == "final_answer"
    assert parked.state == "terminal"
    assert parked.buffered_terminal_result is not None
    assert parked.buffered_terminal_result.error_code == "interaction_abandoned"
    assert runtime.published == []


@pytest.mark.asyncio
async def test_model_first_join_accepted_reply_does_not_retry():
    """A bare accepted acknowledgement is not a retryable transport failure.

    The Agent acknowledged the reply and is still working; the response
    observation arrives later via the parent call's async path. The kernel must
    NOT re-send the delivered message and must leave the join in
    ``waiting_external`` while the parked parent stays parked.
    """
    runtime = InteractionRuntime()
    runtime.suspensions["call-1"] = _interaction_suspension("call-1")
    runtime.model_replies["call-2"] = ToolSuspension(
        invocation_id="call-2",
        status="waiting_external",
        delivery_state="accepted",
        call_record_id="parent-1",
        interaction_id="interaction-1",
        interaction_fingerprint="fp-1",
        questions=[
            ToolInteractionQuestion(
                question_id="q1", prompt="Which cloud provider?", answer_kind="text"
            )
        ],
    )
    kernel, store, _, _ = await make_kernel(
        [
            tool_events(("call-1", "fake_agent_pause", '{"status":"input_required"}')),
            tool_events(("call-2", "fake_agent_pause", '{"status":"input_required"}')),
        ],
        tool_runtime=runtime,
    )

    result = await kernel.run(
        next(iter(store.runs)), signal=NeverCancelled(), lifecycle=None
    )

    # Exactly one dispatch: the accepted reply was not re-sent.
    assert result.outcome == "waiting_external"
    assert runtime.model_reply_calls == [("call-2", "parent-1", None)]
    join = [
        entry
        for batch in result.run.tool_batches
        for entry in batch.entries
        if entry.call_id == "call-2"
    ][0]
    assert join.state == "waiting_external"
    assert join.suspended_call_record_id == "parent-1"
    parked = [
        entry
        for batch in result.run.tool_batches
        for entry in batch.entries
        if entry.call_id == "call-1"
    ][0]
    assert parked.state == "input_required"
    assert parked.presented is True


@pytest.mark.asyncio
async def test_model_first_join_transport_uncertain_retries_then_fails(
    monkeypatch,
):
    """A recoverable transport failure re-dispatches idempotently, bounded.

    After ``MAX_JOIN_DISPATCH_RETRIES`` attempts the join terminalizes with
    ``model_reply_dispatch_failed``; the parked parent entry stays parked (the
    Agent's question is still unanswered).
    """

    async def _no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("execution.orchestrator.kernel.asyncio.sleep", _no_sleep)
    runtime = InteractionRuntime()
    runtime.suspensions["call-1"] = _interaction_suspension("call-1")
    runtime.model_replies["call-2"] = ToolSuspension(
        invocation_id="call-2",
        status="waiting_external",
        delivery_state="transport_uncertain",
        call_record_id="parent-1",
        interaction_id="interaction-1",
        interaction_fingerprint="fp-1",
        questions=[
            ToolInteractionQuestion(
                question_id="q1", prompt="Which cloud provider?", answer_kind="text"
            )
        ],
    )
    kernel, store, _, _ = await make_kernel(
        [
            tool_events(("call-1", "fake_agent_pause", '{"status":"input_required"}')),
            tool_events(("call-2", "fake_agent_pause", '{"status":"input_required"}')),
            final_events("done"),
        ],
        tool_runtime=runtime,
    )

    result = await kernel.run(
        next(iter(store.runs)), signal=NeverCancelled(), lifecycle=None
    )

    # initial attempt + (MAX_JOIN_DISPATCH_RETRIES - 1) retries = 3 dispatches.
    assert len(runtime.model_reply_calls) == 3
    join = [
        entry
        for batch in result.run.tool_batches
        for entry in batch.entries
        if entry.call_id == "call-2"
    ][0]
    assert join.state == "terminal"
    assert join.buffered_terminal_result is not None
    assert join.buffered_terminal_result.error_code == "model_reply_dispatch_failed"
    # The parent remains parked through the failed join, then the no-tool final
    # answer closes it without publishing HITL.
    parked = [
        entry
        for batch in result.run.tool_batches
        for entry in batch.entries
        if entry.call_id == "call-1"
    ][0]
    assert result.outcome == "final_answer"
    assert parked.state == "terminal"
    assert parked.buffered_terminal_result is not None
    assert parked.buffered_terminal_result.error_code == "interaction_abandoned"
    assert runtime.published == []


@pytest.mark.asyncio
@pytest.mark.parametrize("parked_count", [1, 2])
async def test_no_tool_answer_closes_parked_children_before_final(parked_count):
    runtime = InteractionRuntime()
    calls = []
    for index in range(parked_count):
        call_id = f"call-{index + 1}"
        runtime.suspensions[call_id] = _interaction_suspension(
            call_id,
            call_record_id=f"parent-{index + 1}",
            interaction_id=f"interaction-{index + 1}",
            fingerprint=f"fp-{index + 1}",
        )
        calls.append((call_id, "fake_agent_pause", '{"status":"input_required"}'))
    kernel, store, _, _ = await make_kernel(
        [tool_events(*calls), final_events("done")],
        tool_runtime=runtime,
    )
    events: list[tuple[str, dict[str, object]]] = []

    async def lifecycle(event_type, _run, payload):
        events.append((event_type, payload))

    result = await kernel.run(
        next(iter(store.runs)), signal=NeverCancelled(), lifecycle=lifecycle
    )

    assert result.outcome == "final_answer"
    assert result.run.status == "completed"
    assert runtime.published == []
    assert runtime.abandoned == [
        (f"parent-{index + 1}", f"interaction-{index + 1}")
        for index in range(parked_count)
    ]
    entries = [entry for batch in result.run.tool_batches for entry in batch.entries]
    assert all(entry.state == "terminal" for entry in entries)
    assert all(entry.result_flushed for entry in entries)
    assert all(entry.public_terminal_emitted for entry in entries)
    assert all(
        entry.buffered_terminal_result is not None
        and entry.buffered_terminal_result.error_code == "interaction_abandoned"
        for entry in entries
    )
    event_types = [event_type for event_type, _payload in events]
    assert "hitl_request" not in event_types
    assert "run_waiting_input" not in event_types
    tool_end_positions = [
        index
        for index, (event_type, _payload) in enumerate(events)
        if event_type == "tool_execution_completed"
    ]
    final_position = next(
        index
        for index, (event_type, payload) in enumerate(events)
        if event_type == "message_completed" and payload.get("disposition") == "final"
    )
    turn_position = next(
        index
        for index, (event_type, _payload) in enumerate(events)
        if event_type == "turn_completed"
    )
    assert (
        tool_end_positions and max(tool_end_positions) < final_position < turn_position
    )
    turn_end = events[turn_position][1]
    assert turn_end["tool_call_ids"] == [
        entry.opaque_public_call_id for entry in entries
    ]

    from delivery.snapshot import RoomEventFold
    from execution.orchestrator.lifecycle import SessionEvent
    from execution.orchestrator.public_projection import PublicProjectionTranslator

    translator = PublicProjectionTranslator()
    fold = RoomEventFold()
    assistant_id = result.run.proposed_final_message_id
    assert assistant_id is not None
    room_sequence = 0
    applied_event_ids: set[str] = set()
    for sequence, (event_type, payload) in enumerate(
        [("run_started", {"mode": "ultimate"}), *events], start=1
    ):
        projected = translator.translate(
            SessionEvent(
                event_type=event_type,
                session_id=result.run.session_id,
                run_id=result.run.run_id,
                causation_id=result.run.request.user_message_id,
                sequence=sequence,
                timestamp=NOW,
                payload=payload,
                conversation_id=result.run.conversation_id,
                user_message_id=result.run.request.user_message_id,
                client_request_id=result.run.client_request_id,
            ),
            catalog=result.run.tool_catalog,
        )
        if projected is None or projected.event_id in applied_event_ids:
            continue
        applied_event_ids.add(projected.event_id)
        room_sequence += 1
        assert fold.apply(
            {
                "room_id": result.run.conversation_id,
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
        )
    room_sequence += 1
    assert fold.apply(
        {
            "room_id": result.run.conversation_id,
            "room_seq": room_sequence,
            "kind": "agent_response",
            "ts": NOW.isoformat(),
            "payload_public": {
                "message_id": assistant_id,
                "content": "done",
                "client_request_id": result.run.client_request_id,
                "related_message_id": result.run.request.user_message_id,
            },
        }
    )
    room_sequence += 1
    assert fold.apply(
        {
            "room_id": result.run.conversation_id,
            "room_seq": room_sequence,
            "kind": "run_event",
            "ts": NOW.isoformat(),
            "payload_public": {
                "event_id": f"settled:{result.run.run_id}",
                "run_id": result.run.run_id,
                "seq": len(events) + 2,
                "type": "run_settled",
                "correlation_id": result.run.client_request_id,
                "payload": {
                    "status": "completed",
                    "started_at": result.run.created_at.isoformat(),
                    "settled_at": result.run.updated_at.isoformat(),
                    "duration_ms": 0,
                    "final_message_id": assistant_id,
                },
            },
        }
    )
    folded = fold.state(room_seq=room_sequence)["turns"][0]
    assert folded["state"] == "completed"
    assert folded["internal_turns"][0]["tool_call_ids"] == [
        entry.opaque_public_call_id for entry in entries
    ]


@pytest.mark.asyncio
async def test_no_tool_answer_uses_concurrent_completed_child_winner():
    runtime = InteractionRuntime()
    runtime.suspensions["call-1"] = _interaction_suspension("call-1")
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
    kernel, store, _, _ = await make_kernel(
        [
            tool_events(("call-1", "fake_agent_pause", '{"status":"input_required"}')),
            final_events("done"),
        ],
        tool_runtime=runtime,
    )
    events: list[tuple[str, dict[str, object]]] = []

    async def lifecycle(event_type, _run, payload):
        events.append((event_type, payload))

    result = await kernel.run(
        next(iter(store.runs)), signal=NeverCancelled(), lifecycle=lifecycle
    )

    assert result.outcome == "final_answer"
    entry = result.run.tool_batches[0].entries[0]
    assert entry.buffered_terminal_result is not None
    assert entry.buffered_terminal_result.status == "completed"
    assert entry.buffered_terminal_result.content == [
        TextPart(text="completed concurrently")
    ]
    assert entry.buffered_terminal_result.error_code is None
    tool_end = next(
        payload for kind, payload in events if kind == "tool_execution_completed"
    )
    assert tool_end["call_id"] == "call-1"
    assert tool_end["result_status"] == "completed"


@pytest.mark.asyncio
async def test_nth_parked_closeout_failure_blocks_final_publication_and_settlement():
    class FailSecondCloseoutRuntime(InteractionRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.closeout_attempts = 0

        async def abandon_parked_interaction(self, **kwargs):
            self.closeout_attempts += 1
            if self.closeout_attempts == 2:
                raise RecoverableCheckpointError("second HITL closeout failed")
            return await super().abandon_parked_interaction(**kwargs)

    runtime = FailSecondCloseoutRuntime()
    calls = []
    for index in range(3):
        call_id = f"call-{index + 1}"
        runtime.suspensions[call_id] = _interaction_suspension(
            call_id,
            call_record_id=f"parent-{index + 1}",
            interaction_id=f"interaction-{index + 1}",
        )
        calls.append((call_id, "fake_agent_pause", '{"status":"input_required"}'))
    kernel, store, _, _ = await make_kernel(
        [tool_events(*calls), final_events("done")], tool_runtime=runtime
    )
    events: list[tuple[str, dict[str, object]]] = []

    async def lifecycle(event_type, _run, payload):
        events.append((event_type, payload))

    with pytest.raises(RecoverableCheckpointError, match="second HITL closeout"):
        await kernel.run(
            next(iter(store.runs)), signal=NeverCancelled(), lifecycle=lifecycle
        )

    interrupted = await store.load(next(iter(store.runs)))
    assert interrupted is not None
    assert interrupted.status == "finalizing"
    assert interrupted.projection_state != "settled"
    assert not [
        payload
        for event_type, payload in events
        if event_type == "message_completed" and payload.get("disposition") == "final"
    ]
    assert not [
        payload
        for event_type, payload in events
        if event_type == "turn_completed" and payload.get("status") == "completed"
    ]


@pytest.mark.asyncio
async def test_successful_finalization_closes_historical_owner_before_final_fold():
    from delivery.snapshot import RoomEventFold
    from execution.orchestrator.lifecycle import SessionEvent
    from execution.orchestrator.public_projection import PublicProjectionTranslator

    base = make_run()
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
    kernel, store, _, _ = await make_kernel([], run=run, tool_runtime=runtime)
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
@pytest.mark.parametrize("crash_boundary", ["tool_end", "final_message_end"])
async def test_no_tool_finalization_replays_across_public_closeout_crashes(
    crash_boundary,
):
    from execution.orchestrator.lifecycle import SessionEvent
    from execution.orchestrator.public_projection import PublicProjectionTranslator

    class SimulatedRestart(RuntimeError):
        pass

    runtime = InteractionRuntime()
    runtime.suspensions["call-1"] = _interaction_suspension("call-1")
    kernel, store, _, _ = await make_kernel(
        [
            tool_events(("call-1", "fake_agent_pause", '{"status":"input_required"}')),
            final_events("done"),
        ],
        tool_runtime=runtime,
    )
    run_id = next(iter(store.runs))
    translator = PublicProjectionTranslator()
    records: dict[str, dict[str, object]] = {}
    emission_attempts: dict[str, int] = {}
    private_sequence = 0
    room_sequence = 0
    crashed = False

    async def lifecycle(event_type, run, payload):
        nonlocal private_sequence, room_sequence, crashed
        private_sequence += 1
        projected = translator.translate(
            SessionEvent(
                event_type=event_type,
                session_id=run.session_id,
                run_id=run.run_id,
                causation_id=run.request.user_message_id,
                sequence=private_sequence,
                timestamp=NOW,
                payload=payload,
                conversation_id=run.conversation_id,
                user_message_id=run.request.user_message_id,
                client_request_id=run.client_request_id,
            ),
            catalog=run.tool_catalog,
        )
        if projected is not None:
            emission_attempts[projected.event_id] = (
                emission_attempts.get(projected.event_id, 0) + 1
            )
            if projected.event_id not in records:
                room_sequence += 1
                records[projected.event_id] = {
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
        at_boundary = (
            crash_boundary == "tool_end" and event_type == "tool_execution_completed"
        ) or (
            crash_boundary == "final_message_end"
            and event_type == "message_completed"
            and payload.get("disposition") == "final"
        )
        if at_boundary and not crashed:
            crashed = True
            raise SimulatedRestart(crash_boundary)

    with pytest.raises(SimulatedRestart, match=crash_boundary):
        await kernel.run(run_id, signal=NeverCancelled(), lifecycle=lifecycle)
    interrupted = await store.load(run_id)
    assert interrupted is not None
    assert interrupted.status == "finalizing"
    assert interrupted.proposed_final_message_id is not None

    async def read_canonical_events(_conversation_id, _run_id):
        return list(records.values())

    kernel.canonical_event_reader = read_canonical_events
    result = await kernel.run(run_id, signal=NeverCancelled(), lifecycle=lifecycle)

    assert result.outcome == "final_answer"
    assert result.run.status == "completed"
    public = [record["payload_public"] for record in records.values()]
    tool_ends = [event for event in public if event["type"] == "tool_execution_end"]
    final_ends = [
        event
        for event in public
        if event["type"] == "message_end"
        and event["payload"].get("disposition") == "final"
    ]
    turn_ends = [event for event in public if event["type"] == "turn_end"]
    assert len(tool_ends) == len(final_ends) == len(turn_ends) == 1
    assert turn_ends[0]["payload"]["tool_call_ids"] == [
        tool_ends[0]["payload"]["tool_call_id"]
    ]
    assert not [
        event
        for event in public
        if event["type"] in {"hitl_request", "run_waiting_input"}
        or event["payload"].get("disposition") == "aborted"
    ]
    expected_attempts = 2 if crash_boundary == "tool_end" else 1
    assert emission_attempts[tool_ends[0]["event_id"]] == expected_attempts


@pytest.mark.asyncio
async def test_provider_errors_use_generic_bounded_failure_without_hitl():
    from execution.orchestrator.models import ModelStreamEvent

    def provider_error_events() -> list[ModelStreamEvent]:
        return [
            ModelStreamEvent(kind="attempt_started", attempt=1),
            ModelStreamEvent(
                kind="attempt_failed",
                attempt=1,
                error_class="timeout",
                retryable=True,
            ),
            ModelStreamEvent(
                kind="error", attempt=1, error_class="timeout", retryable=True
            ),
        ]

    from tests._orchestrator_a2a_helpers import ledger_record
    from tests.test_orchestrator_a2a_runtime import _interaction, setup

    run = make_run()
    run = run.model_copy(
        update={
            "profile": run.profile.model_copy(update={"max_provider_retries_total": 2})
        }
    )
    a2a, ledger, _, dispatch, _ = await setup()
    parked = ledger_record(run_id=run.run_id, state="input_required").model_copy(
        update={
            "tool_name": "fake_agent_pause",
            "pending_interaction_id": "interaction-1",
            "interaction_revision": 1,
            "interaction_fingerprint": "fp-1",
        }
    )
    assert await ledger.insert(parked) == "accepted"
    await a2a.hitl.create_or_replay(
        call=parked,
        interaction=_interaction("input_required"),
        interaction_fingerprint="fp-1",
    )
    runtime = InteractionRuntime()
    runtime.suspensions["call-1"] = _interaction_suspension(
        "call-1", call_record_id=parked.call_record_id
    )
    # Keep network execution scripted, but use the production exact-child
    # closeout against a real ledger and HITL owner, not the fake abandoned log.
    runtime.abandon_parked_interaction = a2a.abandon_parked_interaction
    # The second failed attempt is a decision continuation. It must close the
    # parked child through the generic failed-attempt path before retrying.
    kernel, store, _, _ = await make_kernel(
        [
            provider_error_events(),
            tool_events(("call-1", "fake_agent_pause", '{"status":"input_required"}')),
            provider_error_events(),
            provider_error_events(),
        ],
        run=run,
        tool_runtime=runtime,
    )
    events: list[tuple[str, dict[str, object]]] = []
    checked_parked_retry = False

    async def lifecycle(event_type, _run, payload):
        nonlocal checked_parked_retry
        events.append((event_type, payload))
        if event_type == "model_retry_scheduled" and _run.tool_batches:
            child = await ledger.load_by_record_id(parked.call_record_id)
            assert child.state == "canceled"
            assert child.terminal_result is not None
            assert a2a.hitl.is_abandoned_for_test("interaction-1")
            assert await a2a.hitl.get_eligible_interactions(run.conversation_id) == []
            assert all(
                entry.state == "terminal"
                for batch in _run.tool_batches
                for entry in batch.entries
            )
            checked_parked_retry = True

    result = await kernel.run(
        next(iter(store.runs)), signal=NeverCancelled(), lifecycle=lifecycle
    )

    assert result.outcome == "failed"
    assert checked_parked_retry
    assert (await ledger.load_by_record_id(parked.call_record_id)).state == "canceled"
    assert a2a.hitl.is_abandoned_for_test("interaction-1")
    assert dispatch.commands == []
    assert runtime.published == []
    assert not [
        payload
        for event_type, payload in events
        if event_type in {"hitl_request", "run_waiting_input"}
        or payload.get("decision") == "degraded_to_user"
    ]
    assert (
        len([event for event, _payload in events if event == "model_retry_scheduled"])
        == 2
    )

    from delivery.snapshot import RoomEventFold
    from execution.orchestrator.lifecycle import SessionEvent
    from execution.orchestrator.public_projection import PublicProjectionTranslator

    translator = PublicProjectionTranslator()
    fold = RoomEventFold()
    room_sequence = 0
    applied_event_ids: set[str] = set()
    for sequence, (event_type, payload) in enumerate(
        [("run_started", {"mode": "ultimate"}), *events], start=1
    ):
        projected = translator.translate(
            SessionEvent(
                event_type=event_type,
                session_id=result.run.session_id,
                run_id=result.run.run_id,
                causation_id=result.run.request.user_message_id,
                sequence=sequence,
                timestamp=NOW,
                payload=payload,
                conversation_id=result.run.conversation_id,
                user_message_id=result.run.request.user_message_id,
                client_request_id=result.run.client_request_id,
            ),
            catalog=result.run.tool_catalog,
        )
        if projected is None or projected.event_id in applied_event_ids:
            continue
        applied_event_ids.add(projected.event_id)
        room_sequence += 1
        assert fold.apply(
            {
                "room_id": result.run.conversation_id,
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
        )
    room_sequence += 1
    assert fold.apply(
        {
            "room_id": result.run.conversation_id,
            "room_seq": room_sequence,
            "kind": "run_event",
            "ts": NOW.isoformat(),
            "payload_public": {
                "event_id": f"settled:{result.run.run_id}",
                "run_id": result.run.run_id,
                "seq": len(events) + 2,
                "type": "run_settled",
                "correlation_id": result.run.client_request_id,
                "payload": {
                    "status": "failed",
                    "started_at": result.run.created_at.isoformat(),
                    "settled_at": result.run.updated_at.isoformat(),
                    "duration_ms": 0,
                    "failure_code": "internal_error",
                    "error_summary": "The run could not be completed.",
                },
            },
        }
    )
    assert fold.state(room_seq=room_sequence)["turns"][0]["state"] == "failed"


@pytest.mark.asyncio
async def test_termination_abandons_parked_interaction():
    from execution.orchestrator.models import ToolBatchEntry, ToolCallBatch

    run = make_run()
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
    kernel, store, _, _ = await make_kernel([], run=run, tool_runtime=runtime)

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

    run = make_run().model_copy(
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
    kernel, store, _, _ = await make_kernel([], run=run, tool_runtime=runtime)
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

    run = make_run().model_copy(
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
    kernel, store, _, _ = await make_kernel([], run=run, tool_runtime=runtime)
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


@pytest.mark.asyncio
@pytest.mark.parametrize("clear_active_turn", [False, True])
async def test_expired_approval_closes_all_descendants_and_replays_noop(
    clear_active_turn,
):
    """A suspended Run no longer ends at its deadline; approval expiry ends it."""
    from delivery.snapshot import RoomEventFold
    from execution.orchestrator.lifecycle import SessionEvent
    from execution.orchestrator.public_projection import PublicProjectionTranslator

    runtime = InteractionRuntime()
    runtime.suspensions["call-1"] = _interaction_suspension("call-1")
    kernel, store, _, _ = await make_kernel(
        [
            tool_events(("call-1", "fake_agent_pause", '{"status":"input_required"}')),
            tool_events(("call-2", "surface_agent_questions", "{}")),
        ],
        tool_runtime=runtime,
        supervisor_hitl=AsyncMock(),
    )
    run_id = next(iter(store.runs))
    translator = PublicProjectionTranslator()
    records: dict[str, dict[str, object]] = {}
    private_sequence = 0
    room_sequence = 0

    async def lifecycle(event_type, run, payload):
        nonlocal private_sequence, room_sequence
        private_sequence += 1
        projected = translator.translate(
            SessionEvent(
                event_type=event_type,
                session_id=run.session_id,
                run_id=run.run_id,
                causation_id=run.request.user_message_id,
                sequence=private_sequence,
                timestamp=NOW,
                payload=payload,
                conversation_id=run.conversation_id,
                user_message_id=run.request.user_message_id,
                client_request_id=run.client_request_id,
            ),
            catalog=run.tool_catalog,
        )
        if projected is None or projected.event_id in records:
            return
        room_sequence += 1
        records[projected.event_id] = {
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

    await lifecycle("run_started", await store.load(run_id), {"mode": "ultimate"})
    waiting = await kernel.run(run_id, signal=NeverCancelled(), lifecycle=lifecycle)
    assert waiting.outcome == "awaiting_user"
    parent = waiting.run.tool_batches[0].entries[0]
    assert parent.acceptance is not None
    assert parent.presented is True
    assert parent.public_terminal_emitted is False
    active_turn_id = waiting.run.active_internal_turn_id
    assert active_turn_id is not None

    expired = waiting.run.model_copy(
        update={
            "active_internal_turn_id": None if clear_active_turn else active_turn_id,
            "active_assistant_message_id": (
                None if clear_active_turn else waiting.run.active_assistant_message_id
            ),
            "active_attempt": None if clear_active_turn else waiting.run.active_attempt,
            "active_public_text": ""
            if clear_active_turn
            else waiting.run.active_public_text,
            "greatest_public_text_offset": (
                0 if clear_active_turn else waiting.run.greatest_public_text_offset
            ),
            "state_version": waiting.run.state_version + 1,
        }
    )
    saved = await store.cas_mutate(
        expired,
        expected_state_version=waiting.run.state_version,
        command_id=f"fixture-expire:{clear_active_turn}",
    )
    assert saved.outcome == "accepted"

    async def canonical_event_reader(_conversation_id, _run_id):
        return list(records.values())

    kernel.canonical_event_reader = canonical_event_reader
    terminal = await kernel.terminalize(
        run_id,
        status="failed",
        reason="Human input deadline expired",
        lifecycle=lifecycle,
    )
    assert terminal.outcome == "failed"
    assert terminal.run.status == "failed"
    assert terminal.run.projection_state == "settled"
    assert all(item.status == "completed" for item in terminal.run.projection_outbox)
    assert runtime.abandoned == [("parent-1", "interaction-1")]
    assert all(
        batch.results_flushed
        and all(
            entry.state == "terminal"
            and (entry.acceptance is None or entry.public_terminal_emitted)
            for entry in batch.entries
        )
        for batch in terminal.run.tool_batches
    )
    tool_end = next(
        payload
        for event_type, payload in [
            (
                record["payload_public"]["type"],
                record["payload_public"]["payload"],
            )
            for record in records.values()
        ]
        if event_type == "tool_execution_end"
    )
    assert tool_end["internal_turn_id"] == active_turn_id
    turn_end = next(
        record["payload_public"]["payload"]
        for record in records.values()
        if record["payload_public"]["type"] == "turn_end"
    )
    assert turn_end["internal_turn_id"] == active_turn_id
    assert turn_end["message_id"] == waiting.run.tool_batches[-1].assistant_message_id
    assert turn_end["tool_call_ids"] == [
        entry.opaque_public_call_id
        for batch in waiting.run.tool_batches
        for entry in batch.entries
        if entry.opaque_public_call_id is not None
    ]

    emitted_before_replay = len(records)
    replay = await kernel.run(run_id, signal=NeverCancelled(), lifecycle=lifecycle)
    assert replay.run.state_version == terminal.run.state_version
    assert len(records) == emitted_before_replay
    assert runtime.abandoned == [("parent-1", "interaction-1")]

    fold = RoomEventFold()
    for record in records.values():
        assert fold.apply(record), record
    room_sequence += 1
    settled_record = {
        "room_id": terminal.run.conversation_id,
        "room_seq": room_sequence,
        "kind": "run_event",
        "ts": NOW.isoformat(),
        "payload_public": {
            "event_id": f"run-settled:{run_id}",
            "run_id": run_id,
            "seq": private_sequence + 1,
            "type": "run_settled",
            "payload": {
                "status": "failed",
                "started_at": terminal.run.created_at.isoformat(),
                "settled_at": NOW.isoformat(),
                "duration_ms": 1,
                "failure_code": "internal_error",
                "error_summary": "The request could not be completed.",
            },
            "correlation_id": terminal.run.client_request_id,
        },
    }
    assert fold.apply(settled_record)
    folded = fold.state(room_seq=room_sequence)["turns"][0]
    assert folded["state"] == "failed"
    assert folded["internal_turns"][0]["status"] == "error"


async def _terminal_public_tool_replay_fixture(status):
    from execution.orchestrator.lifecycle import SessionEvent
    from execution.orchestrator.models import ToolAcceptance
    from execution.orchestrator.public_projection import PublicProjectionTranslator

    base = make_run()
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
    kernel, store, _, _ = await make_kernel([], run=run, tool_runtime=runtime)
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
async def test_expiry_reconciles_durable_public_tool_end_without_reemitting():
    """Crash after public append but before the aggregate emitted checkpoint.

    Approval expiry, not the Run deadline, terminalizes the suspended Run.
    """
    from delivery.snapshot import RoomEventFold
    from execution.orchestrator.lifecycle import SessionEvent
    from execution.orchestrator.public_projection import PublicProjectionTranslator

    runtime = InteractionRuntime()
    runtime.suspensions["call-1"] = _interaction_suspension("call-1")
    kernel, store, _, _ = await make_kernel(
        [
            tool_events(("call-1", "fake_agent_pause", '{"status":"input_required"}')),
            tool_events(("call-2", "surface_agent_questions", "{}")),
        ],
        tool_runtime=runtime,
        supervisor_hitl=AsyncMock(),
    )
    run_id = next(iter(store.runs))
    translator = PublicProjectionTranslator()
    records: dict[str, dict[str, object]] = {}
    emissions: list[tuple[str, dict[str, object]]] = []
    private_sequence = 0
    room_sequence = 0

    async def lifecycle(event_type, run, payload):
        nonlocal private_sequence, room_sequence
        emissions.append((event_type, payload))
        private_sequence += 1
        projected = translator.translate(
            SessionEvent(
                event_type=event_type,
                session_id=run.session_id,
                run_id=run.run_id,
                causation_id=run.request.user_message_id,
                sequence=private_sequence,
                timestamp=NOW,
                payload=payload,
                conversation_id=run.conversation_id,
                user_message_id=run.request.user_message_id,
                client_request_id=run.client_request_id,
            ),
            catalog=run.tool_catalog,
        )
        if projected is None or projected.event_id in records:
            return
        room_sequence += 1
        records[projected.event_id] = {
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

    await lifecycle("run_started", await store.load(run_id), {"mode": "ultimate"})
    waiting = await kernel.run(run_id, signal=NeverCancelled(), lifecycle=lifecycle)
    assert waiting.outcome == "awaiting_user"
    parent = waiting.run.tool_batches[0].entries[0]
    assert parent.opaque_public_call_id is not None
    assert parent.public_terminal_emitted is False
    assert waiting.run.active_internal_turn_id is not None

    # The public append wins, then the process crashes before checkpointing
    # public_terminal_emitted=True on the already-terminal private child.
    result = ToolResult(
        call_id=parent.call_id,
        tool_name=parent.tool_name,
        status="failed",
        content=[],
        artifact_refs=[],
        error_code="run_failed",
        error_message=None,
    )
    batches = list(waiting.run.tool_batches)
    entries = list(batches[0].entries)
    entries[0] = parent.model_copy(
        update={"state": "terminal", "buffered_terminal_result": result}
    )
    batches[0] = batches[0].model_copy(update={"entries": entries})
    await lifecycle(
        "tool_execution_completed",
        waiting.run,
        {
            "public_event_id": (f"public:{run_id}:{parent.opaque_public_call_id}:end"),
            "call_id": parent.call_id,
            "public_call_id": parent.opaque_public_call_id,
            "internal_turn_id": waiting.run.active_internal_turn_id,
            "status": "failed",
            "result_status": "failed",
            "tool_name": parent.tool_name,
            "agent_label": kernel._tool_label(waiting.run, parent.tool_name),
            "duration_ms": 0,
            "result_text": "",
        },
    )
    durable_tool_end = next(
        record["payload_public"]
        for record in records.values()
        if record["payload_public"]["type"] == "tool_execution_end"
        and record["payload_public"]["payload"]["tool_call_id"]
        == parent.opaque_public_call_id
    )
    assert "call_id" not in durable_tool_end["payload"]

    expired = waiting.run.model_copy(
        update={
            "tool_batches": batches,
            "state_version": waiting.run.state_version + 1,
        }
    )
    saved = await store.cas_mutate(
        expired,
        expected_state_version=waiting.run.state_version,
        command_id="fixture-public-tool-end-won",
    )
    assert saved.outcome == "accepted"

    async def canonical_event_reader(_conversation_id, _run_id):
        return list(records.values())

    kernel.canonical_event_reader = canonical_event_reader
    emissions.clear()
    terminal = await kernel.terminalize(
        run_id,
        status="failed",
        reason="Human input deadline expired",
        lifecycle=lifecycle,
    )

    assert terminal.outcome == "failed"
    recovered_parent = terminal.run.tool_batches[0].entries[0]
    assert recovered_parent.state == "terminal"
    assert recovered_parent.public_terminal_emitted is True
    assert not any(
        event_type == "tool_execution_completed"
        and payload.get("public_call_id") == parent.opaque_public_call_id
        for event_type, payload in emissions
    )
    assert (
        sum(
            record["payload_public"]["type"] == "tool_execution_end"
            and record["payload_public"]["payload"]["tool_call_id"]
            == parent.opaque_public_call_id
            for record in records.values()
        )
        == 1
    )

    fold = RoomEventFold()
    for record in records.values():
        assert fold.apply(record), record
    room_sequence += 1
    assert fold.apply(
        {
            "room_id": terminal.run.conversation_id,
            "room_seq": room_sequence,
            "kind": "run_event",
            "ts": NOW.isoformat(),
            "payload_public": {
                "event_id": f"run-settled:{run_id}",
                "run_id": run_id,
                "seq": private_sequence + 1,
                "type": "run_settled",
                "payload": {
                    "status": "failed",
                    "started_at": terminal.run.created_at.isoformat(),
                    "settled_at": NOW.isoformat(),
                    "duration_ms": 1,
                    "failure_code": "internal_error",
                    "error_summary": "The request could not be completed.",
                },
                "correlation_id": terminal.run.client_request_id,
            },
        }
    )
    folded = fold.state(room_seq=room_sequence)["turns"][0]
    assert folded["state"] == "failed"
    assert folded["internal_turns"][0]["status"] == "error"


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", ["unknown", "misowned", "duplicate"])
async def test_terminal_preflight_rejects_contradictory_public_tool_end_before_effects(
    conflict,
):
    from execution.orchestrator.lifecycle import SessionEvent
    from execution.orchestrator.models import ToolAcceptance
    from execution.orchestrator.public_projection import PublicProjectionTranslator

    base = make_run()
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
    kernel, store, _, _ = await make_kernel([], run=run, tool_runtime=runtime)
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

    base = make_run()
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
    kernel, store, _, _ = await make_kernel([], run=run, tool_runtime=runtime)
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

    base = make_run()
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
    kernel, _, _, _ = await make_kernel([], run=run, tool_runtime=runtime)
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
    from execution.orchestrator.models import (
        AssistantMessage,
        ToolCall,
        ToolInteractionMessage,
    )

    run = make_run()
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
    kernel, store, _, _ = await make_kernel([], run=run)

    stored = await store.load(next(iter(store.runs)))
    assert stored is not None
    recovered = await kernel._ensure_tool_batch(stored, assistant)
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
        ToolInteractionMessage,
    )

    runtime = InteractionRuntime()
    runtime.model_replies["call-2"] = ToolResult(
        call_id="call-2",
        tool_name="fake_agent_pause",
        status="completed",
        content=[TextPart(text="done")],
        artifact_refs=[],
    )

    run = make_run()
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
    kernel, store, _, _ = await make_kernel([], run=run, tool_runtime=runtime)
    stored = await store.load(run.run_id)
    assert stored is not None

    result = await kernel._execute_tool_batch(
        stored, assistant, signal=NeverCancelled(), lifecycle=None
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


@pytest.mark.asyncio
async def test_surface_agent_questions_publishes_and_emits_forwarded_to_user():
    from unittest.mock import AsyncMock

    from execution.orchestrator.models import ToolObservation

    runtime = InteractionRuntime()
    runtime.suspensions["call-1"] = _interaction_suspension("call-1")
    kernel, store, _, _ = await make_kernel(
        [
            tool_events(("call-1", "fake_agent_pause", '{"status":"input_required"}')),
            tool_events(
                (
                    "call-2",
                    "surface_agent_questions",
                    "{}",
                )
            ),
            final_events("done"),
        ],
        tool_runtime=runtime,
        supervisor_hitl=AsyncMock(),
    )
    events: list[tuple[str, dict[str, object]]] = []

    async def lifecycle(event_type, _run, payload):
        events.append((event_type, payload))

    result = await kernel.run(
        next(iter(store.runs)), signal=NeverCancelled(), lifecycle=lifecycle
    )

    assert result.outcome == "awaiting_user"
    assert runtime.published == [("parent-1", "interaction-1")]

    decisions = _decision_payloads(events)
    forwarded = [d for d in decisions if d["decision"] == "forwarded_to_user"]
    assert len(forwarded) == 1
    assert forwarded[0]["agent_label"] == "fake_agent_pause"
    assert forwarded[0]["question_summary"] == "Which cloud provider?"
    public_event_text = repr(events)
    assert "prs_" not in public_event_text
    assert "interaction-1" not in public_event_text
    assert "parent-1" not in public_event_text

    surface = [
        entry
        for batch in result.run.tool_batches
        for entry in batch.entries
        if entry.call_id == "call-2"
    ][0]
    assert surface.state == "input_required"
    assert surface.presented is False
    assert surface.surface_for_call_record_id == "parent-1"
    assert surface.interaction_id == "interaction-1"

    # The user's answer flows through the parent continuation; observing the
    # parent terminal result must close the surface entry and resume the Run.
    answer = ToolObservation(
        observation_id="answer-1",
        invocation_id="call-1",
        outcome=ToolResult(
            call_id="call-1",
            tool_name="fake_agent_pause",
            status="completed",
            content=[TextPart(text="thanks")],
            artifact_refs=[],
        ),
        observed_at=NOW,
    )
    resumed = await kernel.observe_tool(
        next(iter(store.runs)), answer, signal=NeverCancelled(), lifecycle=None
    )
    assert resumed.outcome == "final_answer"
    parent = [
        entry
        for batch in resumed.run.tool_batches
        for entry in batch.entries
        if entry.call_id == "call-1"
    ][0]
    assert parent.state == "terminal"
    surface = [
        entry
        for batch in resumed.run.tool_batches
        for entry in batch.entries
        if entry.call_id == "call-2"
    ][0]
    assert surface.state == "terminal"
    assert surface.buffered_terminal_result is not None


@pytest.mark.asyncio
async def test_cross_batch_hitl_answer_restart_closes_latest_message_and_folds():  # noqa: C901
    from unittest.mock import AsyncMock

    from delivery.snapshot import RoomEventFold
    from execution.orchestrator.kernel import OrchestratorKernel
    from execution.orchestrator.lifecycle import SessionEvent
    from execution.orchestrator.models import ToolObservation
    from execution.orchestrator.public_projection import PublicProjectionTranslator

    runtime = InteractionRuntime()
    runtime.suspensions["call-1"] = _interaction_suspension("call-1").model_copy(
        update={
            "questions": [
                ToolInteractionQuestion(
                    question_id="security_training",
                    prompt="Has security training been rolled out?",
                    answer_kind="text",
                ),
                ToolInteractionQuestion(
                    question_id="cloud_providers",
                    prompt="Which cloud providers are used?",
                    answer_kind="text",
                ),
            ]
        }
    )
    kernel, store, _, _ = await make_kernel(
        [
            tool_events(("call-1", "fake_agent_pause", '{"status":"input_required"}')),
            tool_events(("call-2", "surface_agent_questions", "{}")),
            final_events("placement complete"),
        ],
        tool_runtime=runtime,
        supervisor_hitl=AsyncMock(),
    )
    run_id = next(iter(store.runs))
    initial_run = await store.load(run_id)
    assert initial_run is not None

    translator = PublicProjectionTranslator()
    records_by_id: dict[str, dict[str, object]] = {}
    emission_attempts: dict[str, int] = {}
    private_sequence = 0
    room_sequence = 0
    crash_tool_end = True
    crash_turn_end = True
    cross_turn_id: str | None = None

    class SimulatedRestart(RuntimeError):
        pass

    def append_record(event_id: str, record: dict[str, object]) -> None:
        nonlocal room_sequence
        emission_attempts[event_id] = emission_attempts.get(event_id, 0) + 1
        if event_id in records_by_id:
            return
        room_sequence += 1
        records_by_id[event_id] = {**record, "room_seq": room_sequence}

    async def lifecycle(event_type, run, payload):
        nonlocal private_sequence, crash_tool_end, crash_turn_end
        private_sequence += 1
        projected = translator.translate(
            SessionEvent(
                event_type=event_type,
                session_id=run.session_id,
                run_id=run.run_id,
                causation_id=run.request.user_message_id,
                sequence=private_sequence,
                timestamp=NOW,
                payload=payload,
                conversation_id=run.conversation_id,
                user_message_id=run.request.user_message_id,
                client_request_id=run.client_request_id,
            ),
            catalog=run.tool_catalog,
        )
        if projected is not None:
            append_record(
                projected.event_id,
                {
                    "room_id": run.conversation_id,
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
                },
            )
        if (
            crash_tool_end
            and event_type == "tool_execution_completed"
            and payload.get("internal_turn_id") == cross_turn_id
        ):
            crash_tool_end = False
            raise SimulatedRestart("after durable Tool end, before private checkpoint")
        if (
            crash_turn_end
            and event_type == "turn_completed"
            and payload.get("internal_turn_id") == cross_turn_id
        ):
            crash_turn_end = False
            raise SimulatedRestart("after durable turn_end, before private checkpoint")

    async def append_run_event(kind: str, payload: dict[str, object]) -> None:
        nonlocal private_sequence
        private_sequence += 1
        event_id = f"public:{run_id}:{kind}:fixture"
        append_record(
            event_id,
            {
                "room_id": initial_run.conversation_id,
                "kind": "run_event",
                "ts": NOW.isoformat(),
                "payload_public": {
                    "event_id": event_id,
                    "run_id": run_id,
                    "seq": private_sequence,
                    "type": kind,
                    "payload": payload,
                    "correlation_id": initial_run.client_request_id,
                },
            },
        )

    def append_hitl_event(
        kind: str, *, request_id: str, interaction_id: str, index: int
    ) -> None:
        event_id = f"{kind}:{interaction_id}:{request_id}"
        payload: dict[str, object] = {
            "request_id": request_id,
            "message_id": f"orchestrator:{run_id}:inv_parent",
            "source": "agent",
            "interaction_id": interaction_id,
            "question_index": index,
            "question_count": 2,
            "run_id": run_id,
            "related_user_message_id": initial_run.request.user_message_id,
            "client_request_id": initial_run.client_request_id,
        }
        if kind == "hitl_request":
            payload.update(
                {
                    "prompt": request_id.replace("_", " "),
                    "prompt_type": "text",
                }
            )
        else:
            payload.update(
                {
                    "status": "responded",
                    "answer_ref": f"answer-{request_id}",
                }
            )
        append_record(
            event_id,
            {
                "room_id": initial_run.conversation_id,
                "kind": kind,
                "ts": NOW.isoformat(),
                "payload_public": payload,
            },
        )

    await lifecycle("run_started", initial_run, {"mode": "ultimate"})
    waiting = await kernel.run(run_id, signal=NeverCancelled(), lifecycle=lifecycle)
    assert waiting.outcome == "awaiting_user"
    turn_ids = {
        batch.internal_turn_id
        for batch in waiting.run.tool_batches
        if batch.internal_turn_id is not None
    }
    assert len(turn_ids) == 1
    cross_turn_id = next(iter(turn_ids))
    parent_batch, surface_batch = waiting.run.tool_batches
    assert parent_batch.assistant_message_id != surface_batch.assistant_message_id

    interaction_id = "cyber-broker:typed-questions"
    for index, request_id in enumerate(("security_training", "cloud_providers")):
        append_hitl_event(
            "hitl_request",
            request_id=request_id,
            interaction_id=interaction_id,
            index=index,
        )
    await append_run_event(
        "run_waiting_input",
        {
            "interaction_id": interaction_id,
            "request_ids": ["security_training", "cloud_providers"],
            "requested_at": NOW.isoformat(),
        },
    )
    for index, request_id in enumerate(("security_training", "cloud_providers")):
        append_hitl_event(
            "hitl_response",
            request_id=request_id,
            interaction_id=interaction_id,
            index=index,
        )
    await append_run_event(
        "run_resumed",
        {
            "interaction_id": interaction_id,
            "resolved_request_ids": ["security_training", "cloud_providers"],
            "resumed_at": NOW.isoformat(),
        },
    )

    real_publish = kernel._publish_checkpointed_tool_terminals

    async def crash_before_public_terminals(*args, **kwargs):
        raise SimulatedRestart("after answer checkpoint, before public Tool ends")

    kernel._publish_checkpointed_tool_terminals = crash_before_public_terminals  # type: ignore[method-assign]
    answer = ToolObservation(
        observation_id="typed-answer-terminal",
        invocation_id="call-1",
        outcome=ToolResult(
            call_id="call-1",
            tool_name="fake_agent_pause",
            status="completed",
            content=[TextPart(text="draft revision 2")],
            artifact_refs=[],
        ),
        observed_at=NOW,
    )
    with pytest.raises(SimulatedRestart, match="after answer checkpoint"):
        await kernel.observe_tool(
            run_id, answer, signal=NeverCancelled(), lifecycle=lifecycle
        )
    kernel._publish_checkpointed_tool_terminals = real_publish  # type: ignore[method-assign]
    checkpointed = await store.load(run_id)
    assert checkpointed is not None
    assert all(
        entry.state == "terminal"
        for batch in checkpointed.tool_batches
        for entry in batch.entries
    )

    async def read_canonical_events(_conversation_id: str, _run_id: str):
        return list(records_by_id.values())

    def restarted_kernel() -> OrchestratorKernel:
        return OrchestratorKernel(
            model_loop=model_loop_for,
            run_store=store,
            model_runtime=kernel.model_runtime,
            tool_runtime=kernel.tool_runtime,
            tool_catalog=kernel.tool_catalog,
            context_compiler=kernel.context_compiler,
            budget_policy=kernel.budget_policy,
            projection_driver=kernel.projection_driver,
            clock=kernel.clock,
            id_factory=kernel.id_factory,
            supervisor_hitl=kernel.supervisor_hitl,
            canonical_event_reader=read_canonical_events,
        )

    completed = None
    restart_count = 0
    while completed is None:
        restart_count += 1
        assert restart_count <= 3
        try:
            completed = await restarted_kernel().run(
                run_id, signal=NeverCancelled(), lifecycle=lifecycle
            )
        except SimulatedRestart:
            continue
    assert restart_count == 3
    assert completed.outcome == "final_answer"

    final_message_id = completed.run.proposed_final_message_id
    assert final_message_id is not None
    append_record(
        f"agent_response:{final_message_id}",
        {
            "room_id": completed.run.conversation_id,
            "kind": "agent_response",
            "ts": NOW.isoformat(),
            "payload_public": {
                "message_id": final_message_id,
                "content": "placement complete",
                "client_request_id": completed.run.client_request_id,
                "related_message_id": completed.run.request.user_message_id,
            },
        },
    )
    await append_run_event(
        "run_settled",
        {
            "status": "completed",
            "started_at": completed.run.created_at.isoformat(),
            "settled_at": completed.run.updated_at.isoformat(),
            "duration_ms": 0,
            "final_message_id": final_message_id,
        },
    )

    projected = [
        record["payload_public"]
        for record in records_by_id.values()
        if record["kind"] == "run_event"
    ]
    cross_turn_ends = [
        event
        for event in projected
        if event["type"] == "turn_end"
        and event["payload"].get("internal_turn_id") == cross_turn_id
    ]
    assert len(cross_turn_ends) == 1
    assert cross_turn_ends[0]["payload"]["message_id"] == (
        surface_batch.assistant_message_id
    )
    assert cross_turn_ends[0]["payload"]["tool_call_ids"] == [
        parent_batch.entries[0].opaque_public_call_id,
        surface_batch.entries[0].opaque_public_call_id,
    ]
    cross_tool_ends = [
        event
        for event in projected
        if event["type"] == "tool_execution_end"
        and event["payload"].get("internal_turn_id") == cross_turn_id
    ]
    assert len(cross_tool_ends) == 2
    retried_end_id = next(
        event["event_id"]
        for event in cross_tool_ends
        if event["payload"]["tool_call_id"]
        == parent_batch.entries[0].opaque_public_call_id
    )
    assert emission_attempts[retried_end_id] == 2
    assert len(records_by_id) == len(set(records_by_id))

    fold = RoomEventFold()
    for record in records_by_id.values():
        assert fold.apply(record), (record, fold.state(room_seq=room_sequence))
    state = fold.state(room_seq=room_sequence)
    turn = state["turns"][0]
    assert turn["state"] == "completed"
    assert turn["active_interaction_id"] is None
    interaction = next(
        item
        for item in turn["hitl_interactions"]
        if item["interaction_id"] == interaction_id
    )
    assert interaction["state"] == "resumed"
    assert [request["status"] for request in interaction["requests"]] == [
        "responded",
        "responded",
    ]


@pytest.mark.asyncio
async def test_follow_up_interaction_gets_fresh_model_first_presentation():
    from unittest.mock import AsyncMock

    from execution.orchestrator.models import ToolObservation

    runtime = InteractionRuntime()
    runtime.suspensions["call-1"] = _interaction_suspension("call-1")
    kernel, store, _, _ = await make_kernel(
        [
            tool_events(("call-1", "fake_agent_pause", '{"status":"input_required"}')),
            tool_events(("call-2", "surface_agent_questions", "{}")),
            tool_events(("call-3", "surface_agent_questions", "{}")),
        ],
        tool_runtime=runtime,
        supervisor_hitl=AsyncMock(),
    )
    run_id = next(iter(store.runs))

    first = await kernel.run(run_id, signal=NeverCancelled(), lifecycle=None)
    assert first.outcome == "awaiting_user"
    first_parent = next(
        entry
        for batch in first.run.tool_batches
        for entry in batch.entries
        if entry.call_id == "call-1"
    )
    first_presentation = first_parent.presentation_id

    follow_up = ToolObservation(
        observation_id="follow-up-2",
        invocation_id="call-1",
        outcome=_interaction_suspension(
            "call-1",
            interaction_id="interaction-2",
            fingerprint="fp-2",
            prompt="Which region?",
        ),
        observed_at=NOW,
    )
    second = await kernel.observe_tool(
        run_id, follow_up, signal=NeverCancelled(), lifecycle=None
    )

    assert second.outcome == "awaiting_user"
    assert runtime.published == [
        ("parent-1", "interaction-1"),
        ("parent-1", "interaction-2"),
    ]
    parent = next(
        entry
        for batch in second.run.tool_batches
        for entry in batch.entries
        if entry.call_id == "call-1"
    )
    assert parent.interaction_id == "interaction-2"
    assert parent.presentation_id is not None
    assert parent.presentation_id != first_presentation
    surfaces = {
        entry.call_id: entry
        for batch in second.run.tool_batches
        for entry in batch.entries
        if entry.surface_for_call_record_id == "parent-1"
    }
    assert surfaces["call-2"].state == "terminal"
    assert surfaces["call-3"].state == "input_required"
    interaction_messages = [
        message
        for message in second.run.transcript
        if isinstance(message, ToolInteractionMessage)
    ]
    assert [message.interaction_id for message in interaction_messages] == [
        "interaction-1",
        "interaction-2",
    ]


@pytest.mark.asyncio
async def test_real_continuation_ingress_preserves_follow_up_for_kernel_surface():
    from execution.orchestrator.a2a_runtime.ingress import A2AObservationProcessor
    from execution.orchestrator.a2a_runtime.models import (
        A2ADispatchReceipt,
        NormalizedA2AObservation,
    )
    from tests.test_orchestrator_a2a_hitl_recovery_auth import (
        Dispatch,
        questionnaire_answers,
        questionnaire_spec,
        setup_waiting,
    )

    second_spec = questionnaire_spec("interaction-2")
    dispatch = Dispatch()
    coordinator, ledger, hitl, _, dispatch, call, route = await setup_waiting(
        dispatch=dispatch
    )
    current = await ledger.load_by_record_id(call.call_record_id)
    assert current is not None
    dispatch.interaction_receipt = A2ADispatchReceipt(
        outcome="interaction",
        task_id=current.a2a_task_id,
        context_id=current.a2a_context_id,
        interaction_observation=NormalizedA2AObservation(
            observation_id="obs-real-second-round",
            call_record_id=current.call_record_id,
            source_kind="direct",
            source_identity="direct:endpoint:task-1:input_required:real-second",
            binding_scope=current.endpoint_scope_digest,
            event_kind="input_required",
            observed_at=NOW,
            task_id=current.a2a_task_id,
            context_id=current.a2a_context_id,
            agent_id=current.agent_id,
            content=[],
            artifact_refs=[],
            interaction_spec=second_spec.model_dump(mode="json"),
        ),
    )

    runtime = InteractionRuntime()
    runtime.suspensions["call-1"] = _interaction_suspension(
        "call-1",
        call_record_id=call.call_record_id,
        interaction_id="interaction-1",
        fingerprint=current.interaction_fingerprint or "",
        prompt="Which option?",
    )
    real_publish = runtime.publish_parked_interaction

    async def publish_exact_interaction(
        *, call_record_id: str, interaction_id: str
    ) -> None:
        await real_publish(call_record_id=call_record_id, interaction_id=interaction_id)
        assert await hitl.publish(interaction_id, call_record_id=call_record_id) in {
            "accepted",
            "replayed",
        }

    runtime.publish_parked_interaction = publish_exact_interaction  # type: ignore[method-assign]
    kernel, store, _, _ = await make_kernel(
        [
            tool_events(("call-1", "fake_agent_pause", '{"status":"input_required"}')),
            tool_events(("call-2", "surface_agent_questions", "{}")),
            tool_events(("call-3", "surface_agent_questions", "{}")),
        ],
        tool_runtime=runtime,
        supervisor_hitl=object(),
    )
    run_id = next(iter(store.runs))
    first = await kernel.run(run_id, signal=NeverCancelled(), lifecycle=None)
    assert first.outcome == "awaiting_user"
    first_parent = next(
        entry
        for batch in first.run.tool_batches
        for entry in batch.entries
        if entry.call_id == "call-1"
    )
    first_presentation = first_parent.presentation_id

    assert (
        await coordinator.resume(
            call_record_id=call.call_record_id,
            interaction_id="interaction-1",
            interaction_revision=1,
            route_fingerprint=route.fingerprint,
            answers=questionnaire_answers(),
            authenticated_answerer_id="user-1",
        )
        == "input_required"
    )
    first_command = dispatch.commands[0]
    second_record = await ledger.load_by_record_id(call.call_record_id)
    assert second_record is not None
    assert second_record.pending_interaction_id == "interaction-2"
    assert await hitl.get_published_interactions(call.conversation_id) == []

    class Artifacts:
        async def materialize(self, *args, **kwargs):
            return []

        async def materialize_inbound_artifacts(self, **kwargs):
            return list(kwargs["artifact_refs"])

    class Checkpoints:
        async def is_suspension_checkpointed(self, _run_id, _invocation_id, status):
            return status == "input_required"

        async def is_acceptance_checkpointed(self, *args):
            return True

    class Outcomes:
        processed = False

        async def is_run_terminal(self, *args):
            return False

        # The Run is never running here: both answers are False.
        is_run_running = is_run_terminal

        async def has_processed_observation(self, *args):
            return self.processed

        async def is_outcome_checkpointed(self, *args):
            return self.processed

    outcomes = Outcomes()
    delivered = []

    class KernelSink:
        async def deliver(self, delivered_run_id, observation):
            assert delivered_run_id == run_id
            delivered.append(observation)
            result = await kernel.observe_tool(
                delivered_run_id,
                observation,
                signal=NeverCancelled(),
                lifecycle=None,
            )
            assert result.outcome == "awaiting_user"
            outcomes.processed = True

    ingress = coordinator.observations
    processor = A2AObservationProcessor(
        inbox=ingress.inbox,
        conflicts=ingress.conflicts,
        ledger=ledger,
        room_epochs=coordinator.room_epochs,
        artifacts=Artifacts(),
        hitl=hitl,
        sink=KernelSink(),
        checkpoint_reader=Checkpoints(),
        outcome_reader=outcomes,
        observations=ingress,
    )
    assert await processor.process("obs-real-second-round") == "accepted"
    assert len(delivered) == 1
    suspension = delivered[0].outcome
    assert suspension.call_record_id == call.call_record_id
    assert suspension.interaction_id == "interaction-2"
    assert suspension.interaction_fingerprint == second_record.interaction_fingerprint
    assert [question.question_id for question in suspension.questions] == ["q1"]

    surfaced = await store.load(run_id)
    parent = next(
        entry
        for batch in surfaced.tool_batches
        for entry in batch.entries
        if entry.call_id == "call-1"
    )
    assert parent.interaction_id == "interaction-2"
    assert parent.presentation_id is not None
    assert parent.presentation_id != first_presentation
    assert [
        interaction.interaction_id
        for interaction, _route, _fingerprint in await hitl.get_published_interactions(
            call.conversation_id
        )
    ] == ["interaction-2"]

    dispatch.interaction_receipt = None
    second_stored = hitl.read_interaction_for_test("interaction-2")
    assert second_stored is not None
    second_state = await coordinator.resume(
        call_record_id=call.call_record_id,
        interaction_id="interaction-2",
        interaction_revision=1,
        route_fingerprint=second_stored[1].fingerprint,
        answers=questionnaire_answers(),
        authenticated_answerer_id="user-1",
    )
    final = await ledger.load_by_record_id(call.call_record_id)
    assert final is not None
    assert second_state == final.state == "working"
    assert len(dispatch.commands) == 2
    assert dispatch.commands[1].command_id != first_command.command_id
    assert dispatch.commands[1].task_id == first_command.task_id == "task-1"
    assert dispatch.commands[1].context_id == first_command.context_id == "context-1"


@pytest.mark.asyncio
async def test_surface_agent_questions_unknown_interaction_rejected():
    from unittest.mock import AsyncMock

    runtime = InteractionRuntime()
    runtime.suspensions["call-1"] = _interaction_suspension("call-1")
    kernel, store, _, _ = await make_kernel(
        [
            tool_events(("call-1", "fake_agent_pause", '{"status":"input_required"}')),
            tool_events(
                ("call-2", "surface_agent_questions", '{"presentation_id":"missing"}')
            ),
            final_events("done"),
        ],
        tool_runtime=runtime,
        supervisor_hitl=AsyncMock(),
    )

    result = await kernel.run(
        next(iter(store.runs)), signal=NeverCancelled(), lifecycle=None
    )

    surface = [
        entry
        for batch in result.run.tool_batches
        for entry in batch.entries
        if entry.call_id == "call-2"
    ][0]
    assert surface.state == "terminal"
    assert surface.buffered_terminal_result is not None
    assert surface.buffered_terminal_result.error_code == "invalid_tool_call"
    # The surface tool did not publish the unknown target; the later no-tool
    # answer closes the real parked parent without exposing it.


@pytest.mark.asyncio
async def test_request_user_input_placeholder_choices_rejected():
    from unittest.mock import AsyncMock

    supervisor_hitl = AsyncMock()
    runtime = InteractionRuntime()
    runtime.suspensions["call-1"] = _interaction_suspension("call-1")
    kernel, store, _, _ = await make_kernel(
        [
            tool_events(("call-1", "fake_agent_pause", '{"status":"input_required"}')),
            tool_events(
                (
                    "call-2",
                    "request_user_input",
                    '{"question":"Which one?","choices":["Training: yes; Cloud: ...","Other / partial"]}',
                )
            ),
            final_events("done"),
        ],
        tool_runtime=runtime,
        supervisor_hitl=supervisor_hitl,
    )

    result = await kernel.run(
        next(iter(store.runs)), signal=NeverCancelled(), lifecycle=None
    )

    # Placeholder choices are rejected as an invalid declaration; the supervisor
    # HITL port is never called and the Run can continue to a final answer.
    supervisor_hitl.assert_not_awaited()
    ask = [
        entry
        for batch in result.run.tool_batches
        for entry in batch.entries
        if entry.call_id == "call-2"
    ][0]
    assert ask.state == "terminal"
    assert ask.buffered_terminal_result is not None
    assert ask.buffered_terminal_result.error_code == "invalid_tool_call"


@pytest.mark.asyncio
async def test_request_user_input_rejected_while_agent_questions_pending():
    from unittest.mock import AsyncMock

    supervisor_hitl = AsyncMock()
    runtime = InteractionRuntime()
    runtime.suspensions["call-1"] = _interaction_suspension("call-1")
    kernel, store, _, _ = await make_kernel(
        [
            tool_events(("call-1", "fake_agent_pause", '{"status":"input_required"}')),
            tool_events(
                (
                    "call-2",
                    "request_user_input",
                    '{"question":"Please reply with both answers."}',
                )
            ),
            final_events("done"),
        ],
        tool_runtime=runtime,
        supervisor_hitl=supervisor_hitl,
    )
    events: list[tuple[str, dict[str, object]]] = []

    async def lifecycle(event_type, _run, payload):
        events.append((event_type, payload))

    result = await kernel.run(
        next(iter(store.runs)), signal=NeverCancelled(), lifecycle=lifecycle
    )

    # A composed single-question ask is rejected while the Agent's questions
    # are parked; the supervisor HITL port is never reached.
    supervisor_hitl.assert_not_awaited()
    ask = [
        entry
        for batch in result.run.tool_batches
        for entry in batch.entries
        if entry.call_id == "call-2"
    ][0]
    assert ask.state == "terminal"
    assert ask.buffered_terminal_result is not None
    assert ask.buffered_terminal_result.error_code == "invalid_tool_call"

    # No public tool row was opened for the rejected declaration.
    started_calls = [
        payload.get("call_id")
        for event_type, payload in events
        if event_type == "tool_execution_started"
    ]
    assert "call-2" not in started_calls

    # The invalid ask does not publish the Agent question. The subsequent
    # no-tool answer closes the parked parent as unused.
    parent = [
        entry
        for batch in result.run.tool_batches
        for entry in batch.entries
        if entry.call_id == "call-1"
    ][0]
    assert result.outcome == "final_answer"
    assert parent.state == "terminal"
    assert parent.buffered_terminal_result is not None
    assert parent.buffered_terminal_result.error_code == "interaction_abandoned"
    assert runtime.published == []


@pytest.mark.asyncio
async def test_rejected_ask_then_surface_forward_accepted():
    from unittest.mock import AsyncMock

    supervisor_hitl = AsyncMock()
    runtime = InteractionRuntime()
    runtime.suspensions["call-1"] = _interaction_suspension("call-1")
    kernel, store, _, _ = await make_kernel(
        [
            tool_events(("call-1", "fake_agent_pause", '{"status":"input_required"}')),
            tool_events(
                (
                    "call-2",
                    "request_user_input",
                    '{"question":"Please reply with both answers."}',
                )
            ),
            tool_events(
                (
                    "call-3",
                    "surface_agent_questions",
                    "{}",
                )
            ),
            final_events("done"),
        ],
        tool_runtime=runtime,
        supervisor_hitl=supervisor_hitl,
    )
    events: list[tuple[str, dict[str, object]]] = []

    async def lifecycle(event_type, _run, payload):
        events.append((event_type, payload))

    result = await kernel.run(
        next(iter(store.runs)), signal=NeverCancelled(), lifecycle=lifecycle
    )

    # The rejected merged ask never reached the HITL port; the retry via the
    # verbatim forward tool is accepted and publishes the Agent's questions.
    supervisor_hitl.assert_not_awaited()
    assert result.outcome == "awaiting_user"
    assert runtime.published == [("parent-1", "interaction-1")]
    ask = [
        entry
        for batch in result.run.tool_batches
        for entry in batch.entries
        if entry.call_id == "call-2"
    ][0]
    assert ask.state == "terminal"
    assert ask.buffered_terminal_result.error_code == "invalid_tool_call"
    surface = [
        entry
        for batch in result.run.tool_batches
        for entry in batch.entries
        if entry.call_id == "call-3"
    ][0]
    assert surface.state == "input_required"
    assert surface.surface_for_call_record_id == "parent-1"

    decisions = _decision_payloads(events)
    assert any(d["decision"] == "forwarded_to_user" for d in decisions)
    # The rejected local declaration remains a private diagnostic. The parked
    # parent keeps one canonical internal turn open through the valid retry.
    assert len([payload for kind, payload in events if kind == "turn_started"]) == 1
    assert [payload for kind, payload in events if kind == "turn_completed"] == []
    owned_turn_ids = {
        batch.internal_turn_id
        for batch in result.run.tool_batches
        if batch.internal_turn_id is not None
    }
    assert len(owned_turn_ids) == 1

    # Exercise the production private→public translator and fail-closed
    # snapshot fold over the complete incident event stream.
    from delivery.snapshot import RoomEventFold
    from execution.orchestrator.lifecycle import SessionEvent
    from execution.orchestrator.public_projection import PublicProjectionTranslator

    translator = PublicProjectionTranslator()
    fold = RoomEventFold()
    started = translator.translate(
        SessionEvent(
            event_type="run_started",
            session_id=result.run.session_id,
            run_id=result.run.run_id,
            causation_id=result.run.request.user_message_id,
            sequence=1,
            timestamp=NOW,
            payload={"mode": "ultimate"},
            conversation_id=result.run.conversation_id,
            user_message_id=result.run.request.user_message_id,
            client_request_id=result.run.client_request_id,
        ),
        catalog=result.run.tool_catalog,
    )
    assert started is not None
    assert fold.apply(
        {
            "room_id": result.run.conversation_id,
            "room_seq": 1,
            "kind": "run_event",
            "ts": NOW.isoformat(),
            "payload_public": {
                "event_id": started.event_id,
                "run_id": started.run_id,
                "seq": started.seq,
                "type": started.kind,
                "payload": started.payload,
                "correlation_id": started.client_request_id,
            },
        }
    )
    room_seq = 1
    for sequence, (event_type, payload) in enumerate(events, start=2):
        projected = translator.translate(
            SessionEvent(
                event_type=event_type,
                session_id=result.run.session_id,
                run_id=result.run.run_id,
                causation_id=result.run.request.user_message_id,
                sequence=sequence,
                timestamp=NOW,
                payload=payload,
                conversation_id=result.run.conversation_id,
                user_message_id=result.run.request.user_message_id,
                client_request_id=result.run.client_request_id,
            ),
            catalog=result.run.tool_catalog,
        )
        if projected is None:
            continue
        room_seq += 1
        assert fold.apply(
            {
                "room_id": result.run.conversation_id,
                "room_seq": room_seq,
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
        )


@pytest.mark.asyncio
async def test_request_user_input_unaffected_without_presented_interactions():
    from unittest.mock import AsyncMock

    supervisor_hitl = AsyncMock()
    runtime = InteractionRuntime()
    kernel, store, _, _ = await make_kernel(
        [
            tool_events(("call-1", "request_user_input", '{"question":"Which city?"}')),
            final_events("done"),
        ],
        tool_runtime=runtime,
        supervisor_hitl=supervisor_hitl,
    )

    result = await kernel.run(
        next(iter(store.runs)), signal=NeverCancelled(), lifecycle=None
    )

    # With no parked Agent interaction, request_user_input behaves as today.
    assert result.outcome == "awaiting_user"
    supervisor_hitl.assert_awaited_once()


@pytest.mark.asyncio
async def test_placeholder_ask_rejection_leaves_no_open_tool_row():
    from unittest.mock import AsyncMock

    supervisor_hitl = AsyncMock()
    runtime = InteractionRuntime()
    runtime.suspensions["call-1"] = _interaction_suspension("call-1")
    kernel, store, _, _ = await make_kernel(
        [
            tool_events(("call-1", "fake_agent_pause", '{"status":"input_required"}')),
            tool_events(
                (
                    "call-2",
                    "request_user_input",
                    '{"question":"Which one?","choices":["Training: yes; Cloud: ...","Other / partial"]}',
                )
            ),
            final_events("done"),
        ],
        tool_runtime=runtime,
        supervisor_hitl=supervisor_hitl,
    )
    events: list[tuple[str, dict[str, object]]] = []

    async def lifecycle(event_type, _run, payload):
        events.append((event_type, payload))

    result = await kernel.run(
        next(iter(store.runs)), signal=NeverCancelled(), lifecycle=lifecycle
    )

    supervisor_hitl.assert_not_awaited()
    # The rejected declaration never opens a public tool row, so the fold's
    # turn_end inventory (open_calls) can close without a phantom "running" ask.
    started_calls = [
        payload.get("call_id")
        for event_type, payload in events
        if event_type == "tool_execution_started"
    ]
    assert "call-2" not in started_calls

    ask = [
        entry
        for batch in result.run.tool_batches
        for entry in batch.entries
        if entry.call_id == "call-2"
    ][0]
    assert ask.state == "terminal"
    assert ask.buffered_terminal_result is not None
    assert ask.buffered_terminal_result.error_code == "invalid_tool_call"


@pytest.mark.asyncio
async def test_surface_unknown_interaction_rejection_leaves_no_open_tool_row():
    from unittest.mock import AsyncMock

    runtime = InteractionRuntime()
    runtime.suspensions["call-1"] = _interaction_suspension("call-1")
    kernel, store, _, _ = await make_kernel(
        [
            tool_events(("call-1", "fake_agent_pause", '{"status":"input_required"}')),
            tool_events(
                ("call-2", "surface_agent_questions", '{"presentation_id":"missing"}')
            ),
            final_events("done"),
        ],
        tool_runtime=runtime,
        supervisor_hitl=AsyncMock(),
    )
    events: list[tuple[str, dict[str, object]]] = []

    async def lifecycle(event_type, _run, payload):
        events.append((event_type, payload))

    result = await kernel.run(
        next(iter(store.runs)), signal=NeverCancelled(), lifecycle=lifecycle
    )

    # The unknown target was never forwarded, and no implicit publication
    # exposes the real parked parent.
    assert ("parent-1", "missing") not in runtime.published
    started_calls = [
        payload.get("call_id")
        for event_type, payload in events
        if event_type == "tool_execution_started"
    ]
    assert "call-2" not in started_calls

    surface = [
        entry
        for batch in result.run.tool_batches
        for entry in batch.entries
        if entry.call_id == "call-2"
    ][0]
    assert surface.state == "terminal"
    assert surface.buffered_terminal_result is not None
    assert surface.buffered_terminal_result.error_code == "invalid_tool_call"


@pytest.mark.asyncio
async def test_surface_publication_failure_leaves_no_open_tool_row():
    from unittest.mock import AsyncMock

    runtime = InteractionRuntime()
    runtime.suspensions["call-1"] = _interaction_suspension("call-1")

    async def fail_publish(*, call_record_id, interaction_id):
        raise InvalidParkedInteractionTarget("publication rejected")

    runtime.publish_parked_interaction = fail_publish  # type: ignore[method-assign]

    kernel, store, _, _ = await make_kernel(
        [
            tool_events(("call-1", "fake_agent_pause", '{"status":"input_required"}')),
            tool_events(
                (
                    "call-2",
                    "surface_agent_questions",
                    "{}",
                )
            ),
            final_events("done"),
        ],
        tool_runtime=runtime,
        supervisor_hitl=AsyncMock(),
    )
    events: list[tuple[str, dict[str, object]]] = []

    async def lifecycle(event_type, _run, payload):
        events.append((event_type, payload))

    result = await kernel.run(
        next(iter(store.runs)), signal=NeverCancelled(), lifecycle=lifecycle
    )

    started_calls = [
        payload.get("call_id")
        for event_type, payload in events
        if event_type == "tool_execution_started"
    ]
    assert "call-2" not in started_calls

    surface = [
        entry
        for batch in result.run.tool_batches
        for entry in batch.entries
        if entry.call_id == "call-2"
    ][0]
    assert surface.state == "terminal"
    assert surface.buffered_terminal_result is not None
    assert surface.buffered_terminal_result.error_code == "surface_publication_failed"


# -- A chat Run stored by an earlier version --------------------------------------


def _chat_run():
    """A stored Run of chat's old model loop."""
    run = make_run()
    profile = run.profile.model_copy(update={"profile_id": "ultimate"})
    return run.model_copy(update={"profile": profile})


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
    kernel, store, _, _, history, run_id = await make_passthrough_kernel(
        runtime=runtime
    )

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
