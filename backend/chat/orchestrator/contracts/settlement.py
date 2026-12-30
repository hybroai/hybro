"""How a turn's loop state ends: whether it may, then its status and reason."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from common.run_status import TERMINAL_RUN_STATUSES

from .models import AssistantMessage, CancellationCause, OrchestratorRunState
from .run_state import KernelConflict

CompletionRefusal = Literal[
    "waiting_external",
    "awaiting_user",
    "operational_rejection",
    "terminal_conflict",
]


def completion_refusal(
    run: OrchestratorRunState, final_message_id: str
) -> CompletionRefusal | None:
    """Why the turn may not complete with this answer, or ``None`` if it may."""

    if run.status == "canceling" or run.status in TERMINAL_RUN_STATUSES:
        return "terminal_conflict"
    if run.proposed_final_message_id != final_message_id or not any(
        isinstance(message, AssistantMessage) and message.message_id == final_message_id
        for message in run.transcript
    ):
        return "operational_rejection"
    states = {entry.state for batch in run.tool_batches for entry in batch.entries}
    if states & {"input_required", "auth_required"}:
        return "awaiting_user"
    if states & {"pending", "accepted", "executing", "waiting_external"}:
        return "waiting_external"
    return None


def end_run(
    run: OrchestratorRunState,
    *,
    status: Literal["completed", "failed", "canceled", "budget_exhausted"],
    reason: str,
    cancellation_cause: CancellationCause | None = None,
    command_id: str,
    now: datetime,
) -> OrchestratorRunState:
    """``run`` ended. An ended one is refused, and a ``canceling`` one ends only
    as its own cancel."""

    if run.status in TERMINAL_RUN_STATUSES or (
        run.status == "canceling"
        and (status, cancellation_cause) != ("canceled", run.cancellation_cause)
    ):
        raise KernelConflict("the turn may not end this way")
    return run.model_copy(
        update={
            "status": status,
            "terminal_reason": reason,
            "cancellation_cause": cancellation_cause,
            "processed_command_ids": [*run.processed_command_ids, command_id],
            "state_version": run.state_version + 1,
            "updated_at": now,
        }
    )
