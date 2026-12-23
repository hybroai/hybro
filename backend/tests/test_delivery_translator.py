from datetime import UTC, datetime

from common.dto import (
    AgentMessageFinal,
    HITLRequestEvent,
    HITLResolvedEvent,
    ProcessingStatusEvent,
    RunEventNotification,
)
from delivery.translator import to_sse_frame

NOW = datetime(2026, 5, 17, 12, 0, tzinfo=UTC)


def test_processing_status_translation_uses_final_frame_without_nested_timestamp():
    event = ProcessingStatusEvent(
        conversation_id="room-1",
        message_id="msg-1",
        status="awaiting_input",
        details={"reason": "hitl"},
        agent_id="agent-1",
        related_message_id="umsg-1",
        client_request_id="cr-1",
        agents=[{"agent_id": "agent-1"}],
        trace_id="trace-1",
    )

    assert to_sse_frame(event, timestamp=NOW) == {
        "type": "processing_status",
        "timestamp": NOW.isoformat(),
        "conversation_id": "room-1",
        "data": {
            "status": "awaiting_input",
            "message_id": "msg-1",
            "details": {"reason": "hitl"},
            "agent_id": "agent-1",
            "related_message_id": "umsg-1",
            "client_request_id": "cr-1",
            "agents": [{"agent_id": "agent-1"}],
            "trace_id": "trace-1",
        },
    }


def test_terminal_delivery_id_is_exposed_in_processing_frame():
    event = ProcessingStatusEvent(
        conversation_id="room-1",
        message_id="msg-1",
        status="completed",
        delivery_id="terminal:event-1:processing",
    )

    frame = to_sse_frame(event, timestamp=NOW)

    assert frame["data"]["delivery_id"] == "terminal:event-1:processing"


def test_processing_status_accepts_all_final_statuses():
    statuses = [
        "queued",
        "processing",
        "awaiting_input",
        "completed",
        "failed",
        "canceled",
        "rejected",
        "rate_limited",
        "error",
    ]

    for status in statuses:
        event = ProcessingStatusEvent(
            conversation_id="room-1",
            message_id="msg-1",
            status=status,
            details=None,
        )
        frame = to_sse_frame(event, timestamp=NOW)
        assert frame["type"] == "processing_status"
        assert frame["data"]["status"] == status
        assert "timestamp" not in frame["data"]


def test_run_event_translation_always_includes_correlation_id():
    event = RunEventNotification(
        conversation_id="room-1",
        event_id="evt-1",
        run_id="run-1",
        seq=2,
        run_event_type="turn_start",
        payload={"internal_turn_id": "turn-1", "attempt": 1},
        correlation_id="client-1",
    )

    assert to_sse_frame(event, timestamp=NOW) == {
        "type": "run_event",
        "timestamp": NOW.isoformat(),
        "conversation_id": "room-1",
        "data": {
            "event_id": "evt-1",
            "run_id": "run-1",
            "seq": 2,
            "type": "turn_start",
            "payload": {"internal_turn_id": "turn-1", "attempt": 1},
            "correlation_id": "client-1",
        },
    }


def test_agent_message_final_translation_merges_content():
    event = AgentMessageFinal(
        conversation_id="room-1",
        message_id="msg-1",
        agent_id="agent-1",
        content={"content": "done", "parts": [{"text": "done"}]},
    )

    assert to_sse_frame(event, timestamp=NOW) == {
        "type": "agent_response",
        "timestamp": NOW.isoformat(),
        "conversation_id": "room-1",
        "data": {
            "message_id": "msg-1",
            "agent_id": "agent-1",
            "content": "done",
            "parts": [{"text": "done"}],
        },
    }


def test_agent_message_final_translation_drops_reserved_timestamp_from_content():
    event = AgentMessageFinal(
        conversation_id="room-1",
        message_id="msg-1",
        agent_id="agent-1",
        content={"content": "done", "timestamp": "nested"},
    )

    frame = to_sse_frame(event, timestamp=NOW)

    assert frame["timestamp"] == NOW.isoformat()
    assert "timestamp" not in frame["data"]


def test_hitl_request_translation():
    event = HITLRequestEvent(
        conversation_id="room-1",
        request_id="hitl-1",
        message_id="msg-1",
        prompt="Continue?",
        prompt_type="text",
        source="agent",
    )

    assert to_sse_frame(event, timestamp=NOW) == {
        "type": "hitl_request",
        "timestamp": NOW.isoformat(),
        "conversation_id": "room-1",
        "data": {
            "request_id": "hitl-1",
            "message_id": "msg-1",
            "prompt": "Continue?",
            "prompt_type": "text",
            "source": "agent",
            "question_count": 1,
            "question_index": 0,
            "required": True,
            "allow_other": False,
        },
    }


