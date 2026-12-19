"""Structured agent questions: headers, described choices, Other, optional.

An agent may ask several short questions in one interaction, each with a
header, suggested choices with descriptions, and a free-text "Other" answer.
These fields travel from the A2A interaction spec to the pending API, the SSE
``hitl_request`` frame, and back into typed answers for the agent.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from a2a_adapter.orchestrator_direct_client import _continuation_text
from api_gateway.routes.hitl_routes import _pending_hitl_public_payload
from common.dto import HITLRequest
from common.dto.delivery import HITLRequestEvent
from common.dto.hitl import A2AInteractionSpec, HITLQuestionAnswer, HITLQuestionSpec
from delivery.translator import to_sse_frame


def structured_spec() -> A2AInteractionSpec:
    return A2AInteractionSpec.model_validate(
        {
            "schema_version": 1,
            "interaction_id": "trip-1",
            "questions": [
                {
                    "question_id": "destination",
                    "interaction_kind": "questionnaire",
                    "header": "Destination",
                    "prompt": "Where would you like to go?",
                    "answer_kind": "single_choice",
                    "choices": [
                        {"value": "Kyoto", "description": "Temples and food"},
                        {"value": "Osaka", "label": "Osaka city"},
                    ],
                    "allow_other": True,
                },
                {
                    "question_id": "interests",
                    "interaction_kind": "questionnaire",
                    "header": "Interests",
                    "prompt": "What do you enjoy?",
                    "answer_kind": "multi_choice",
                    "choices": ["Food", "Temples"],
                    "allow_other": True,
                    "required": False,
                },
                {
                    "question_id": "budget",
                    "interaction_kind": "questionnaire",
                    "prompt": "Any budget?",
                    "answer_kind": "text",
                    "required": False,
                },
            ],
        }
    )


def answer(question_id: str, value: dict) -> HITLQuestionAnswer:
    return HITLQuestionAnswer.model_validate(
        {"question_id": question_id, "answer": value}
    )


# ── Protocol ────────────────────────────────────────────────────────────


def test_described_choices_keep_values_and_presentation():
    destination = structured_spec().questions[0]

    assert destination.header == "Destination"
    assert destination.choices == ["Kyoto", "Osaka"]
    assert [option.model_dump() for option in destination.choice_options] == [
        {"value": "Kyoto", "label": None, "description": "Temples and food"},
        {"value": "Osaka", "label": "Osaka city", "description": None},
    ]
    assert destination.allow_other is True


def test_plain_string_choices_carry_no_presentation():
    interests = structured_spec().questions[1]
    assert interests.choices == ["Food", "Temples"]
    assert interests.choice_options is None


def test_questions_without_presentation_keep_their_earlier_dump():
    # Persisted interaction fingerprints hash this dump.
    question = HITLQuestionSpec(
        question_id="q1",
        interaction_kind="questionnaire",
        prompt="Which island?",
        answer_kind="text",
    )
    assert question.model_dump(mode="json") == {
        "question_id": "q1",
        "interaction_kind": "questionnaire",
        "prompt": "Which island?",
        "answer_kind": "text",
        "required": True,
        "choices": None,
    }


def test_structured_spec_round_trips_through_its_dump():
    spec = structured_spec()
    assert A2AInteractionSpec.model_validate(spec.model_dump(mode="json")) == spec


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"header": "x" * 41}, "header"),
        ({"header": "   "}, "header"),
        ({"answer_kind": "text", "choices": None, "allow_other": True}, "Other"),
        (
            {"choices": [{"value": "Kyoto"}, {"value": "Kyoto"}]},
            "unique",
        ),
        ({"choices": [{"value": "Kyoto", "description": "x" * 501}, "Osaka"]}, "500"),
    ],
)
def test_invalid_presentation_is_rejected(overrides, message):
    question = {
        "question_id": "destination",
        "interaction_kind": "questionnaire",
        "prompt": "Where?",
        "answer_kind": "single_choice",
        "choices": ["Kyoto", "Osaka"],
        **overrides,
    }
    with pytest.raises(ValidationError, match=message):
        HITLQuestionSpec.model_validate(question)


def test_other_answers_are_accepted_only_when_allowed():
    spec = structured_spec()
    destination, interests, _ = spec.questions

    destination.validate_answer(
        answer("destination", {"kind": "single_choice", "other": "Lisbon"})
    )
    interests.validate_answer(
        answer(
            "interests",
            {"kind": "multi_choice", "choices": ["Food"], "other": "Hiking"},
        )
    )
    interests.validate_answer(
        answer("interests", {"kind": "multi_choice", "choices": [], "other": "Hiking"})
    )

    closed = destination.model_copy(update={"allow_other": False})
    with pytest.raises(ValueError, match="Other"):
        closed.validate_answer(
            answer("destination", {"kind": "single_choice", "other": "Lisbon"})
        )


@pytest.mark.parametrize(
    "value",
    [
        {"kind": "single_choice"},
        {"kind": "single_choice", "choice": "Kyoto", "other": "Lisbon"},
        {"kind": "multi_choice", "choices": []},
    ],
)
def test_choice_answers_need_exactly_one_kind_of_selection(value):
    with pytest.raises(ValidationError):
        answer("destination", value)


def test_optional_questions_may_be_skipped_but_required_ones_may_not():
    spec = structured_spec()
    destination = answer("destination", {"kind": "single_choice", "choice": "Kyoto"})

    spec.validate_answers([destination])

    with pytest.raises(ValueError, match="required"):
        spec.validate_answers([answer("budget", {"kind": "text", "text": "1500 USD"})])
    with pytest.raises(ValueError, match="inventory"):
        spec.validate_answers(
            [destination, answer("unknown", {"kind": "text", "text": "x"})]
        )
    with pytest.raises(ValueError, match="once"):
        spec.validate_answers([destination, destination])


# ── Answers to the agent ────────────────────────────────────────────────


def test_agent_receives_other_answers_as_text():
    text = _continuation_text(
        [
            answer("destination", {"kind": "single_choice", "other": "Lisbon"}),
            answer(
                "interests",
                {"kind": "multi_choice", "choices": ["Food"], "other": "Hiking"},
            ),
        ]
    )
    assert text == "destination: Lisbon\ninterests: Food, Hiking"


# ── Public delivery ─────────────────────────────────────────────────────


def _presentation(question: HITLQuestionSpec) -> dict:
    """The question's presentation fields, as the step path sends them."""
    return {
        "header": question.header,
        "required": question.required,
        "allow_other": question.allow_other,
        "choices": list(question.choices) if question.choices else None,
        "choice_options": question.choice_options,
    }


