"""Dependency-neutral contracts for the next HITL lifecycle.

These contracts intentionally have no dependency on persistence, routing, or
application services.  R0 defines them without changing the existing HITL API.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Iterable
from enum import StrEnum
from typing import Annotated, Any, Literal, Self

from pydantic import (
    ConfigDict,
    Field,
    JsonValue,
    SerializerFunctionWrapHandler,
    StrictBool,
    StringConstraints,
    field_validator,
    model_serializer,
    model_validator,
)

from common.dto.base import FrozenDTO

_NonBlankId = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=256),
]
_Prompt = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=10_000),
]
_ShortReason = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=1_000),
]
_AuthorizationReference = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        pattern=r"^authref:[A-Za-z0-9._-]{1,200}$",
    ),
]
_StrictVersion = Annotated[int, Field(strict=True, ge=1)]
_Header = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=40),
]
_ChoiceLabel = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=200),
]
_ChoiceDescription = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=500),
]
_OtherText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=1_000),
]


class HITLInteractionKind(StrEnum):
    QUESTIONNAIRE = "questionnaire"
    AUTH_CHALLENGE = "auth_challenge"
    POLICY_DECISION = "policy_decision"


# The interaction kinds a session may hold for its client.
ClientQuestionKind = Literal["questionnaire", "policy_decision", "auth_challenge"]


def held_for_client(member_kinds: Iterable[str], held_kinds: Collection[str]) -> bool:
    """Whether every member of one interaction shares a kind held for a client.

    A mixed-kind interaction surfaces to the owner as it does today, so a
    client always reads one kind.
    """
    kinds = set(member_kinds)
    return len(kinds) == 1 and kinds <= set(held_kinds)


class HITLApplicationRoute(StrEnum):
    SUPERVISOR_RUN = "supervisor_run"
    SESSION_STEP = "session_step"


class HITLPublicSource(StrEnum):
    SUPERVISOR = "supervisor"
    AGENT = "agent"
    SYSTEM = "system"


class HITLEvidenceOrigin(StrEnum):
    """Where the need for human evidence was observed."""

    AGENT = "agent"
    SUPERVISOR = "supervisor"
    SYSTEM = "system"


class HITLAnswerKind(StrEnum):
    TEXT = "text"
    SINGLE_CHOICE = "single_choice"
    MULTI_CHOICE = "multi_choice"
    CONFIRMATION = "confirmation"
    AUTHORIZATION_RESULT = "authorization_result"
    POLICY_DECISION = "policy_decision"


class HITLPolicyDecision(StrEnum):
    APPROVE = "approve"
    DENY = "deny"


class _HITLContract(FrozenDTO):
    model_config = ConfigDict(frozen=True, extra="forbid")


class HITLTextAnswer(_HITLContract):
    kind: Literal[HITLAnswerKind.TEXT] = HITLAnswerKind.TEXT
    text: _Prompt


class HITLSingleChoiceAnswer(_HITLContract):
    """One listed choice, or free text when the question allows Other."""

    kind: Literal[HITLAnswerKind.SINGLE_CHOICE] = HITLAnswerKind.SINGLE_CHOICE
    choice: _NonBlankId | None = None
    other: _OtherText | None = None

    @model_validator(mode="after")
    def validate_one_selection(self) -> Self:
        if (self.choice is None) == (self.other is None):
            raise ValueError("answer exactly one of choice or other")
        return self


class HITLMultiChoiceAnswer(_HITLContract):
    """Listed choices, plus free text when the question allows Other."""

    kind: Literal[HITLAnswerKind.MULTI_CHOICE] = HITLAnswerKind.MULTI_CHOICE
    choices: list[_NonBlankId] = Field(default_factory=list, max_length=100)
    other: _OtherText | None = None

    @model_validator(mode="after")
    def validate_choices(self) -> Self:
        if len(set(self.choices)) != len(self.choices):
            raise ValueError("choices must be unique")
        if not self.choices and self.other is None:
            raise ValueError("answer at least one choice or other")
        return self


class HITLConfirmationAnswer(_HITLContract):
    kind: Literal[HITLAnswerKind.CONFIRMATION] = HITLAnswerKind.CONFIRMATION
    confirmed: StrictBool


class HITLAuthorizationResultAnswer(_HITLContract):
    """Reference issued and resolved by a trusted auth adapter, never user text."""

    kind: Literal[HITLAnswerKind.AUTHORIZATION_RESULT] = (
        HITLAnswerKind.AUTHORIZATION_RESULT
    )
    authorization_reference: _AuthorizationReference


class HITLPolicyDecisionAnswer(_HITLContract):
    kind: Literal[HITLAnswerKind.POLICY_DECISION] = HITLAnswerKind.POLICY_DECISION
    decision: HITLPolicyDecision
    reason: _ShortReason | None = None


HITLAnswer = Annotated[
    HITLTextAnswer
    | HITLSingleChoiceAnswer
    | HITLMultiChoiceAnswer
    | HITLConfirmationAnswer
    | HITLAuthorizationResultAnswer
    | HITLPolicyDecisionAnswer,
    Field(discriminator="kind"),
]


class HITLChoiceOption(_HITLContract):
    """Presentation for one choice; ``value`` is what the answer carries."""

    value: _NonBlankId
    label: _ChoiceLabel | None = None
    description: _ChoiceDescription | None = None


class HITLQuestionSpec(_HITLContract):
    """Immutable question definition used to validate a typed answer.

    ``choices`` may be sent as strings or as ``{value, label, description}``
    objects; objects are split into the ``choices`` values and
    ``choice_options``. ``header`` is a short label for the question and
    ``allow_other`` lets a choice question also take a free-text answer.
    """

    question_id: _NonBlankId
    interaction_kind: HITLInteractionKind
    header: _Header | None = None
    prompt: _Prompt
    answer_kind: HITLAnswerKind
    required: StrictBool = True
    choices: list[_NonBlankId] | None = Field(
        default=None, min_length=2, max_length=100
    )
    choice_options: list[HITLChoiceOption] | None = None
    allow_other: StrictBool = False

    @model_validator(mode="before")
    @classmethod
    def split_described_choices(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        choices = data.get("choices")
        if not isinstance(choices, list) or not any(
            isinstance(choice, dict) for choice in choices
        ):
            return data
        if data.get("choice_options") is not None:
            raise ValueError("send described choices in choices only")
        options = [
            choice if isinstance(choice, dict) else {"value": choice}
            for choice in choices
        ]
        return {
            **data,
            "choices": [option.get("value") for option in options],
            "choice_options": options,
        }

    @model_validator(mode="after")
    def validate_structure(self) -> Self:
        choice_kinds = {
            HITLAnswerKind.SINGLE_CHOICE,
            HITLAnswerKind.MULTI_CHOICE,
        }
        if self.answer_kind in choice_kinds:
            if self.choices is None:
                raise ValueError("choice questions require a choice inventory")
            if len(set(self.choices)) != len(self.choices):
                raise ValueError("question choices must be unique")
        elif self.choices is not None:
            raise ValueError("only choice questions may define choices")
        elif self.allow_other:
            raise ValueError("only choice questions may allow Other answers")
        if (
            self.choice_options is not None
            and [option.value for option in self.choice_options] != self.choices
        ):
            raise ValueError("choice_options must match choices")

        permitted_by_interaction = {
            HITLInteractionKind.QUESTIONNAIRE: {
                HITLAnswerKind.TEXT,
                HITLAnswerKind.SINGLE_CHOICE,
                HITLAnswerKind.MULTI_CHOICE,
                HITLAnswerKind.CONFIRMATION,
            },
            HITLInteractionKind.AUTH_CHALLENGE: {HITLAnswerKind.AUTHORIZATION_RESULT},
            HITLInteractionKind.POLICY_DECISION: {HITLAnswerKind.POLICY_DECISION},
        }
        if self.answer_kind not in permitted_by_interaction[self.interaction_kind]:
            raise ValueError(
                f"{self.interaction_kind.value} does not accept "
                f"{self.answer_kind.value} answers"
            )
        return self

    @model_serializer(mode="wrap")
    def omit_unset_presentation(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, Any]:
        # Specs without presentation keep their earlier dump, so interaction
        # fingerprints persisted before these fields existed still match.
        data = handler(self)
        for key, unset in (
            ("header", None),
            ("choice_options", None),
            ("allow_other", False),
        ):
            if key in data and data[key] == unset:
                del data[key]
        return data

    def validate_answer(self, answer: HITLQuestionAnswer) -> None:
        """Validate answer identity, kind, and selections against this question."""

        if answer.question_id != self.question_id:
            raise ValueError("answer question_id does not match question")
        if answer.answer.kind != self.answer_kind:
            raise ValueError("answer kind does not match question")
        if (
            isinstance(answer.answer, HITLSingleChoiceAnswer | HITLMultiChoiceAnswer)
            and answer.answer.other is not None
            and not self.allow_other
        ):
            raise ValueError("this question does not allow Other answers")
        if isinstance(answer.answer, HITLSingleChoiceAnswer):
            if answer.answer.choice is not None and (
                self.choices is None or answer.answer.choice not in self.choices
            ):
                raise ValueError("answer choice is not in the question inventory")
        if isinstance(answer.answer, HITLMultiChoiceAnswer):
            inventory = set(self.choices or ())
            if not set(answer.answer.choices).issubset(inventory):
                raise ValueError("answer choices are not in the question inventory")


class A2AInteractionSpec(_HITLContract):
    """Typed interaction advertised by a remote agent in A2A message metadata."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    schema_version: Literal[1]
    interaction_id: _NonBlankId
    questions: list[HITLQuestionSpec] = Field(min_length=1, max_length=100)

    @field_validator("schema_version", mode="before")
    @classmethod
    def validate_strict_schema_version(cls, value: object) -> object:
        if type(value) is not int or value != 1:
            raise ValueError("schema_version must be the integer literal 1")
        return value

    @model_validator(mode="after")
    def validate_unique_question_ids(self) -> Self:
        question_ids = [question.question_id for question in self.questions]
        if len(set(question_ids)) != len(question_ids):
            raise ValueError("question_id values must be unique")
        return self

    def validate_answers(self, answers: list[HITLQuestionAnswer]) -> None:
        """Every required question answered once; optional ones may be skipped."""

        inventory = {question.question_id: question for question in self.questions}
        answered = [answer.question_id for answer in answers]
        if len(set(answered)) != len(answered):
            raise ValueError("each question may be answered only once")
        if not set(answered).issubset(inventory):
            raise ValueError("HITL answer inventory does not match")
        required = {
            question.question_id for question in self.questions if question.required
        }
        if not required.issubset(answered):
            raise ValueError("HITL answer inventory is missing a required question")
        for answer in answers:
            inventory[answer.question_id].validate_answer(answer)


