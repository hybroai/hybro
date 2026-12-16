"""Every copy of a shared rule gives the same written-out answers.

The bundled orchestrator has its own copy of some rules of the core, because
it may not import the core's internals. The lists below name every module that
holds a copy; the cases and their answers are in ``tests/_shared_cases.py``.
"""

from __future__ import annotations

import importlib
import inspect
from datetime import datetime

import pytest
from pydantic import BaseModel

from chat.orchestrator.contracts import models as chat_models
from common.dto import ExecutionRequest
from common.dto.hitl import HITLAnswerKind, HITLInteractionKind, HITLQuestionSpec
from execution.orchestrator import models as core_models
from tests._shared_cases import (
    FINGERPRINT_CASES,
    REQUEST_SUMMARY_CASES,
    TOOL_NAME_CASES,
)

FINGERPRINT_COPIES = [
    "execution.idempotency",
    "chat.orchestrator.contracts.fingerprint",
]
REQUEST_SUMMARY_COPIES = [
    "execution.orchestrator.public_projection",
    "chat.orchestrator.contracts.public_projection",
]
TOOL_NAME_COPIES = ["execution.orchestrator.tools", "chat.orchestrator.contracts.tools"]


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


ANSWER_COPIES = [
    "execution.orchestrator_routing",
    "chat.orchestrator.contracts.answers",
]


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


# -- stored types ----------------------------------------------------------------


def _models(module) -> dict[str, type[BaseModel]]:
    return {
        name: value
        for name, value in vars(module).items()
        if inspect.isclass(value)
        and issubclass(value, BaseModel)
        and value.__module__ == module.__name__
    }


SHARED_MODELS = sorted(_models(chat_models).keys() & _models(core_models).keys())


def test_the_package_has_its_own_copy_of_the_run_state():
    assert {"OrchestratorRunState", "ToolCallBatch", "OrchestratorProfile"} <= set(
        SHARED_MODELS
    )


@pytest.mark.parametrize("name", SHARED_MODELS)
def test_a_copied_model_accepts_and_writes_the_same_document(name):
    """Chat turns stored before the move must load: no field, default, alias,
    limit or ``extra`` rule may differ from the core's."""
    ours, core = _models(chat_models)[name], _models(core_models)[name]

    assert ours is not core
    assert ours.model_config == core.model_config
    assert ours.model_json_schema() == core.model_json_schema()
    assert list(ours.model_fields) == list(core.model_fields)
    assert _written_defaults(ours) == _written_defaults(core)
    assert _validators(ours) == _validators(core)


def _written_defaults(model: type[BaseModel]) -> dict[str, tuple[object, ...]]:
    """What the JSON schema leaves out: a factory's value and the rule that
    keeps a field out of the stored document."""

    def value(factory) -> object:
        made = factory()
        if isinstance(made, datetime):
            return datetime, made.tzinfo
        return made.model_dump() if isinstance(made, BaseModel) else made

    return {
        name: (
            value(field.default_factory) if field.default_factory else None,
            inspect.getsource(field.exclude_if) if field.exclude_if else None,
        )
        for name, field in model.model_fields.items()
    }


def _validators(model: type[BaseModel]) -> dict[str, str]:
    decorators = model.__pydantic_decorators__
    return {
        name: inspect.getsource(getattr(model, name))
        for name in (*decorators.field_validators, *decorators.model_validators)
    }


def test_both_redaction_modules_name_each_other():
    core = importlib.import_module("execution.orchestrator.public_text")
    ours = importlib.import_module("chat.orchestrator.contracts.public_text")

    assert "chat/orchestrator/contracts/public_text.py" in (core.__doc__ or "")
    assert "execution/orchestrator/public_text.py" in (ours.__doc__ or "")
