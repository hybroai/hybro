from __future__ import annotations

import inspect
from datetime import UTC, datetime

import pytest
from pydantic import TypeAdapter, ValidationError

from chat.orchestrator.contracts.ports import ModelRuntime
from execution.adapters.hitl import HITLApplicationStore
from execution.orchestrator import (
    ORCHESTRATOR_COLLECTIONS,
    TOOL_RESULT_STATUSES,
    ArtifactRefPart,
    AssistantMessage,
    BudgetState,
    DataPart,
    OrchestratorEvent,
    OrchestratorRunState,
    OrchestratorRunStore,
    ProfileConfiguration,
    SessionNotice,
    TextPart,
    ToolCall,
    ToolCatalog,
    ToolResult,
    ToolRuntime,
    UsageRecord,
    UserMessage,
    evaluate_event_append,
    validate_tool_result_correlation,
)
from execution.orchestrator.a2a_runtime.ingress import InvocationOutcomeCheckpointReader
from execution.orchestrator.a2a_runtime.models import AGENT_CALL_STATES
from execution.orchestrator.a2a_runtime.ports import HITLApplicationPort
from execution.orchestrator.models import (
    AgentMessage,
    ToolInteractionMessage,
    ToolInteractionQuestion,
    ToolResultMessage,
)
from execution.orchestrator.transcript import unresolved_call_ids

NOW = datetime(2026, 3, 12, tzinfo=UTC)


def profile_config(profile_id: str = "fast") -> ProfileConfiguration:
    return ProfileConfiguration(
        profile_id=profile_id,
        max_model_turns=3,
        grace_model_turns=1,
        max_agent_calls=2,
        max_parallel_calls=1,
        max_transport_retries_per_call=2,
        max_compactions=1,
        deadline_seconds=60,
        initial_routing="explicit_agent_first",
        tool_execution="sequential",
        finalization="light",
    )


def test_message_and_content_discriminated_unions_round_trip():
    messages = [
        UserMessage(
            message_id="user-1",
            content=[TextPart(text="hello"), DataPart(data={"n": 1})],
            created_at=NOW,
        ),
        AssistantMessage(
            message_id="assistant-1",
            content=[ArtifactRefPart(artifact_ref="artifact-1")],
            tool_calls=[],
            finish_reason="stop",
            usage=UsageRecord(input_tokens=2, output_tokens=3),
            created_at=NOW,
        ),
        SessionNotice(
            notice_id="notice-1", code="wrap_up", content="finish now", created_at=NOW
        ),
    ]

    adapter = TypeAdapter(list[AgentMessage])
    restored = adapter.validate_json(adapter.dump_json(messages))

    assert [message.kind for message in restored] == [
        "user",
        "assistant",
        "session_notice",
    ]
    assert isinstance(restored[0].content[1], DataPart)


def test_tool_status_inventory_and_result_correlation_are_complete():
    assert TOOL_RESULT_STATUSES == {
        "completed",
        "failed",
        "canceled",
        "rejected",
        "expired",
    }
    assert len(AGENT_CALL_STATES) == 15
    call = ToolCall(call_id="call-1", tool_name="agent", arguments={})
    result = ToolResult(
        call_id="call-1",
        tool_name="agent",
        status="completed",
        content=[],
        artifact_refs=[],
    )
    validate_tool_result_correlation(call, result)
    with pytest.raises(ValueError, match="correlate"):
        validate_tool_result_correlation(
            call, result.model_copy(update={"call_id": "other"})
        )


def test_run_schema_version_and_budget_values_are_rejected_early():
    with pytest.raises(ValidationError):
        OrchestratorRunState.model_validate({"schema_version": 2})
    with pytest.raises(ValidationError):
        UsageRecord(input_tokens=-1)
    with pytest.raises(ValidationError):
        BudgetState(deadline_at=NOW, grace_turns_used=-1)
    invalid_profile = profile_config().model_dump()
    invalid_profile["max_parallel_calls"] = 5
    with pytest.raises(ValidationError):
        ProfileConfiguration.model_validate(invalid_profile)
    invalid_profile = profile_config().model_dump()
    invalid_profile["grace_model_turns"] = -1
    with pytest.raises(ValidationError):
        ProfileConfiguration.model_validate(invalid_profile)


def event(event_id: str, sequence: int, state_version: int = 1) -> OrchestratorEvent:
    return OrchestratorEvent(
        event_id=event_id,
        event_type="turn_started",
        session_id="room-1",
        run_id="run-1",
        conversation_id="room-1",
        room_epoch=1,
        sequence=sequence,
        state_version=state_version,
        causation_id=f"command-{sequence}",
        payload={},
        created_at=NOW,
    )


def test_event_envelope_ordering_and_idempotency():
    first = event("event-1", 1)
    second = event("event-2", 2, 2)

    assert evaluate_event_append([], first).outcome == "accepted"
    assert evaluate_event_append([first], first).outcome == "replayed"
    assert evaluate_event_append([first], second).outcome == "accepted"
    assert evaluate_event_append([first], event("event-3", 3)).outcome == "conflict"