def test_hitl_request_translation_preserves_full_payload():
    event = HITLRequestEvent(
        conversation_id="room-1",
        request_id="hitl-1",
        message_id="msg-1",
        source="agent",
        prompt="Pick one",
        prompt_type="choice",
        choices=["a", "b"],
        agent_id="agent-1",
        agent_name="Agent",
        source_step_id="step-1",
        interaction_id="group-1",
        question_count=2,
        question_index=1,
        related_message_id="umsg-1",
        client_request_id="cr-1",
    )

    frame = to_sse_frame(event, timestamp=NOW)

    assert frame == {
        "type": "hitl_request",
        "timestamp": NOW.isoformat(),
        "conversation_id": "room-1",
        "data": {
            "request_id": "hitl-1",
            "message_id": "msg-1",
            "source": "agent",
            "prompt": "Pick one",
            "prompt_type": "choice",
            "choices": ["a", "b"],
            "agent_id": "agent-1",
            "agent_name": "Agent",
            "source_step_id": "step-1",
            "interaction_id": "group-1",
            "question_count": 2,
            "question_index": 1,
            "required": True,
            "allow_other": False,
            "related_message_id": "umsg-1",
            "client_request_id": "cr-1",
        },
    }


def test_hitl_resolved_translation():
    event = HITLResolvedEvent(
        conversation_id="room-1",
        request_id="hitl-1",
        message_id="msg-1",
        source="agent",
    )

    assert to_sse_frame(event, timestamp=NOW) == {
        "type": "hitl_response",
        "timestamp": NOW.isoformat(),
        "conversation_id": "room-1",
        "data": {
            "request_id": "hitl-1",
            "message_id": "msg-1",
            "status": "resolved",
            "source": "agent",
            "question_count": 1,
            "question_index": 0,
        },
    }


def test_hitl_status_translation_preserves_status_source_and_error():
    event = HITLResolvedEvent(
        conversation_id="room-1",
        request_id="hitl-1",
        message_id="msg-1",
        source="agent",
        related_message_id="umsg-1",
        status="error",
        error_message="expired",
        client_request_id="cr-1",
    )

    frame = to_sse_frame(event, timestamp=NOW)

    assert frame == {
        "type": "hitl_response",
        "timestamp": NOW.isoformat(),
        "conversation_id": "room-1",
        "data": {
            "request_id": "hitl-1",
            "message_id": "msg-1",
            "source": "agent",
            "status": "error",
            "question_count": 1,
            "question_index": 0,
            "error_message": "expired",
            "related_message_id": "umsg-1",
            "client_request_id": "cr-1",
        },
    }


def test_hitl_public_frames_strip_execution_run_fields_for_all_sources():
    private_keys = {"orchestration_run_id"}
    for source in ("agent", "supervisor"):
        request_event = HITLRequestEvent(
            conversation_id="room-1",
            request_id="hitl-1",
            message_id="msg-1",
            source=source,
            prompt="PRIVATE_PROMPT_SENTINEL",
            prompt_type="choice",
            choices=["PRIVATE_CHOICE_SENTINEL"],
            agent_id="agent-1",
            agent_name="Agent",
            source_step_id="step-1",
            interaction_id="group-1",
            question_count=1,
            question_index=0,
            related_message_id="user-msg-1",
            client_request_id="client-req-1",
            trace_id="trace-1",
        )
        resolved_event = HITLResolvedEvent(
            conversation_id="room-1",
            request_id="hitl-1",
            message_id="msg-1",
            source=source,
            status="resolved",
            related_message_id="user-msg-1",
            client_request_id="client-req-1",
            trace_id="trace-1",
        )

        request_frame = to_sse_frame(request_event, timestamp=NOW)
        resolved_frame = to_sse_frame(resolved_event, timestamp=NOW)

        assert request_frame["data"] == {
            "request_id": "hitl-1",
            "message_id": "msg-1",
            "prompt": "PRIVATE_PROMPT_SENTINEL",
            "prompt_type": "choice",
            "source": source,
            "choices": ["PRIVATE_CHOICE_SENTINEL"],
            "agent_id": "agent-1",
            "agent_name": "Agent",
            "source_step_id": "step-1",
            "interaction_id": "group-1",
            "question_count": 1,
            "question_index": 0,
            "required": True,
            "allow_other": False,
            "related_message_id": "user-msg-1",
            "client_request_id": "client-req-1",
            "trace_id": "trace-1",
        }
        assert resolved_frame["data"] == {
            "request_id": "hitl-1",
            "message_id": "msg-1",
            "source": source,
            "status": "resolved",
            "question_count": 1,
            "question_index": 0,
            "related_message_id": "user-msg-1",
            "client_request_id": "client-req-1",
            "trace_id": "trace-1",
        }
        assert private_keys.isdisjoint(request_frame["data"])
        assert private_keys.isdisjoint(resolved_frame["data"])
