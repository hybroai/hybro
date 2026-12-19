"""PublicProjectionTranslator: private SessionEvent → public run_event payloads."""

from __future__ import annotations

from datetime import UTC, datetime

from tests._public_row_copies import on_both_copies


def _event(rows, event_type: str, payload: dict | None = None):
    return rows.SessionEvent(
        event_type=event_type,
        session_id="session-1",
        run_id="run-1",
        causation_id="msg-1",
        sequence=7,
        timestamp=datetime.now(UTC),
        payload=payload or {},
        conversation_id="room-1",
        user_message_id="msg-1",
        client_request_id="crid-1",
    )


@on_both_copies
def test_canonical_tool_label_enforces_configured_secret_policy(rows):
    event = _event(
        rows,
        "tool_execution_started",
        {
            "internal_turn_id": "turn-1",
            "call_id": "private-call",
            "public_call_id": "inv_weather_0001",
            "tool_name": "weather_lookup",
            "agent_label": "Weather token=hunter2",
            "arguments": {},
        },
    )
    public = rows.PublicProjectionTranslator(
        secret_values=("hunter2",),
    ).translate(event)
    assert public is not None
    assert public.payload["tool_name"] == "Weather token[REDACTED]"
    assert "hunter2" not in str(public.payload)