class HITLQuestionAnswer(_HITLContract):
    question_id: _NonBlankId
    answer: HITLAnswer


class HITLCancelCommand(_HITLContract):
    interaction_id: _NonBlankId
    expected_interaction_version: _StrictVersion
    client_request_id: _NonBlankId
    reason: _ShortReason | None = None


class ClientAnswerItem(FrozenDTO):
    """One item's raw answer from a client; Execution validates against the spec."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    item_id: _NonBlankId
    value: JsonValue


class ClientQuestionItem(FrozenDTO):
    """One question of an interaction, as a client reads it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    item_id: _NonBlankId
    label: str | None = None
    text: str
    answer_kind: HITLAnswerKind
    choices: list[str] | None = None
    choice_options: list[HITLChoiceOption] | None = None
    allow_other: bool = False
    required: bool = True


class ClientQuestion(FrozenDTO):
    """One interaction a Session's client may read."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    interaction_id: _NonBlankId
    interaction_revision: _StrictVersion
    call_record_id: _NonBlankId
    member_kinds: list[str]
    items: list[ClientQuestionItem]
    run_id: _NonBlankId
    user_message_id: _NonBlankId
    client_request_id: str | None = None
    run_client_question_kinds: list[str] = Field(default_factory=list)
    held: bool = False
    published: bool = False
    abandoned: bool = False
    agent_label: str | None = None
    # The question's round: on the client's list, the number of replies on
    # its call; on a Run's list, the latest round recorded for it.
    round: int = Field(default=0, ge=0, le=100)
    # The summaries of the client's replies to this interaction, in order,
    # and the round of the latest one.
    reply_summaries: list[str] = Field(default_factory=list)
    reply_round: int | None = Field(default=None, ge=0, le=100)


class PassOnStage(FrozenDTO):
    """Where a client's pass on stands in its Run, ahead of the room log.

    ``passing_on``: the Run recorded the pass on and the kernel will publish
    it. ``canceled``: it was recorded but will never be published (the Run
    is canceling or ended, the publication was refused, or the call moved
    on first). No stage: the question reached publication, and the log has
    its own records.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    interaction_id: _NonBlankId
    round: int = Field(ge=0, le=100)
    stage: Literal["passing_on", "canceled"]


