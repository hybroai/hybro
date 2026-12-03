"""An agent's own error code and message travel in fields of their own.

The adapter reads the agent's error from the documented status metadata key
and stores it in ``agent_error_code`` and ``agent_error_message``, sanitized
whole and then cut to 500 characters by the callable the composition root
injects. ``error_code`` and ``error_message`` keep Hybro's codes only. Chat
still shows the agent's code and message, in the model's transcript and in
the public ``tool_execution_completed`` frame.
"""

from __future__ import annotations

import json
from hashlib import sha256
from unittest.mock import AsyncMock

import pytest

from a2a_adapter.orchestrator_direct_client import (
    _agent_error,
    _task_to_observation_kwargs,
)
from common.a2a_constants import HYBRO_A2A_ERROR_METADATA_KEY
from common.types import Message, MessageRole, Task, TaskState, TextPart
from execution.orchestrator.a2a_runtime.errors import AgentCardContractError
from execution.orchestrator.a2a_runtime.ledger import (
    apply_observation,
    transition_call,
)
from execution.orchestrator.a2a_runtime.models import (
    A2ADispatchReceipt,
    AgentCallLedgerRecord,
    NormalizedA2AObservation,
)
from execution.orchestrator.kernel import _result_error_payload
from execution.orchestrator.models import (
    TextPart as ResultTextPart,
)
from execution.orchestrator.models import (
    ToolResult,
    ToolResultMessage,
)
from execution.orchestrator.public_text import (
    MAX_AGENT_ERROR_INPUT_CHARS,
    MAX_AGENT_ERROR_MESSAGE_CHARS,
    public_agent_error_text,
)
from execution.orchestrator.transcript import agent_messages_to_model
from orchestrator_composition import agent_error_text_policy
from tests._a2a_task_builders import build_task_status
from tests._orchestrator_a2a_helpers import invocation, ledger_record
from tests._orchestrator_helpers import NOW, NeverCancelled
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
    observation = NormalizedA2AObservation(**kwargs)
    assert observation.agent_error_code == "quota_exceeded"
    assert observation.error_code is None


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


def test_the_raw_message_is_bounded_before_sanitizing(monkeypatch):
    from execution.orchestrator import public_text

    sanitized: list[int] = []
    real = public_text.sanitize_public_text

    def recording(text, **kwargs):
        sanitized.append(len(text))
        return real(text, **kwargs)

    monkeypatch.setattr(public_text, "sanitize_public_text", recording)

    text = _keep("word " * MAX_AGENT_ERROR_INPUT_CHARS)

    assert text == ("word " * 100).strip()
    [length] = sanitized
    assert MAX_AGENT_ERROR_INPUT_CHARS - 5 <= length <= MAX_AGENT_ERROR_INPUT_CHARS
    assert MAX_AGENT_ERROR_INPUT_CHARS == 32_000


def test_a_secret_straddling_the_bound_is_dropped_whole():
    # One long redaction shrinks the text, which pulls whatever sits at the
    # bound into the first 500 characters: a configured secret cut by the
    # bound is not recognised, so the straddling token is dropped before
    # sanitizing.
    secret = "plainsecretvalue0123456789"
    token = "aB3" * ((MAX_AGENT_ERROR_INPUT_CHARS - 60) // 3)
    prefix = f"token={token} "
    filler = "x" * (MAX_AGENT_ERROR_INPUT_CHARS - 10 - len(prefix) - 1)
    text = f"{prefix}{filler} {secret} tail"
    at = text.index(secret)
    assert at < MAX_AGENT_ERROR_INPUT_CHARS < at + len(secret)

    stored = public_agent_error_text(text, secret_values=(secret,))

    assert stored.startswith("token[REDACTED]")
    assert secret[:10] not in stored


def test_one_unbroken_token_over_the_bound_is_dropped():
    assert _keep("y" * (MAX_AGENT_ERROR_INPUT_CHARS + 1)) == ""


def test_the_composition_callable_holds_the_secret_values():
    text = agent_error_text_policy((SECRET,))

    assert text(f"failed with {SECRET}") == "failed with [REDACTED]"


def test_the_adapter_never_imports_the_orchestrator_package():
    from tests.test_orchestrator_architecture import (
        test_a2a_adapter_does_not_import_orchestrator_policy,
    )

    test_a2a_adapter_does_not_import_orchestrator_policy()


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
        FakeSdk(send=send), agent_error_text=agent_error_text_policy((SECRET,))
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


def _observation(**updates) -> NormalizedA2AObservation:
    values = {
        "observation_id": "observation-1",
        "source_kind": "direct",
        "source_identity": "source-1",
        "binding_scope": "endpoint",
        "event_kind": "terminal",
        "status": "failed",
        "observed_at": NOW,
        "task_id": "task-1",
        "context_id": "context-1",
    }
    values.update(updates)
    return NormalizedA2AObservation(**values)


def test_an_observation_and_a_ledger_record_without_an_agent_error_dump_as_before():
    observation = _observation()
    record = ledger_record()

    for model in (observation, record):
        dumped = json.loads(model.model_dump_json())
        assert "agent_error_code" not in dumped
        assert "agent_error_message" not in dumped
    assert NormalizedA2AObservation.model_validate_json(
        observation.model_dump_json()
    ) == (observation)
    assert AgentCallLedgerRecord.model_validate_json(record.model_dump_json()) == record


def test_the_ledger_copies_the_agent_error_into_the_record_and_its_result():
    record = transition_call(
        ledger_record(), to_state="ready_to_dispatch", updated_at=NOW
    )
    record = transition_call(record, to_state="dispatching", updated_at=NOW)

    failed = apply_observation(
        record,
        _observation(agent_error_code="quota", agent_error_message="No quota."),
        recent_limit=4,
    )

    assert failed.state == "failed"
    assert (failed.agent_error_code, failed.agent_error_message) == (
        "quota",
        "No quota.",
    )
    assert (failed.error_code, failed.error_message) == (None, None)
    assert failed.terminal_result.agent_error_code == "quota"
    assert failed.terminal_result.agent_error_message == "No quota."
    assert failed.terminal_result.error_code is None
    assert (
        failed.terminal_result_digest
        == sha256(failed.terminal_result.model_dump_json().encode()).hexdigest()
    )
    # The record round-trips with the fields set.
    assert AgentCallLedgerRecord.model_validate_json(failed.model_dump_json()) == failed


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
    from execution.orchestrator.models import ToolBatchEntry, ToolCallBatch
    from execution.orchestrator.run_state import _flush_batch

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


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (
            _result(agent_error_code="quota", agent_error_message="No quota."),
            ("quota", "No quota."),
        ),
        (
            _result(error_code="tool_execution_failed", error_message="boom"),
            ("tool_execution_failed", "boom"),
        ),
        (_result(status="completed"), (None, None)),
    ],
)
def test_the_tool_execution_completed_payload_shows_the_code_as_today(result, expected):
    assert _result_error_payload(result) == {
        "result_error_code": expected[0],
        "result_error_message": expected[1],
    }


