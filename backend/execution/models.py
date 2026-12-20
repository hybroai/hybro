"""The Agent call record and the outcome of a call."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

CallState = Literal["running", "done", "failed", "canceled"]
CallMode = Literal["stream", "send"]


@dataclass(frozen=True, slots=True)
class CallError:
    """Why a call did not succeed: Hybro's code and fixed message, and the
    agent's own code and message when it sent them."""

    code: str
    message: str
    agent_code: str | None = None
    agent_message: str | None = None

    def to_doc(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "agent_code": self.agent_code,
            "agent_message": self.agent_message,
        }


@dataclass(frozen=True, slots=True)
class AgentCall:
    """One call of a Step to its agent, as the send commit stores it."""

    call_id: str
    session_id: str
    step_id: str
    agent_id: str
    agent_url: str
    skill_id: str | None
    message_id: str
    started_at: datetime


@dataclass(frozen=True, slots=True)
class CallOutcome:
    """How a call ended: ``done`` with the reply, ``failed`` with its error, or
    ``canceled`` with who canceled it.

    ``mode`` is None when the call ended before it chose one.
    """

    state: Literal["done", "failed", "canceled"]
    reply: str | None = None
    error: CallError | None = None
    mode: CallMode | None = None
    task_id: str | None = None
    context_id: str | None = None


__all__ = ["AgentCall", "CallError", "CallMode", "CallOutcome", "CallState"]
