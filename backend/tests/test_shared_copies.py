"""Every copy of a shared rule gives the same written-out answers.

The bundled orchestrator has its own copy of some rules, because it may not
import the core's internals. The lists below name every module that holds a
copy; the cases and their answers are in ``tests/_shared_cases.py``. A rule
whose core copy is gone keeps its written-out answers for the chat's copy.
"""

from __future__ import annotations

import importlib

import pytest

from common.dto import ExecutionRequest
from common.dto.hitl import HITLAnswerKind, HITLInteractionKind, HITLQuestionSpec
from tests._shared_cases import (
    FINGERPRINT_CASES,
    REQUEST_SUMMARY_CASES,
    TOOL_NAME_CASES,
)

FINGERPRINT_COPIES = ["chat.orchestrator.contracts.fingerprint"]
REQUEST_SUMMARY_COPIES = ["chat.orchestrator.contracts.public_projection"]
TOOL_NAME_COPIES = ["chat.orchestrator.contracts.tools"]


@pytest.mark.parametrize("module", FINGERPRINT_COPIES)
@pytest.mark.parametrize(
    ("request_", "expected"),
    [
        pytest.param(values, digest, id=name)
        for name, values, digest in FINGERPRINT_CASES
    ],
)
def test_the_request_fingerprint(module, request_, expected):
    copy = importlib.import_module(module)

    assert (
        copy.build_execution_request_fingerprint(ExecutionRequest(**request_))
        == expected
    )
    assert copy.IDEMPOTENCY_FINGERPRINT_VERSION == 2


@pytest.mark.parametrize("module", REQUEST_SUMMARY_COPIES)
@pytest.mark.parametrize(
    ("arguments", "limit", "secrets", "expected"),
    [pytest.param(*case[1:], id=case[0]) for case in REQUEST_SUMMARY_CASES],
)
def test_the_request_summary(module, arguments, limit, secrets, expected):
    copy = importlib.import_module(module)

    summary = copy._public_request_summary(arguments, limit, secret_values=secrets)

    assert summary == expected


@pytest.mark.parametrize("module", TOOL_NAME_COPIES)
@pytest.mark.parametrize(("agent_id", "skill_id", "expected"), TOOL_NAME_CASES)
def test_the_tool_name(module, agent_id, skill_id, expected):
    copy = importlib.import_module(module)

    assert copy.deterministic_tool_name(agent_id, skill_id) == expected


ANSWER_COPIES = ["chat.orchestrator.contracts.answers"]


@pytest.mark.parametrize("module", ANSWER_COPIES)
@pytest.mark.parametrize(
    ("allow_other", "choices", "other"),
    [(True, ["a"], "c, d"), (False, ["a", "c", "d"], None)],
)
def test_a_multi_choice_answers_text(module, allow_other, choices, other):
    """Without "Other", an unlisted choice stays one, for the check to refuse."""
    question = HITLQuestionSpec(
        question_id="q-1",
        interaction_kind=HITLInteractionKind.QUESTIONNAIRE,
        prompt="Which dates?",
        answer_kind=HITLAnswerKind.MULTI_CHOICE,
        choices=["a", "b"],
        allow_other=allow_other,
    )

    answer = importlib.import_module(module)._answer_for_question(question, "a, c,, d")

    assert (answer.choices, answer.other) == (choices, other)


def test_both_redaction_modules_name_each_other():
    core = importlib.import_module("common.public_text")
    ours = importlib.import_module("chat.orchestrator.contracts.public_text")

    assert "chat/orchestrator/contracts/public_text.py" in (core.__doc__ or "")
    assert "common/public_text.py" in (ours.__doc__ or "")