async def test_a_passthrough_agent_failure_shows_its_code_in_the_public_frame():
    from tests.test_orchestrator_passthrough import (
        AGENT,
        answer,
        make_passthrough_kernel,
    )

    kernel, _store, _model, runtime, history, run_id = await make_passthrough_kernel()
    runtime.answers[AGENT] = [
        answer("", status="failed").model_copy(
            update={
                "error_code": None,
                "error_message": None,
                "agent_error_code": "quota",
                "agent_error_message": "No quota.",
            }
        )
    ]
    payloads: list[dict] = []

    async def lifecycle(event_type, run, payload):
        if event_type == "tool_execution_completed":
            payloads.append(payload)
        await history.lifecycle(event_type, run, payload)

    result = await kernel.run(run_id, signal=NeverCancelled(), lifecycle=lifecycle)

    assert result.run.terminal_reason == "agent_failed"
    [payload] = payloads
    assert payload["result_error_code"] == "quota"
    assert payload["result_error_message"] == "No quota."


# -- The runtime's rebuilt results keep the fields -----------------------------------


def _agent_failed(record: AgentCallLedgerRecord) -> ToolResult:
    return ToolResult(
        call_id=record.invocation_id,
        tool_name=record.tool_name,
        status="failed",
        content=[],
        artifact_refs=[],
        agent_error_code="quota",
        agent_error_message="No quota.",
    )


def _parked() -> AgentCallLedgerRecord:
    return ledger_record(state="input_required").model_copy(
        update={
            "a2a_task_id": "task-1",
            "a2a_context_id": "context-1",
            "pending_interaction_id": "interaction-1",
            "interaction_revision": 1,
            "interaction_fingerprint": "fp-1",
        }
    )


async def test_a_model_reply_to_a_parent_that_failed_keeps_the_agent_fields():
    from execution.orchestrator.a2a_runtime.models import A2AJoinBinding
    from tests.test_orchestrator_a2a_runtime import setup

    runtime, ledger, _, _dispatch, _ = await setup()
    parked = _parked()
    failed = _agent_failed(parked)
    terminal = parked.model_copy(
        update={
            "state": "failed",
            "interaction_fingerprint": None,
            "terminal_at": NOW,
            "terminal_result": failed,
            "terminal_result_digest": sha256(
                failed.model_dump_json().encode()
            ).hexdigest(),
            "model_reply_joins": [
                A2AJoinBinding(
                    join_invocation_id="join-1",
                    command_id="model-reply-abc",
                    interaction_fingerprint=None,
                    created_at=NOW,
                )
            ],
        }
    )
    assert await ledger.insert(terminal) == "accepted"

    result = await runtime.dispatch_model_reply(
        invocation(call_id="join-1"),
        parent_call_record_id=terminal.call_record_id,
        interaction_fingerprint=None,
        signal=NeverCancelled(),
    )

    assert isinstance(result, ToolResult)
    assert result.call_id == "join-1"
    assert (result.agent_error_code, result.agent_error_message) == (
        "quota",
        "No quota.",
    )


