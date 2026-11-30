"""The client's events of a Session, read from its container's event log.

Rule: a client event carries only what the Client API routes already return
for that Step. It never copies a field of a record's payload: a record only
names the request it concerns, and the event's fields come from the Step
record and the Step read.

One table decides which records reach a client: a record kind not in
``MAPPED_KINDS`` maps to nothing, and so does a run event type not in
``MAPPED_RUN_EVENTS``. Every kind the delivery translator can log and every
canonical run event type is either mapped or named hidden here, so a new one
is hidden until it is classified (a test holds this).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from models.session import (
    SessionState,
    SessionStepEnded,
    SessionStepEvent,
    SessionStepStatus,
)
from session.models import SessionStepRecord
from session.waiter import CorrelatedOutcome

STEP_STATE = "step_state"

_RUN_EVENT = "run_event"
_PROCESSING_STATUS = "processing_status"

# Run event type -> the Step's state; None: the Step ended, read it.
_RUN_STATES: dict[str, SessionState | None] = {
    "run_started": "working",
    "run_resumed": "working",
    "run_waiting_input": "waiting_on_owner",
    "run_settled": None,
}
MAPPED_RUN_EVENTS = frozenset(_RUN_STATES)
# Turns, messages, tool calls and model decisions: what only the owner sees.
HIDDEN_RUN_EVENTS = frozenset(
    {
        "turn_start",
        "turn_end",
        "message_start",
        "message_update",
        "message_end",
        "tool_execution_start",
        "tool_execution_update",
        "tool_execution_end",
        "retry_scheduled",
        "model_decision",
    }
)
MAPPED_KINDS = frozenset({_RUN_EVENT, _PROCESSING_STATUS})
# Questions and answers, replies and their deltas, tasks, artifacts, errors:
# the reply reaches the client on the ended Step's event, read from the
# stored message; the rest only the owner sees (A3 adds question events).
HIDDEN_KINDS = frozenset(
    {
        "agent_response",
        "agent_response_partial",
        "artifact_update",
        "cancellation",
        "error",
        "hitl_request",
        "hitl_response",
        "task_submitted",
        "task_update",
    }
)
# A send's terminal processing statuses. One ends a Step only when the Step's
# log has no run event: a cancel before the Run, or a start that was lost.
_TERMINAL_STATUSES = frozenset(
    {"completed", "failed", "canceled", "rejected", "expired", "rate_limited", "error"}
)

StepReader = Callable[[str], Awaitable[SessionStepRecord | None]]
EndedReader = Callable[
    [SessionStepRecord, int], Awaitable[tuple[SessionStepStatus, CorrelatedOutcome]]
]


@dataclass(frozen=True, slots=True)
class _Signal:
    """What a record says about one request; no payload value beyond it."""

    request_id: str
    # The Step's state; None when the Step may have ended (read it).
    state: SessionState | None
    # A processing status: it ends only a Step whose log has no run event.
    from_status: bool


def _signal(record: dict[str, Any]) -> _Signal | None:
    payload = record.get("payload_public")
    if not isinstance(payload, dict):
        return None
    kind = record.get("kind")
    if kind == _RUN_EVENT:
        event_type = payload.get("type")
        request_id = payload.get("correlation_id")
        if not isinstance(event_type, str) or event_type not in _RUN_STATES:
            return None
        if not isinstance(request_id, str) or not request_id:
            return None
        return _Signal(request_id, _RUN_STATES[event_type], from_status=False)
    if kind == _PROCESSING_STATUS:
        request_id = payload.get("client_request_id")
        if payload.get("status") not in _TERMINAL_STATUSES:
            return None
        if not isinstance(request_id, str) or not request_id:
            return None
        return _Signal(request_id, None, from_status=True)
    return None


class ClientEvents:
    """Maps one Session's log records to client events, for one stream.

    Each Step record looked up is cached for the life of the stream (and each
    request id that is not a Step of this Session): the fields the mapping
    uses never change after the Step is written, except its client's cancel.
    An ended event always reads its Step again: for that cancel, and for a
    Step recorded only after its Run began (a replay of a request whose first
    step write failed), so its end is never hidden by an earlier miss.
    ``read_ended`` is the Step read with its scan bounded at the record that
    ended it.
    """

    def __init__(
        self,
        session_id: str,
        *,
        read_step: StepReader,
        read_ended: EndedReader,
    ) -> None:
        self._session_id = session_id
        self._read_step = read_step
        self._read_ended = read_ended
        self._steps: dict[str, SessionStepRecord | None] = {}

    async def event(self, record: dict[str, Any]) -> SessionStepEvent | None:
        """The client event of one record, or None when it maps to nothing."""
        signal = _signal(record)
        if signal is None:
            return None
        if signal.state is not None:
            step = await self._step(signal.request_id)
            if step is None:
                return None
            return SessionStepEvent(
                session_id=self._session_id,
                step_id=step.step_id,
                client_request_id=signal.request_id,
                state=signal.state,
                at=record.get("ts"),
            )
        fresh = await self._read_step(signal.request_id)
        if fresh is None:
            return None
        status, outcome = await self._read_ended(
            fresh, int(record.get("room_seq") or 0)
        )
        if signal.from_status and outcome.seen:
            # The Step started; its own settlement ends it.
            return None
        return SessionStepEnded(
            session_id=self._session_id,
            step_id=status.step_id,
            client_request_id=signal.request_id,
            state=status.state,
            reason=status.reason,
            at=record.get("ts"),
            text=status.text,
            agent_id=status.agent_id,
            agent_name=status.agent_name,
            reply=status.reply,
            sent_at=status.sent_at,
            replied_at=status.replied_at,
        )

    async def _step(self, request_id: str) -> SessionStepRecord | None:
        if request_id not in self._steps:
            self._steps[request_id] = await self._read_step(request_id)
        return self._steps[request_id]


__all__ = [
    "HIDDEN_KINDS",
    "HIDDEN_RUN_EVENTS",
    "MAPPED_KINDS",
    "MAPPED_RUN_EVENTS",
    "STEP_STATE",
    "ClientEvents",
]
