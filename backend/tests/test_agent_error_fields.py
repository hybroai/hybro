"""An agent's own error code and message travel in fields of their own.

An agent's message is sanitized whole and then cut to 500 characters; one over
32,000 characters is dropped. ``error_code`` and ``error_message`` keep Hybro's
codes only. Chat shows the agent's code and message in the model's transcript.
"""

from __future__ import annotations

import json
from hashlib import sha256

import pytest

from chat.orchestrator.contracts.models import (
    TextPart as ResultTextPart,
)
from chat.orchestrator.contracts.models import (
    ToolBatchEntry,
    ToolCallBatch,
    ToolResult,
    ToolResultMessage,
)
from chat.orchestrator.contracts.run_state import _flush_batch
from chat.orchestrator.contracts.transcript import agent_messages_to_model
from common.public_text import (
    MAX_AGENT_ERROR_INPUT_CHARS,
    MAX_AGENT_ERROR_MESSAGE_CHARS,
    public_agent_error_text,
)
from tests._kept_helpers import NOW
from tests.test_orchestrator_transcript import assistant
from tests.test_orchestrator_transcript import result as transcript_result

SECRET = "sk-live-0123456789abcdefghij"


def _keep(text: str) -> str:
    """The public text with no configured secret values."""
    return public_agent_error_text(text, secret_values=())


# -- The public text: sanitize whole, then cut once --------------------------------


def test_a_secret_across_character_500_is_redacted_with_no_part_left():
    message = "a" * 490 + SECRET + " tail"
    text = public_agent_error_text(message, secret_values=(SECRET,))

    assert len(text) <= MAX_AGENT_ERROR_MESSAGE_CHARS
    assert SECRET[:5] not in text
    assert text == "a" * 490 + "[REDACTED]"


def test_a_bearer_token_across_character_500_is_redacted_with_no_part_left():
    token = "abcdefghijklmnopqrstuvwxyz0123456789ABCDEF"
    message = "a" * 480 + f" Bearer {token} more"
    text = _keep(message)

    assert len(text) <= MAX_AGENT_ERROR_MESSAGE_CHARS
    assert token[:6] not in text
    assert "[REDACTED]" in text


def test_a_message_full_of_short_secrets_is_at_most_500():
    secret = "s3cr"
    text = public_agent_error_text(secret * 400, secret_values=(secret,))

    assert len(text) == MAX_AGENT_ERROR_MESSAGE_CHARS
    assert secret not in text


@pytest.mark.parametrize(
    "message",
    [
        "The service could not do it",
        "See https://agent.example/errors/quota",
        "Retry later, the token",
    ],
)
def test_an_ordinary_ending_is_stored_whole(message):
    assert _keep(f"  {message}  ") == message


def test_a_message_over_the_input_bound_is_dropped():
    over = "word " * (MAX_AGENT_ERROR_INPUT_CHARS // 5) + "x"
    assert len(over.strip()) > MAX_AGENT_ERROR_INPUT_CHARS
    at_bound = "y" * MAX_AGENT_ERROR_INPUT_CHARS

    assert _keep(over) == ""
    assert _keep(f"  {at_bound}  ") == "y" * MAX_AGENT_ERROR_MESSAGE_CHARS
    assert MAX_AGENT_ERROR_INPUT_CHARS == 32_000


# -- The stream, poll and push paths ----------------------------------------------


# -- The stored models ------------------------------------------------------------


def _result(**updates) -> ToolResult:
    values = {
        "call_id": "call-1",
        "tool_name": "agent_abc",
        "status": "failed",
        "content": [ResultTextPart(text="it failed")],
        "artifact_refs": ["/api/v1/files/file-1/content"],
        "error_code": None,
        "error_message": None,
    }
    values.update(updates)
    return ToolResult(**values)


def test_a_result_without_an_agent_error_dumps_exactly_as_before():
    result = _result(error_code="tool_execution_failed", error_message="boom")

    dumped = json.loads(result.model_dump_json())
    assert "agent_error_code" not in dumped
    assert "agent_error_message" not in dumped
    expected = (
        '{"call_id":"call-1","tool_name":"agent_abc","status":"failed",'
        '"content":[{"kind":"text","text":"it failed"}],'
        '"artifact_refs":["/api/v1/files/file-1/content"],'
        '"error_code":"tool_execution_failed","error_message":"boom"}'
    )
    assert result.model_dump_json() == expected
    assert (
        sha256(result.model_dump_json().encode()).hexdigest()
        == sha256(expected.encode()).hexdigest()
    )


def test_a_result_with_an_agent_error_round_trips():
    result = _result(agent_error_code="quota", agent_error_message="No quota.")

    assert ToolResult.model_validate_json(result.model_dump_json()) == result
    assert json.loads(result.model_dump_json())["agent_error_code"] == "quota"


def test_a_stored_document_without_the_fields_reads_them_as_none():
    stored = json.loads(_result().model_dump_json())

    read = ToolResult.model_validate(stored)

    assert (read.agent_error_code, read.agent_error_message) == (None, None)


# -- Chat shows what it shows today -----------------------------------------------


def _transcript_text(message: ToolResultMessage) -> str:
    return agent_messages_to_model([assistant(), message])[1].content[0].content[0].text


def test_the_transcript_shows_the_agents_code_and_message():
    failed = transcript_result().model_copy(
        update={
            "status": "failed",
            "is_error": True,
            "agent_error_code": "llm_quota_exceeded",
            "agent_error_message": "Quota exceeded",
        }
    )

    text = _transcript_text(failed)

    assert "[agent error code: llm_quota_exceeded]" in text
    assert "Quota exceeded" in text


def test_the_agents_message_reaches_the_model_only_as_a_diagnostic_result():
    """Also one with no agent code, from the task's status text."""
    failed = transcript_result().model_copy(
        update={
            "status": "failed",
            "is_error": True,
            "error_code": "agent_failed",
            "error_message": "The agent failed the task.",
            "agent_error_message": "In use by another.",
        }
    )

    messages = agent_messages_to_model(
        [assistant(), failed], prepare_orchestration_context=True
    )

    holding = [m for m in messages if "In use by another." in m.model_dump_json()]
    assert [m.role for m in holding] == ["tool"]
    text = holding[0].content[0].content[0].text
    assert text.startswith(
        "[agent observation: status=failed; diagnostic only, not evidence]"
    )
    assert "[agent error code: agent_failed]" in text


def test_the_transcript_shows_hybros_code_and_message_for_a_hybro_failure():
    failed = transcript_result().model_copy(
        update={
            "status": "failed",
            "is_error": True,
            "error_code": "tool_execution_failed",
            "error_message": "The call failed.",
        }
    )

    text = _transcript_text(failed)

    assert "[agent error code: tool_execution_failed]" in text
    assert "The call failed." in text


def test_the_flushed_tool_result_message_keeps_the_agent_fields():
    result = _result(agent_error_code="quota", agent_error_message="No quota.")
    batch = ToolCallBatch(
        assistant_message_id="assistant-1",
        entries=[
            ToolBatchEntry(
                call_id="call-1",
                assistant_message_id="assistant-1",
                source_index=0,
                tool_name="agent_abc",
                state="terminal",
                buffered_terminal_result=result,
            )
        ],
    )

    transcript, _batch = _flush_batch([], batch, NOW)

    [message] = transcript
    assert isinstance(message, ToolResultMessage)
    assert (message.agent_error_code, message.agent_error_message) == (
        "quota",
        "No quota.",
    )
    assert message.error_code is None
