"""An agent's own error code and message travel in fields of their own.

The adapter reads the agent's error from the documented status metadata key
and stores it in ``agent_error_code`` and ``agent_error_message``, sanitized
whole and then cut to 500 characters by the callable the caller injects; a
message over 32,000 characters is dropped. ``error_code`` and
``error_message`` keep Hybro's codes only. Chat still shows the agent's code
and message in the model's transcript.
"""

from __future__ import annotations

import json
from hashlib import sha256

import pytest

from a2a_adapter.orchestrator_direct_client import (
    _agent_error,
    _task_to_observation_kwargs,
)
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
from common.a2a_constants import HYBRO_A2A_ERROR_METADATA_KEY
from common.public_text import (
    MAX_AGENT_ERROR_INPUT_CHARS,
    MAX_AGENT_ERROR_MESSAGE_CHARS,
    public_agent_error_text,
)
from common.types import Message, MessageRole, Task, TaskState, TextPart
from tests._a2a_task_builders import build_task_status
from tests._kept_helpers import NOW
from tests.test_orchestrator_direct_client_adapter import (
    FakeSdk,
    _client,
    _dispatch_command,
    _task_dict,
)
from tests.test_orchestrator_transcript import assistant
from tests.test_orchestrator_transcript import result as transcript_result

SECRET = "sk-live-0123456789abcdefghij"


def _keep(text: str) -> str:
    """The injected callable with no configured secret values."""
    return public_agent_error_text(text, secret_values=())


def _failed_task(
    code: object, message: object = None, *, state=TaskState.failed
) -> Task:
    status = build_task_status(state)
    error: dict[str, object] = {"code": code}
    if message is not None:
        error["message"] = message
    status.message = Message(
        role=MessageRole.AGENT,
        parts=[TextPart(text="it failed")],
        message_id="msg-1",
        metadata={HYBRO_A2A_ERROR_METADATA_KEY: error},
    )
    return Task(id="task-1", context_id="ctx-1", status=status, artifacts=None)


def _kwargs(task: Task, agent_error_text=_keep) -> dict:
    return _task_to_observation_kwargs(
        task,
        source_kind="direct",
        call_record_id="call-1",
        binding_scope="scope",
        agent_id="agent-1",
        task_id="task-1",
        context_id="ctx-1",
        agent_error_text=agent_error_text,
    )


# -- The adapter --------------------------------------------------------------


def test_an_agents_error_goes_to_the_agent_fields_and_never_to_error_code():
    kwargs = _kwargs(_failed_task("quota_exceeded", "The quota ran out."))

    assert kwargs["agent_error_code"] == "quota_exceeded"
    assert kwargs["agent_error_message"] == "The quota ran out."
    assert kwargs["error_code"] is None
    assert kwargs["error_message"] is None


def test_an_agent_sending_one_of_hybros_codes_cannot_reach_error_code():
    kwargs = _kwargs(_failed_task("invalid_tool_call", "Bad call."))

    assert kwargs["error_code"] is None
    assert kwargs["agent_error_code"] == "invalid_tool_call"


def test_a_rejected_task_carries_the_agent_error_and_a_canceled_one_does_not():
    rejected = _kwargs(_failed_task("busy", "Busy.", state=TaskState.rejected))
    canceled = _kwargs(_failed_task("stop", "Stopped.", state=TaskState.canceled))

    assert (rejected["agent_error_code"], rejected["agent_error_message"]) == (
        "busy",
        "Busy.",
    )
    assert (canceled["agent_error_code"], canceled["agent_error_message"]) == (
        None,
        None,
    )


@pytest.mark.parametrize(
    ("code", "kept"),
    [("a" * 64, True), ("a" * 65, False), ("bad code!", False), (7, False)],
)
def test_the_agent_code_keeps_todays_64_character_pattern(code, kept):
    assert _agent_error(_failed_task(code, "m"), _keep) == (
        (code, "m") if kept else (None, None)
    )


def test_the_agent_message_goes_through_the_injected_callable():
    seen: list[str] = []

    def text(value: str) -> str:
        seen.append(value)
        return "public"

    assert _agent_error(_failed_task("x", "  raw  "), text) == ("x", "public")
    assert seen == ["  raw  "]
    # No message, or a blank one, never calls it.
    assert _agent_error(_failed_task("x"), text) == ("x", None)
    assert _agent_error(_failed_task("x", "   "), text) == ("x", None)
    assert seen == ["  raw  "]


# -- The callable: sanitize whole, then cut once --------------------------------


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


def test_a_message_over_the_input_bound_is_dropped_and_the_code_kept():
    over = "word " * (MAX_AGENT_ERROR_INPUT_CHARS // 5) + "x"
    assert len(over.strip()) > MAX_AGENT_ERROR_INPUT_CHARS
    at_bound = "y" * MAX_AGENT_ERROR_INPUT_CHARS

    assert _keep(over) == ""
    assert _keep(f"  {at_bound}  ") == "y" * MAX_AGENT_ERROR_MESSAGE_CHARS
    kwargs = _kwargs(_failed_task("quota", over))
    assert (kwargs["agent_error_code"], kwargs["agent_error_message"]) == (
        "quota",
        None,
    )
    assert MAX_AGENT_ERROR_INPUT_CHARS == 32_000


# -- The stream, poll and push paths ----------------------------------------------


async def test_the_stream_path_stores_the_agent_fields():
    task = _failed_task("quota_exceeded", "No quota.")

    async def stream(card, message, kwargs):
        yield {"result": {"task": _task_dict(task)}}

    client = _client(FakeSdk(stream=stream), agent_error_text=_keep)
    opened = await client.open_stream(_dispatch_command())
    [observation] = [event async for event in opened]

    assert observation.status == "failed"
    assert observation.agent_error_code == "quota_exceeded"
    assert observation.agent_error_message == "No quota."
    assert observation.error_code is None


async def test_the_poll_path_stores_the_agent_fields():
    task = _failed_task("quota_exceeded", "No quota.")

    async def fetch(card, task_id, kwargs):
        return task

    client = _client(FakeSdk(fetch=fetch), agent_error_text=_keep)
    client._remember(_dispatch_command(), task_id="task-1", context_id="ctx-1")
    receipt = await client.inspect(_dispatch_command())

    observation = receipt.terminal_observation
    assert observation.agent_error_code == "quota_exceeded"
    assert observation.agent_error_message == "No quota."
    assert observation.error_code is None


async def test_the_push_path_stores_the_agent_fields():
    task = _failed_task("quota_exceeded", "No quota.")
    client = _client(FakeSdk(), agent_error_text=_keep)

    read = await client.read_push_notification(
        {"task": _task_dict(task)},
        call_record_id="call-1",
        endpoint_scope="https://agent.example/a2a",
        agent_id="agent-1",
        conversation_id="room-1",
        room_epoch=1,
        message_id="message-1",
        expected_task_id="task-1",
        expected_context_id="ctx-1",
    )

    observation = read["observation"]
    assert observation.agent_error_code == "quota_exceeded"
    assert observation.agent_error_message == "No quota."
    assert observation.error_code is None


async def test_the_send_path_passes_the_callable_the_message():
    task = _failed_task("quota_exceeded", f"Key {SECRET} refused.")

    async def send(card, message, kwargs):
        return {"kind": "task", "result": _task_dict(task)}

    client = _client(
        FakeSdk(send=send),
        agent_error_text=lambda text: public_agent_error_text(
            text, secret_values=(SECRET,)
        ),
    )
    receipt = await client.send(_dispatch_command())

    observation = receipt.terminal_observation
    assert observation.agent_error_message == "Key [REDACTED] refused."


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
