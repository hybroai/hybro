"""A client's answer to an agent's question, read against that question."""

from __future__ import annotations

from typing import Any

from approval import Question
from common.dto.hitl import (
    A2AInteractionSpec,
    HITLAnswerKind,
    HITLQuestionAnswer,
    HITLQuestionSpec,
)
from common.dto.question import QuestionAnswer
from common.errors import AppError
from models.session import SessionQuestionAnswer


def read_answer(question: Question, body: SessionQuestionAnswer) -> QuestionAnswer:
    """The answer, when the question takes it; else ``invalid_request``, whose
    ``fields`` name what is wrong and never repeat it."""
    if body.text is not None:
        return QuestionAnswer(text=body.text)
    if body.answer is not None:
        if question.kind != "permission":
            raise _invalid("answer")
        return QuestionAnswer(decision=body.answer)
    given = {item.item_id: item.value for item in body.items or []}
    if (
        not question.items
        or len(given) != len(body.items or [])
        or not given.keys() <= {item.question_id for item in question.items}
    ):
        raise _invalid("items")
    try:
        answers = [
            HITLQuestionAnswer(
                question_id=item.question_id,
                answer=_typed(item, given[item.question_id]),
            )
            for item in question.items
            if item.question_id in given
        ]
        A2AInteractionSpec(
            schema_version=1,
            interaction_id=question.interaction_id,
            questions=list(question.items),
        ).validate_answers(answers)
    except ValueError:
        # Not chained: the error repeats the input.
        raise _invalid("items") from None
    return QuestionAnswer(items=tuple(answers))


def _typed(item: HITLQuestionSpec, value: Any) -> dict[str, Any]:
    """The typed answer's fields: a string, ``{"choice"}`` or ``{"other"}``,
    ``{"choices", "other"}``, or a boolean."""
    if item.answer_kind is HITLAnswerKind.TEXT:
        fields = {"text": value}
    elif item.answer_kind is HITLAnswerKind.CONFIRMATION:
        fields = {"confirmed": value}
    elif isinstance(value, dict) and "kind" not in value:
        fields = value
    else:
        raise ValueError("a choice is an object")
    return {"kind": item.answer_kind, **fields}


def _invalid(field: str) -> AppError:
    return AppError(
        "The question does not take this answer.",
        code="invalid_request",
        details={"fields": [field]},
    )


__all__ = ["read_answer"]
