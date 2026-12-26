"""The Session and Step records as ``session`` reads them."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from common.utils.time import ensure_utc
from models.session import SessionFile

StepState = Literal[
    "waiting_on_owner",
    "waiting_on_client",
    "running",
    "done",
    "failed",
    "denied",
    "canceled",
]


def _time(value: Any) -> datetime | None:
    return ensure_utc(value) if value is not None else None


@dataclass(frozen=True, slots=True)
class SessionRecord:
    session_id: str
    client_id: str
    client_label: str | None
    title: str | None
    status: Literal["open", "closed"]
    opened_at: datetime
    last_activity_at: datetime
    closed_at: datetime | None = None
    open_request_id: str | None = None

    @classmethod
    def from_doc(cls, document: dict[str, Any]) -> SessionRecord:
        return cls(
            session_id=document["session_id"],
            client_id=document["client_id"],
            client_label=document.get("client_label"),
            title=document.get("title"),
            status=document["status"],
            opened_at=ensure_utc(document["opened_at"]),
            last_activity_at=ensure_utc(document["last_activity_at"]),
            closed_at=_time(document.get("closed_at")),
            open_request_id=document.get("open_request_id"),
        )

    def to_doc(self) -> dict[str, Any]:
        document: dict[str, Any] = {
            "session_id": self.session_id,
            "client_id": self.client_id,
            "client_label": self.client_label,
            "title": self.title,
            "status": self.status,
            "opened_at": self.opened_at,
            "last_activity_at": self.last_activity_at,
            "closed_at": self.closed_at,
        }
        # Only an open sets it: the partial unique index keys on its existence.
        if self.open_request_id is not None:
            document["open_request_id"] = self.open_request_id
        return document


@dataclass(frozen=True, slots=True)
class SessionFilter:
    """Which Sessions a read is about: all that fit every field that is given."""

    client_ids: list[str] | None = None
    session_ids: frozenset[str] | None = None
    active_since: datetime | None = None


def _files(stored: list[dict[str, Any]] | None) -> tuple[SessionFile, ...]:
    return tuple(SessionFile(**file) for file in stored or ())


@dataclass(frozen=True, slots=True)
class StepRecord:
    session_id: str
    step_id: str
    client_id: str
    opened_session: bool
    prompt: str
    # None only for a copied request whose message could not be read.
    agent_id: str | None
    agent_name: str | None
    subnet_id: str | None
    skill_id: str | None
    skill_name: str | None
    time_limit_seconds: int | None
    fingerprint: str
    state: StepState
    sent_at: datetime
    # None until there is a call.
    call_id: str | None
    seq: int
    # The check rule that denied the call or asked the owner.
    rule_id: str | None = None
    # What the send pointed at, as each File read then; a File never changes.
    files: tuple[SessionFile, ...] = ()
    result: str | None = None
    # What the agent returned: a File of the Session each.
    reply_files: tuple[SessionFile, ...] = ()
    error: dict[str, Any] | None = None
    finished_at: datetime | None = None

    @classmethod
    def from_doc(cls, document: dict[str, Any]) -> StepRecord:
        return cls(
            session_id=document["session_id"],
            step_id=document["step_id"],
            client_id=document["client_id"],
            opened_session=bool(document.get("opened_session")),
            prompt=document["prompt"],
            agent_id=document["agent_id"],
            agent_name=document.get("agent_name"),
            subnet_id=document.get("subnet_id"),
            skill_id=document.get("skill_id"),
            skill_name=document.get("skill_name"),
            time_limit_seconds=document.get("time_limit_seconds"),
            fingerprint=document["fingerprint"],
            state=document["state"],
            sent_at=ensure_utc(document["sent_at"]),
            call_id=document["call_id"],
            seq=int(document["seq"]),
            rule_id=document.get("rule_id"),
            files=_files(document.get("files")),
            result=document.get("result"),
            reply_files=_files(document.get("reply_files")),
            error=document.get("error"),
            finished_at=_time(document.get("finished_at")),
        )

    def to_doc(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "step_id": self.step_id,
            "client_id": self.client_id,
            "opened_session": self.opened_session,
            "prompt": self.prompt,
            "agent_id": self.agent_id,
            "agent_name": self.agent_name,
            "subnet_id": self.subnet_id,
            "skill_id": self.skill_id,
            "skill_name": self.skill_name,
            "time_limit_seconds": self.time_limit_seconds,
            "fingerprint": self.fingerprint,
            "files": [file.model_dump() for file in self.files],
            "state": self.state,
            "result": self.result,
            "reply_files": [file.model_dump() for file in self.reply_files],
            "error": self.error,
            "sent_at": self.sent_at,
            "finished_at": self.finished_at,
            "call_id": self.call_id,
            "rule_id": self.rule_id,
            "seq": self.seq,
        }

    @property
    def error_code(self) -> str | None:
        return (self.error or {}).get("code")


@dataclass(frozen=True, slots=True)
class StepSummary:
    """What a Session's state and agents need of a Step: no prompt or reply."""

    step_id: str
    agent_id: str | None
    agent_name: str | None
    state: StepState
    error_code: str | None
    rule_id: str | None

    @classmethod
    def from_doc(cls, document: dict[str, Any]) -> StepSummary:
        return cls(
            step_id=document["step_id"],
            agent_id=document["agent_id"],
            agent_name=document.get("agent_name"),
            state=document["state"],
            error_code=(document.get("error") or {}).get("code"),
            rule_id=document.get("rule_id"),
        )


@dataclass(frozen=True, slots=True)
class OpenStep:
    """A Step that has not ended, as a commit that ends it reads it. One that
    waits for the owner has no call yet."""

    step_id: str
    call_id: str | None
    state: StepState


__all__ = [
    "OpenStep",
    "SessionFilter",
    "SessionRecord",
    "StepRecord",
    "StepState",
    "StepSummary",
]