def test_protocols_are_narrow_and_explicit():
    expected = {
        ModelRuntime: {"stream_turn"},
        ToolRuntime: {
            "accept",
            "execute",
            "dispatch_model_reply",
            "record_client_question",
            "is_interaction_published",
            "read_pending_interaction",
            "publish_parked_interaction",
            "abandon_parked_interaction",
        },
        ToolCatalog: {"list_tools", "resolve"},
        HITLApplicationPort: {
            "create_or_replay",
            "activate",
            "abandon",
            "read_interaction",
            "read_stored_interaction",
            "get_eligible_interactions",
            "get_published_interactions",
            "list_by_run_ids",
            "is_published",
            "abandonment",
            "publish",
            "read_answers",
            "read_answer_record",
            "answer",
        },
        HITLApplicationStore: {
            "ensure_interaction",
            "load_interaction",
            "get_eligible_interactions",
            "get_published_interactions",
            "list_by_run_ids",
            "mark_eligible",
            "mark_published",
            "abandon",
            "load_answer",
            "ensure_answer",
        },
        InvocationOutcomeCheckpointReader: {
            "is_outcome_checkpointed",
            "has_processed_observation",
            "is_run_terminal",
            "is_run_running",
        },
        OrchestratorRunStore: {
            "create",
            "load",
            "cas_mutate",
            "request_cancellation",
            "repair_canceling_recovery",
            "claim_recovery",
            "schedule_recovery",
            "renew_recovery",
            "release_recovery",
            "list_due_runs",
            "list_open_model_loop_runs",
            "claim_projection_intent",
            "complete_projection_intent",
            "block_projection_intent",
            "release_projection_intent",
            "list_due_projection_intents",
            "load_step_results",
        },
    }
    for protocol, methods in expected.items():
        actual = {
            name
            for name, value in protocol.__dict__.items()
            if inspect.isfunction(value) and not name.startswith("_")
        }
        assert actual == methods


def test_recovery_and_projection_claim_ports_require_cas_version_and_lease():
    claim_recovery = inspect.signature(OrchestratorRunStore.claim_recovery).parameters
    claim_projection = inspect.signature(
        OrchestratorRunStore.claim_projection_intent
    ).parameters
    assert {"expected_state_version", "owner_id", "lease_expires_at"} <= set(
        claim_recovery
    )
    assert {"expected_state_version", "owner_id", "lease_expires_at"} <= set(
        claim_projection
    )


def test_unbound_collection_metadata_contains_required_indexes():
    collections = {item.name: item for item in ORCHESTRATOR_COLLECTIONS}
    assert set(collections) == {
        "orchestrator_runs",
        "orchestrator_run_events",
        "orchestrator_recovery_leases",
    }
    lease_indexes = {
        item.name: item for item in collections["orchestrator_recovery_leases"].indexes
    }
    assert set(lease_indexes) == {
        "orchestrator_recovery_lease_run_unique",
        "orchestrator_recovery_lease_due",
    }
    assert lease_indexes["orchestrator_recovery_lease_due"].keys == (
        ("quarantined_at", 1),
        ("next_attempt_at", 1),
        ("lease_expires_at", 1),
        ("run_id", 1),
    )
    run_names = {item.name for item in collections["orchestrator_runs"].indexes}
    assert {
        "orchestrator_run_id_unique",
        "orchestrator_active_room_model_loop_unique",
        "orchestrator_canceling_recovery",
        "orchestrator_client_request",
        "orchestrator_tool_call_id",
        "orchestrator_recovery_due",
        "orchestrator_projection_due",
    } <= run_names
    indexes = {item.name: item for item in collections["orchestrator_runs"].indexes}
    assert indexes["orchestrator_tool_call_id"].keys == (
        ("run_id", 1),
        ("tool_batches.entries.call_id", 1),
    )
    assert {
        "orchestrator_agent_call_id",
        "orchestrator_a2a_task",
        "orchestrator_a2a_context",
    }.isdisjoint(indexes)


def test_a_call_is_unresolved_until_its_result_or_its_interaction():
    call = AssistantMessage(
        message_id="assistant-1",
        content=[],
        tool_calls=[ToolCall(call_id="call-1", tool_name="echo", arguments={})],
        finish_reason="tool_calls",
        usage=None,
        created_at=NOW,
    )
    result = ToolResultMessage(
        message_id="result-1",
        call_id="call-1",
        tool_name="echo",
        status="completed",
        content=[],
        artifact_refs=[],
        is_error=False,
        created_at=NOW,
    )
    interaction = ToolInteractionMessage(
        message_id="interaction:call-1:fp",
        call_id="call-1",
        tool_name="echo",
        presentation_id="prs_123",
        interaction_id="interaction-1",
        interaction_fingerprint="fp",
        questions=[
            ToolInteractionQuestion(
                question_id="q-1",
                interaction_kind="questionnaire",
                prompt="Which provider?",
                answer_kind="text",
                required=True,
            )
        ],
        created_at=NOW,
    )

    assert unresolved_call_ids([call]) == {"call-1"}
    assert unresolved_call_ids([call, result]) == set()
    # A presented question closes the call here without using its result.
    assert unresolved_call_ids([call, interaction]) == set()