async def test_a_model_reply_answered_with_an_agent_failure_keeps_the_fields():
    from tests.test_orchestrator_a2a_runtime import Dispatch, setup

    observation = _observation(
        observation_id="observation-join",
        source_identity="direct:event-join",
        agent_error_code="quota",
        agent_error_message="No quota.",
    )
    dispatch = Dispatch(
        model_reply_receipt=A2ADispatchReceipt(
            outcome="terminal", terminal_observation=observation
        )
    )
    runtime, ledger, _, _dispatch, _ = await setup(dispatch=dispatch)
    parked = _parked()
    assert await ledger.insert(parked) == "accepted"

    result = await runtime.dispatch_model_reply(
        invocation(call_id="join-1"),
        parent_call_record_id=parked.call_record_id,
        interaction_fingerprint=None,
        signal=NeverCancelled(),
    )

    assert isinstance(result, ToolResult)
    assert result.call_id == "join-1"
    assert result.status == "failed"
    assert (result.agent_error_code, result.agent_error_message) == (
        "quota",
        "No quota.",
    )
    assert result.error_code is None


async def test_a_join_lost_to_an_agent_failure_keeps_the_agents_fields():
    from tests.test_orchestrator_a2a_runtime import (
        Dispatch,
        RuntimeFinalizerFaultHITL,
        setup,
    )

    dispatch = Dispatch(
        model_reply_error=AgentCardContractError("Agent Card could not be resolved.")
    )
    runtime, ledger, _, _dispatch, _ = await setup(
        dispatch=dispatch, hitl=RuntimeFinalizerFaultHITL("absent")
    )
    parked = _parked()
    assert await ledger.insert(parked) == "accepted"
    real_cas = ledger.cas

    async def agent_wins(record, *, expected_state_version):
        if record.state == "failed" and record.error_code is not None:
            # The agent's own failure lands first.
            current = await ledger.load_by_record_id(parked.call_record_id)
            winner = apply_observation(
                current,
                _observation(agent_error_code="quota", agent_error_message="No quota."),
                recent_limit=8,
            )
            assert (
                await real_cas(winner, expected_state_version=expected_state_version)
                == "accepted"
            )
            return "conflict"
        return await real_cas(record, expected_state_version=expected_state_version)

    ledger.cas = AsyncMock(side_effect=agent_wins)

    result = await runtime.dispatch_model_reply(
        invocation(call_id="join-1"),
        parent_call_record_id=parked.call_record_id,
        interaction_fingerprint=None,
        signal=NeverCancelled(),
    )

    assert isinstance(result, ToolResult)
    assert result.call_id == "join-1"
    assert (result.agent_error_code, result.agent_error_message) == (
        "quota",
        "No quota.",
    )
    assert result.error_code is None


def test_a_long_run_of_spaces_at_the_bound_is_cut_quickly():
    import time

    text = "word" + " " * MAX_AGENT_ERROR_INPUT_CHARS + "end"
    started = time.monotonic()

    assert _keep(text) == "word"
    assert time.monotonic() - started < 1


def test_a_secret_with_spaces_straddling_the_bound_is_dropped():
    secret = "correct horse battery staple"
    token = "aB3" * ((MAX_AGENT_ERROR_INPUT_CHARS - 120) // 3)
    prefix = f"token={token} "
    filler = "x" * (MAX_AGENT_ERROR_INPUT_CHARS - 15 - len(prefix) - 1)
    text = f"{prefix}{filler} {secret} tail"
    at = text.index(secret)
    assert at < MAX_AGENT_ERROR_INPUT_CHARS < at + len(secret)
    assert " " in text[at:MAX_AGENT_ERROR_INPUT_CHARS]

    stored = public_agent_error_text(text, secret_values=(secret,))

    assert stored.startswith("token[REDACTED]")
    assert "correct" not in stored


@pytest.mark.parametrize(
    ("secret_end", "after"),
    [
        # The cut keeps the whole secret: dropping the cut token splits it.
        (MAX_AGENT_ERROR_INPUT_CHARS, " more"),
        # The cut splits a token joined to the secret.
        (MAX_AGENT_ERROR_INPUT_CHARS - 2, "/abc|def"),
    ],
)
def test_a_secret_with_spaces_ending_near_the_bound_is_dropped(secret_end, after):
    secret = "correct horse"
    long_secret = "K" * 31_800
    head = f"{long_secret} "
    filler = "y" * (secret_end - len(secret) - 1 - len(head))
    text = f"{head}{filler} {secret}{after}"
    assert text.index(secret) + len(secret) == secret_end
    assert len(text) > MAX_AGENT_ERROR_INPUT_CHARS

    stored = public_agent_error_text(text, secret_values=(secret, long_secret))

    assert stored.startswith("[REDACTED]")
    assert "correct" not in stored


def test_an_ending_that_keeps_matching_a_secrets_first_letter_is_cut_quickly():
    import time

    secret = "s" + "k" * 299
    text = "s " * MAX_AGENT_ERROR_INPUT_CHARS
    started = time.monotonic()

    stored = public_agent_error_text(text, secret_values=(secret,))

    assert time.monotonic() - started < 1
    assert stored == ("s " * 250).strip()
