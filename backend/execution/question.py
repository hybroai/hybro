"""An agent's question: read from its paused task, and its answer as the next
message of that task.

An agent asks in plain text, or with a typed question in the metadata
``hybro.ai/a2a/interaction``. Only an answer to a typed question is typed.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from common.a2a_constants import HYBRO_A2A_INTERACTION_METADATA_KEY
from common.dto.hitl import (
    A2AInteractionSpec,
    HITLAnswer,
    HITLConfirmationAnswer,
    HITLInteractionKind,
    HITLMultiChoiceAnswer,
    HITLPolicyDecision,
    HITLPolicyDecisionAnswer,
    HITLQuestionAnswer,
    HITLQuestionSpec,
    HITLSingleChoiceAnswer,
    HITLTextAnswer,
)
from common.dto.question import AgentQuestion, QuestionAnswer
from common.public_text import REDACTION, resolve_secret_values, sanitize_public_text
from common.types import Task
from common.utils.a2a_helpers import get_text_from_message
from execution.models import message_id

MAX_QUESTION_CHARS = 100_000
SIGN_IN_TEXT = "The agent asks you to sign in."


def read_question(
    task: Task, state: str, *, secret_values: Iterable[str]
) -> AgentQuestion | None:
    """What a task in ``input-required`` or ``auth-required`` asks; None when
    Hybro cannot use it: it is empty, or over 100,000 characters.

    What the raw items say counts also in metadata that is not valid: a badly
    formed sign-in must not become a question whose answer is stored.
    """
    secrets = resolve_secret_values(secret_values)
    message = task.status.message
    text = get_text_from_message(message)
    metadata = (message.metadata if message is not None else None) or {}
    raw = metadata.get(HYBRO_A2A_INTERACTION_METADATA_KEY)
    items = list(_raw_items(raw))
    spec = _valid(raw)
    if spec is None and _names_a_sign_in(raw):
        state = "auth-required"
    question = _asked(text, state, items, spec)
    size = len(question.text) + sum(
        len(value) for item in question.items for value in _strings(item.model_dump())
    )
    if size > MAX_QUESTION_CHARS or not (question.text.strip() or question.items):
        return None
    if question.kind == "sign_in":
        # The full rules would cut the token out of the link the person opens.
        for secret in secrets:
            question = question.model_copy(
                update={"text": question.text.replace(secret, REDACTION)}
            )
        return question

    def public(value: str) -> str:
        return sanitize_public_text(value, secret_values=secrets)

    redacted = _redacted(question.items, public)
    if redacted is None:
        return AgentQuestion(kind="information", text=public(_text(text, items)))
    return question.model_copy(
        update={"text": public(question.text), "items": redacted}
    )


def _asked(
    text: str,
    state: str,
    items: list[Mapping[str, Any]],
    spec: A2AInteractionSpec | None,
) -> AgentQuestion:
    """The first rule that fits."""
    kinds = [item.get("interaction_kind") for item in items]
    if state == "auth-required" or HITLInteractionKind.AUTH_CHALLENGE in kinds:
        shown = text if text.strip() else _text("", items)
        return AgentQuestion(kind="sign_in", text=shown or SIGN_IN_TEXT)
    if HITLInteractionKind.POLICY_DECISION in kinds:
        question = AgentQuestion(kind="permission", text=_text(text, items))
        if spec is None or any(k != HITLInteractionKind.POLICY_DECISION for k in kinds):
            return question
        return question.model_copy(
            update={
                "interaction_id": spec.interaction_id,
                "decision_ids": tuple(q.question_id for q in spec.questions),
            }
        )
    if spec is None:
        return AgentQuestion(kind="information", text=text)
    return AgentQuestion(
        kind="information",
        text=text,
        items=tuple(spec.questions),
        interaction_id=spec.interaction_id,
    )


def _valid(raw: Any) -> A2AInteractionSpec | None:
    try:
        return A2AInteractionSpec.model_validate(raw)
    except (TypeError, ValueError):
        return None


# A sign-in's two names, with a short separator, also one JSON wrote as an escape.
_SIGN_IN_NAME = re.compile(
    "auth.{0,12}challenge|authorization.{0,12}result", re.IGNORECASE
)


def _names_a_sign_in(raw: Any) -> bool:
    """Whether metadata that is not valid has a sign-in's name anywhere, in any
    spelling or nesting. A prompt that only mentions one counts too: that answer
    is then kept nowhere, which is better than a password that is stored."""
    return _SIGN_IN_NAME.search(json.dumps(raw)) is not None


def _raw_items(value: Any) -> Iterator[Mapping[str, Any]]:
    """Every object with one of an item's kinds, wherever bad metadata has it."""
    if isinstance(value, Mapping):
        if "interaction_kind" in value or "answer_kind" in value:
            yield value
        value = list(value.values())
    if isinstance(value, list):
        for part in value:
            yield from _raw_items(part)


