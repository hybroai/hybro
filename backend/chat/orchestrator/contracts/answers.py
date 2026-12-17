"""A card's text as a typed answer.

Copied from ``execution/orchestrator_routing.py``; the package may not import it.
"""

from __future__ import annotations

from typing import Any

from common.dto.hitl import (
    HITLAnswerKind,
    HITLConfirmationAnswer,
    HITLMultiChoiceAnswer,
    HITLPolicyDecision,
    HITLPolicyDecisionAnswer,
    HITLQuestionSpec,
    HITLSingleChoiceAnswer,
    HITLTextAnswer,
)

from .envelopes import UnsupportedEnvelopeError


class AnswerNotAChoice(ValueError):
    """The text is none of the decisions the card offers."""


def _answer_for_question(question: HITLQuestionSpec, user_input: str) -> Any:
    """Typed answer for the UI's text: a listed choice, or Other when allowed."""

    kind = question.answer_kind
    if kind == HITLAnswerKind.TEXT:
        return HITLTextAnswer(text=user_input)
    choices = set(question.choices or ())
    if kind == HITLAnswerKind.SINGLE_CHOICE:
        value = user_input.strip()
        if value in choices or not question.allow_other:
            return HITLSingleChoiceAnswer(choice=value)
        return HITLSingleChoiceAnswer(other=value)
    if kind == HITLAnswerKind.MULTI_CHOICE:
        tokens = [token.strip() for token in user_input.split(",") if token.strip()]
        if not question.allow_other:
            return HITLMultiChoiceAnswer(choices=tokens)
        other = ", ".join(token for token in tokens if token not in choices)
        return HITLMultiChoiceAnswer(
            choices=[token for token in tokens if token in choices],
            other=other or None,
        )
    normalized = user_input.strip().lower()
    if kind == HITLAnswerKind.CONFIRMATION:
        return HITLConfirmationAnswer(
            confirmed=normalized
            in {"true", "yes", "1", "confirm", "confirmed", "approve"}
        )
    if kind == HITLAnswerKind.POLICY_DECISION:
        # The UI offers Approve and Reject for policy decisions.
        if normalized in {"approve", "approved"}:
            return HITLPolicyDecisionAnswer(decision=HITLPolicyDecision.APPROVE)
        if normalized in {"reject", "rejected", "deny", "denied"}:
            return HITLPolicyDecisionAnswer(decision=HITLPolicyDecision.DENY)
        raise AnswerNotAChoice("Answer this request with Approve or Reject.")
    raise UnsupportedEnvelopeError(
        f"orchestrator cannot serve HITL answer kind {kind.value!r} from legacy text"
    )
