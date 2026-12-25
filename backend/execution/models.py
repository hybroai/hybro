"""The Agent call record and the outcome of a call."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from common.dto.question import AgentQuestion
from models.session import SessionFile

CallState = Literal["running", "waiting", "done", "failed", "canceled"]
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
    """One call of a Step to its agent. ``task_id`` and ``context_id`` are the
    agent's, kept from the first frame or reply that named them.

    ``sent_at`` is when the last message to the agent was committed, and
    ``used_seconds`` how long the call ran before it, without the waits for answers.
    ``asked_message_id`` is None until the agent asks, then the id of the message
    that asked last, or "" when it had none.
    """

    call_id: str
    session_id: str
    step_id: str
    agent_id: str
    agent_url: str
    skill_id: str | None
    message_id: str
    started_at: datetime
    sent_at: datetime
    task_id: str | None = None
    context_id: str | None = None
    used_seconds: float = 0
    asked_message_id: str | None = None


@dataclass(frozen=True, slots=True)
class CallOutcome:
    """How a call ended: ``done`` with the reply and the files the agent returned,
    whose bytes are stored and whose records the end commit writes, ``failed`` with its error, or
    ``canceled`` with who canceled it. Or it did not end: ``waiting`` with the
    agent's question, the id of the message that asked, and the task ids its answer
    needs.

    ``mode`` is None when the call ended before it chose one. ``used_seconds`` is
    how long a waiting call has run, without the waits for answers.
    """

    state: Literal["waiting", "done", "failed", "canceled"]
    reply: str | None = None
    files: tuple[SessionFile, ...] = ()
    error: CallError | None = None
    question: AgentQuestion | None = None
    asked_message_id: str | None = None
    # The agent's task may go on, or wait, after Hybro ended the call.
    task_open: bool = False
    used_seconds: float = 0
    mode: CallMode | None = None
    task_id: str | None = None
    context_id: str | None = None


def message_id(sent: str) -> str:
    """The A2A id of a message: a digest of the id of the call it opens, or of
    the question it answers."""
    return hashlib.sha256(sent.encode()).hexdigest()[:32]


__all__ = [
    "AgentCall",
    "CallError",
    "CallMode",
    "CallOutcome",
    "CallState",
    "message_id",
]
