"""The Question record."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from common.utils.time import ensure_utc

QuestionStatus = Literal["pending", "answered", "canceled", "expired"]
EndStatus = Literal["answered", "canceled", "expired"]
Answer = Literal["approve", "refuse"]


def _time(value: Any) -> datetime | None:
    return ensure_utc(value) if value is not None else None


@dataclass(frozen=True, slots=True)
class Question:
    """One decision a Step waits for. ``expires_at`` None is no limit."""

    question_id: str
    session_id: str
    step_id: str
    asked_by: Literal["rule"]
    text: str
    asked_at: datetime
    expires_at: datetime | None = None
    status: QuestionStatus = "pending"
    answer: Answer | None = None
    answered_by: Literal["owner"] | None = None
    ended_at: datetime | None = None

    @classmethod
    def from_doc(cls, document: dict[str, Any]) -> Question:
        return cls(
            question_id=document["question_id"],
            session_id=document["session_id"],
            step_id=document["step_id"],
            asked_by=document["asked_by"],
            text=document["text"],
            asked_at=ensure_utc(document["asked_at"]),
            expires_at=_time(document.get("expires_at")),
            status=document["status"],
            answer=document.get("answer"),
            answered_by=document.get("answered_by"),
            ended_at=_time(document.get("ended_at")),
        )

    def to_doc(self) -> dict[str, Any]:
        return {
            "question_id": self.question_id,
            "session_id": self.session_id,
            "step_id": self.step_id,
            "asked_by": self.asked_by,
            "text": self.text,
            "status": self.status,
            "answer": self.answer,
            "answered_by": self.answered_by,
            "asked_at": self.asked_at,
            "expires_at": self.expires_at,
            "ended_at": self.ended_at,
        }


__all__ = ["Answer", "EndStatus", "Question", "QuestionStatus"]