class HITLRouteSnapshot(_HITLContract):
    """Immutable application target captured when an interaction is created."""

    schema_version: Literal[1] = 1
    route: HITLApplicationRoute
    orchestration_run_id: _NonBlankId | None = None
    task_id: _NonBlankId | None = None
    context_id: _NonBlankId | None = None
    continuation_message_id: _NonBlankId | None = None
    agent_id: _NonBlankId | None = None
    session_id: _NonBlankId | None = None
    step_id: _NonBlankId | None = None

    @model_validator(mode="after")
    def validate_route(self) -> Self:
        a2a_fields = (
            "task_id",
            "context_id",
            "continuation_message_id",
            "agent_id",
        )
        if any(getattr(self, field_name) is not None for field_name in a2a_fields):
            raise ValueError(f"{self.route.value} must not include an A2A target")
        if self.route == HITLApplicationRoute.SESSION_STEP:
            if self.session_id is None or self.step_id is None:
                raise ValueError("session_step requires session_id and step_id")
            if self.orchestration_run_id is not None:
                raise ValueError("session_step must not include a Run")
            return self
        if self.orchestration_run_id is None:
            raise ValueError("supervisor_run requires orchestration_run_id")
        if self.session_id is not None or self.step_id is not None:
            raise ValueError("supervisor_run must not include a Step")
        return self

    def _fingerprint_payload(self) -> dict[str, object]:
        """Canonical fingerprint input with literal stored keys, None included."""

        return {
            "schema_version": self.schema_version,
            "route": self.route.value,
            "orchestration_run_id": self.orchestration_run_id,
            "task_id": self.task_id,
            "context_id": self.context_id,
            "continuation_message_id": self.continuation_message_id,
            "agent_id": self.agent_id,
            "session_id": self.session_id,
            "step_id": self.step_id,
        }

    @property
    def fingerprint(self) -> str:
        """SHA-256 of the snapshot's canonical JSON representation.

        The hash is persisted as ``route_fingerprint`` and recomputed during
        validation, so its input uses literal keys independent of attribute names.
        """

        canonical = self._fingerprint_payload()
        canonical_json = json.dumps(
            {key: value for key, value in canonical.items() if value is not None},
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        return hashlib.sha256(canonical_json.encode()).hexdigest()


__all__ = [
    "A2AInteractionSpec",
    "ClientQuestion",
    "ClientAnswerItem",
    "ClientQuestionItem",
    "ClientQuestionKind",
    "HITLAnswer",
    "HITLAnswerKind",
    "HITLApplicationRoute",
    "HITLAuthorizationResultAnswer",
    "HITLCancelCommand",
    "HITLChoiceOption",
    "HITLConfirmationAnswer",
    "HITLEvidenceOrigin",
    "HITLInteractionKind",
    "HITLMultiChoiceAnswer",
    "HITLPolicyDecision",
    "HITLPolicyDecisionAnswer",
    "HITLPublicSource",
    "HITLQuestionAnswer",
    "HITLQuestionSpec",
    "HITLRouteSnapshot",
    "HITLSingleChoiceAnswer",
    "HITLTextAnswer",
    "PassOnStage",
    "held_for_client",
]
