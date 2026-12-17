"""The loop's lifecycle event.

Copied from ``execution/orchestrator/lifecycle.py``; the package may not import it.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from .models import ContractModel

SessionEventType = Literal[
    "session_started",
    "run_started",
    "turn_started",
    "model_attempt_started",
    "model_retry_scheduled",
    "model_attempt_failed",
    "model_turn_completed",
    "orchestrator_decision",
    "message_started",
    "message_updated",
    "message_completed",
    "tool_execution_started",
    "tool_execution_updated",
    "tool_execution_completed",
    "turn_completed",
    "model_decision",
    "run_waiting_external",
    "run_awaiting_user",
    "run_final_answer_ready",
    "run_budget_exhausted",
    "run_failed",
    "run_canceled",
    "session_idle",
]


class SessionEvent(ContractModel):
    event_type: SessionEventType
    session_id: str
    run_id: str
    causation_id: str
    sequence: int
    timestamp: datetime
    payload: dict[str, object]
    # Correlation fields carried from the Run so delivery listeners (SSE)
    # can address the right room/user-message without a store round trip.
    conversation_id: str | None = None
    user_message_id: str | None = None
    client_request_id: str | None = None
