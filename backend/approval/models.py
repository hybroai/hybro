"""The Question record."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from common.dto.hitl import HITLQuestionAnswer, HITLQuestionSpec
from common.dto.question import AgentQuestionKind, Decision
from common.utils.time import ensure_utc

QuestionStatus = Literal["pending", "answered", "canceled", "expired"]
EndStatus = Literal["answered", "canceled", "expired"]
AnsweredBy = Literal["owner", "client"]


def _time(value: Any) -> datetime | None:
    return ensure_utc(value) if value is not None else None


@dataclass(frozen=True, slots=True)
class Question:
    """One question a Step waits for: a check rule's, which the owner answers, or
    the agent's, which the Step's client answers. ``expires_at`` None is no limit.

    ``kind`` and the fields after it are for an agent's question; ``answer`` is the
    decision on either. A sign-in's answer is not kept.
    """

    question_id: str
    session_id: str
    step_id: str
    asked_by: Literal["rule", "agent"]
    text: str
    asked_at: datetime
    expires_at: datetime | None = None
    status: QuestionStatus = "pending"
    answer: Decision | None = None
    answered_by: AnsweredBy | None = None
    ended_at: datetime | None = None
    kind: AgentQuestionKind | None = None
    items: tuple[HITLQuestionSpec, ...] = ()
    interaction_id: str | None = None
    decision_ids: tuple[str, ...] = ()
    answer_text: str | None = None
    answer_items: tuple[HITLQuestionAnswer, ...] | None = None

    @classmethod
    def from_doc(cls, document: dict[str, Any]) -> Question:
        answer_items = document.get("answer_items")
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
            kind=document.get("kind"),
            items=tuple(
                HITLQuestionSpec.model_validate(item)
                for item in document.get("items") or ()
            ),
            interaction_id=document.get("interaction_id"),
            decision_ids=tuple(document.get("decision_ids") or ()),
            answer_text=document.get("answer_text"),
            answer_items=(
                tuple(HITLQuestionAnswer.model_validate(item) for item in answer_items)
                if answer_items is not None
                else None
            ),
        )

    def to_doc(self) -> dict[str, Any]:
        """The record of a Question as it is asked: its answer comes with its end."""
        document: dict[str, Any] = {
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
        if self.asked_by == "agent":
            document |= {
                "kind": self.kind,
                "items": [item.model_dump(mode="json") for item in self.items],
                "interaction_id": self.interaction_id,
                "decision_ids": list(self.decision_ids),
                "answer_text": None,
                "answer_items": None,
            }
        return document


__all__ = ["AnsweredBy", "EndStatus", "Question", "QuestionStatus"]
