"""What the service and the copy of released Sessions both make of a Step: the
fingerprint of its request, and the frame of its end."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any

from models.session import SessionMessageRequest, SessionStepEnded, SessionStepError
from session.models import StepRecord, StepSummary
from session.state import Released, released_state


def whole_ms(at: datetime) -> datetime:
    """``at`` as MongoDB stores it, so an Event's frame equals a later read."""
    return at.replace(microsecond=at.microsecond // 1000 * 1000)


def request_fingerprint(request: SessionMessageRequest) -> str:
    """The hash of what a send asks for. Its Session is not part of it: a retry of
    the send that opened one may name it."""
    fields: dict[str, Any] = {
        "text": request.text,
        "agent_id": request.agent_id,
        "subnet_id": request.subnet_id,
        "skill_id": request.skill_id,
        "time_limit_seconds": request.time_limit_seconds,
        "files": list(request.files or []),
    }
    canonical = json.dumps(fields, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def released(step: StepRecord | StepSummary) -> Released:
    return released_state(step.state, step.error_code, step.rule_id)


def step_error(step: StepRecord) -> SessionStepError | None:
    if step.error is None or step.state in ("canceled", "denied"):
        # The Step's state and reason say who canceled or denied it.
        return None
    return SessionStepError(
        code=step.error["code"],
        message=step.error.get("message"),
        agent_code=step.error.get("agent_code"),
        agent_message=step.error.get("agent_message"),
    )


def replied_at(step: StepRecord) -> datetime | None:
    return step.finished_at if step.state == "done" else None


def ended_frame(step: StepRecord) -> dict[str, Any]:
    state, reason = released(step)
    return SessionStepEnded(
        session_id=step.session_id,
        step_id=step.step_id,
        client_request_id=step.step_id,
        state=state,
        reason=reason,
        at=step.finished_at,
        text=step.prompt,
        agent_id=step.agent_id,
        agent_name=step.agent_name,
        reply=step.result,
        reply_files=list(step.reply_files),
        sent_at=step.sent_at,
        replied_at=replied_at(step),
        error=step_error(step),
    ).model_dump(mode="json")


__all__ = [
    "ended_frame",
    "released",
    "replied_at",
    "request_fingerprint",
    "step_error",
    "whole_ms",
]
