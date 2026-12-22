import pytest
from pydantic import TypeAdapter, ValidationError

from common.dto.hitl import (
    HITLAnswer,
    HITLAnswerKind,
    HITLAuthorizationResultAnswer,
    HITLCancelCommand,
    HITLInteractionKind,
    HITLPolicyDecisionAnswer,
    HITLQuestionAnswer,
    HITLQuestionSpec,
)


def test_hitl_contract_enum_values_are_stable():
    assert {item.value for item in HITLInteractionKind} == {
        "questionnaire",
        "auth_challenge",
        "policy_decision",
    }
    assert {item.value for item in HITLAnswerKind} == {
        "text",
        "single_choice",
        "multi_choice",
        "confirmation",
        "authorization_result",
        "policy_decision",
    }
    assert "cancel" not in {item.value for item in HITLAnswerKind}


def test_hitl_answer_union_is_discriminated_and_strict():
    adapter = TypeAdapter(HITLAnswer)

    answer = adapter.validate_python({"kind": "single_choice", "choice": "option-a"})
    assert answer.kind == HITLAnswerKind.SINGLE_CHOICE

    with pytest.raises(ValidationError):
        adapter.validate_python({"kind": "cancel", "reason": "changed mind"})
    with pytest.raises(ValidationError):
        adapter.validate_python(
            {"kind": "confirmation", "confirmed": True, "unexpected": "field"}
        )


def test_auth_contract_accepts_only_an_opaque_reference_and_rejects_secrets():
    answer = HITLAuthorizationResultAnswer(
        authorization_reference="authref:opaque-result-id"
    )
    assert answer.authorization_reference == "authref:opaque-result-id"
    assert "secret" not in HITLAuthorizationResultAnswer.model_fields
    assert "text" not in HITLAuthorizationResultAnswer.model_fields

    with pytest.raises(ValidationError):
        HITLAuthorizationResultAnswer(
            authorization_reference="authref:result-1",
            secret="plaintext-secret",
        )
    with pytest.raises(ValidationError):
        HITLAuthorizationResultAnswer(
            authorization_reference="plaintext-password-or-token",
        )
    with pytest.raises(ValidationError):
        HITLQuestionSpec(
            question_id="auth-1",
            interaction_kind="auth_challenge",
            prompt="Authorize access",
            answer_kind="text",
        )


def test_security_sensitive_scalars_are_strict():
    adapter = TypeAdapter(HITLAnswer)
    with pytest.raises(ValidationError):
        adapter.validate_python({"kind": "confirmation", "confirmed": "yes"})
    with pytest.raises(ValidationError):
        HITLCancelCommand(
            interaction_id="interaction-1",
            expected_interaction_version="1",
            client_request_id="request-1",
        )


def test_policy_answer_requires_approve_or_deny_and_bounds_optional_reason():
    answer = HITLPolicyDecisionAnswer(decision="deny", reason="Insufficient scope")
    assert answer.decision.value == "deny"

    with pytest.raises(ValidationError):
        HITLPolicyDecisionAnswer(decision="abstain")
    with pytest.raises(ValidationError):
        HITLPolicyDecisionAnswer(decision="approve", reason="x" * 1_001)


def test_question_choice_inventory_and_answer_selection_are_validated():
    with pytest.raises(ValidationError):
        HITLQuestionSpec(
            question_id="q-1",
            interaction_kind="questionnaire",
            prompt="Choose one",
            answer_kind="single_choice",
        )
    with pytest.raises(ValidationError):
        HITLQuestionSpec(
            question_id="q-1",
            interaction_kind="questionnaire",
            prompt="Choose one",
            answer_kind="single_choice",
            choices=["a", "a"],
        )

    question = HITLQuestionSpec(
        question_id="q-1",
        interaction_kind="questionnaire",
        prompt="Choose one",
        answer_kind="single_choice",
        choices=["a", "b"],
    )
    accepted = HITLQuestionAnswer(
        question_id="q-1",
        answer={"kind": "single_choice", "choice": "a"},
    )
    question.validate_answer(accepted)

    rejected = HITLQuestionAnswer(
        question_id="q-1",
        answer={"kind": "single_choice", "choice": "not-in-inventory"},
    )
    with pytest.raises(ValueError, match="inventory"):
        question.validate_answer(rejected)


def test_cancel_is_a_versioned_command_not_an_answer():
    with pytest.raises(ValidationError):
        HITLCancelCommand(
            interaction_id="interaction-1",
            expected_interaction_version=0,
            client_request_id="request-1",
        )

    command = HITLCancelCommand(
        interaction_id="interaction-1",
        expected_interaction_version=1,
        client_request_id="request-1",
        reason="No longer needed",
    )
    assert command.expected_interaction_version == 1
