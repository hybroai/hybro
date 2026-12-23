"""The body of a question card's answer, and the states of a stored question."""

from __future__ import annotations

from enum import Enum
from typing import Annotated

from pydantic import (
    BaseModel,
    Field,
    StringConstraints,
    model_validator,
)


class HITLInteractionStatus(str, Enum):
    """Durable lifecycle of one user-visible interaction/questionnaire."""

    MATERIALIZING = "materializing"
    OPEN = "open"
    PARTIALLY_ANSWERED = "partially_answered"
    ANSWERS_RECORDED = "answers_recorded"
    APPLYING = "applying"
    DELIVERY_UNCERTAIN = "delivery_uncertain"
    APPLIED = "applied"
    CANCELED = "canceled"
    EXPIRED = "expired"
    FAILED = "failed"


_HITLRequestId = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=128),
]
_HITLUserInput = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=10_000),
]


class HITLBatchAnswer(BaseModel):
    """One answer in an atomic questionnaire submission."""

    request_id: _HITLRequestId
    user_input: _HITLUserInput


class HITLBatchResponseRequest(BaseModel):
    """Submit every required answer for one durable HITL interaction."""

    interaction_id: str = Field(..., min_length=1, max_length=128)
    answers: list[HITLBatchAnswer] = Field(..., min_length=1, max_length=100)
    client_request_id: str | None = Field(default=None, max_length=128)

    @model_validator(mode="after")
    def validate_unique_answers(self) -> HITLBatchResponseRequest:
        request_ids = [answer.request_id for answer in self.answers]
        if len(set(request_ids)) != len(request_ids):
            raise ValueError("answers must contain unique request_ids")
        return self