EXPECTED_DESTINATION = {
    "header": "Destination",
    "required": True,
    "allow_other": True,
    "choices": ["Kyoto", "Osaka"],
    "choice_options": [
        {"value": "Kyoto", "description": "Temples and food"},
        {"value": "Osaka", "label": "Osaka city"},
    ],
}


def test_hitl_request_frames_carry_the_presentation():
    questions = structured_spec().questions
    frames = [
        to_sse_frame(
            HITLRequestEvent(
                conversation_id="room-1",
                request_id=question.question_id,
                message_id="message-1",
                source="agent",
                prompt=question.prompt,
                prompt_type=question.answer_kind,
                interaction_id="trip-1",
                question_count=len(questions),
                question_index=index,
                **_presentation(question),
            ),
            timestamp=datetime(2026, 10, 15, tzinfo=UTC),
        )["data"]
        for index, question in enumerate(questions)
    ]

    assert {key: frames[0].get(key) for key in EXPECTED_DESTINATION} == (
        EXPECTED_DESTINATION
    )
    assert frames[1]["required"] is False
    assert "choice_options" not in frames[1]
    assert "header" not in frames[2]
    assert frames[2]["allow_other"] is False


def test_pending_questions_carry_the_presentation():
    questions = structured_spec().questions
    payloads = [
        _pending_hitl_public_payload(
            HITLRequest(
                request_id=question.question_id,
                conversation_id="room-1",
                user_message_id="user-1",
                source="agent",
                prompt=question.prompt,
                prompt_type=question.answer_kind,
                interaction_id="trip-1",
                question_count=len(questions),
                question_index=index,
                **_presentation(question),
            )
        )
        for index, question in enumerate(questions)
    ]

    assert {key: payloads[0].get(key) for key in EXPECTED_DESTINATION} == (
        EXPECTED_DESTINATION
    )
    assert payloads[1]["required"] is False
    assert payloads[2]["allow_other"] is False
    assert "header" not in payloads[2]
