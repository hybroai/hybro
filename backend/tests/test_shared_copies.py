"""Every copy of a shared rule gives the same written-out answers.

The bundled orchestrator has its own copy of some rules of the core, because
it may not import the core's internals. The lists below name every module that
holds a copy; the cases and their answers are in ``tests/_shared_cases.py``.
"""

from __future__ import annotations

import importlib

import pytest

from common.dto import ExecutionRequest
from tests._shared_cases import (
    FINGERPRINT_CASES,
    REQUEST_SUMMARY_CASES,
    TOOL_NAME_CASES,
)

FINGERPRINT_COPIES = ["execution.idempotency"]
REQUEST_SUMMARY_COPIES = ["execution.orchestrator.public_projection"]
TOOL_NAME_COPIES = ["execution.orchestrator.tools"]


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