def _text(text: str, items: Iterable[Mapping[str, Any]]) -> str:
    """The message text, then each item's prompt that it does not contain, with
    the labels of its choices, one a line."""
    parts = [text] if text.strip() else []
    for item in items:
        prompt = item.get("prompt")
        if isinstance(prompt, str) and prompt.strip() and prompt.strip() not in text:
            parts.append("\n".join([prompt.strip(), *_labels(item)]))
    return "\n\n".join(parts)


def _labels(item: Mapping[str, Any]) -> Iterator[str]:
    """Each choice as the agent names it: its label, else its value."""
    choices = item.get("choice_options") or item.get("choices")
    for choice in choices if isinstance(choices, list) else ():
        if isinstance(choice, Mapping):
            choice = choice.get("label") or choice.get("value")
        if isinstance(choice, str):
            yield choice


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        yield from _strings(list(value.values()))
    elif isinstance(value, list):
        for part in value:
            yield from _strings(part)


def _redacted(
    items: Sequence[HITLQuestionSpec], public: Callable[[str], str]
) -> tuple[HITLQuestionSpec, ...] | None:
    """The questions as the client may read them; None when one could no longer
    be answered: it is not valid any more, or an id or a choice changed."""

    def shown(value: Any) -> Any:
        if isinstance(value, str):
            return public(value)
        if isinstance(value, dict):
            return {key: shown(part) for key, part in value.items()}
        return [shown(part) for part in value] if isinstance(value, list) else value

    redacted = []
    for item in items:
        try:
            copy = HITLQuestionSpec.model_validate(shown(item.model_dump(mode="json")))
        except ValueError:
            return None
        if (copy.question_id, copy.choices) != (item.question_id, item.choices):
            return None
        redacted.append(copy)
    return tuple(redacted)


@dataclass(frozen=True, slots=True)
class AnswerMessage:
    """The answer to an agent's question as the next message of its task. It may
    hold a password or a code, so its ``repr`` shows none of it."""

    message_id: str
    text: str = field(repr=False)
    metadata: dict[str, Any] | None = field(default=None, repr=False)


def answer_message(
    answer: QuestionAnswer,
    *,
    question_id: str,
    interaction_id: str | None,
    decision_ids: Sequence[str],
) -> AnswerMessage:
    """The text part, and the typed answer when the agent asked a typed question.
    The message id is a digest of the question id, so one question has one."""
    identity = message_id(question_id)
    if answer.text is not None:
        return AnswerMessage(identity, answer.text)
    if answer.items is not None:
        answers = list(answer.items)
    elif decision_ids:
        decided = HITLPolicyDecisionAnswer(
            decision=HITLPolicyDecision.APPROVE
            if answer.decision == "approve"
            else HITLPolicyDecision.DENY
        )
        answers = [
            HITLQuestionAnswer(question_id=decision_id, answer=decided)
            for decision_id in decision_ids
        ]
    else:
        return AnswerMessage(identity, str(answer.decision))
    lines = [f"{item.question_id}: {_answer_text(item.answer)}" for item in answers]
    typed = [item.model_dump(mode="json") for item in answers]
    return AnswerMessage(
        identity,
        "\n".join(lines) or "continue",
        {
            "schema_version": 1,
            "interaction_id": interaction_id,
            "interaction_revision": 1,
            "answer_digest": _digest(typed),
            "answers": typed,
        },
    )


def _answer_text(answer: HITLAnswer) -> str:
    match answer:
        case HITLTextAnswer():
            return answer.text
        case HITLSingleChoiceAnswer():
            return answer.choice or answer.other or ""
        case HITLMultiChoiceAnswer():
            other = [answer.other] if answer.other is not None else []
            return ", ".join([*answer.choices, *other])
        case HITLConfirmationAnswer():
            return str(answer.confirmed)
        case HITLPolicyDecisionAnswer():
            return answer.decision.value
    raise ValueError("an answer kind no question has")


def _digest(value: object) -> str:
    canonical = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


__all__ = ["MAX_QUESTION_CHARS", "AnswerMessage", "answer_message", "read_question"]
