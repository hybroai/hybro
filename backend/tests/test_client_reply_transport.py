"""A client's reply on the wire: its stored command and its observations."""

from __future__ import annotations

from datetime import timedelta
from hashlib import sha256

import pytest

from a2a_adapter.orchestrator_direct_client import (
    DirectCallAddress,
    OrchestratorDirectA2AClient,
)
from common.a2a_constants import HYBRO_A2A_INTERACTION_ANSWER_METADATA_KEY
from common.types import Message, MessageRole, Task, TaskState, TextPart
from execution.orchestrator.a2a_runtime.errors import (
    AgentCardContractError,
    RecoverableTransportError,
)
from execution.orchestrator.a2a_runtime.ledger import transition_call
from execution.orchestrator.a2a_runtime.models import (
    A2AClientReplyBinding,
    A2AContinuationCommand,
    A2ADispatchCommand,
    A2ADispatchReceipt,
    AgentCallLedgerRecord,
    NormalizedA2AObservation,
)
from execution.orchestrator.models import TextPart as ResultText
from execution.orchestrator.models import ToolResult
from tests._a2a_task_builders import build_completed_text_task, build_task_status
from tests._orchestrator_a2a_helpers import ledger_record
from tests._orchestrator_helpers import NOW
from tests.test_orchestrator_direct_client_adapter import (
    FakeSdk,
    _agent_error_text,
    _continuation_command,
    _dispatch_command,
    _task_dict,
)

REPLY_TEXT = "The cheaper of Paris and Rome, if it has a direct flight."


def _reply_command(**updates) -> A2AContinuationCommand:
    base = _continuation_command().model_copy(
        update={
            "command_id": "continuation-reply-1",
            "answer_digest": sha256(REPLY_TEXT.encode()).hexdigest(),
            "answers": [],
            "reply_id": "r-1",
            "reply_text": REPLY_TEXT,
        }
    )
    return base.model_copy(update=updates)


def _client(sdk: FakeSdk) -> OrchestratorDirectA2AClient:
    return OrchestratorDirectA2AClient(
        send_message=sdk.send_message,
        stream_message=sdk.stream_message,
        cancel_remote_task=sdk.cancel_remote_task,
        fetch_remote_task=sdk.fetch_remote_task,
        fetch_agent_card=sdk.fetch_agent_card,
        receipt_factory=A2ADispatchReceipt,
        observation_factory=NormalizedA2AObservation,
        recoverable_transport_error_factory=RecoverableTransportError,
        agent_card_contract_error_factory=AgentCardContractError,
        agent_error_text=_agent_error_text,
    )


def _asking_task(text: str = "Which city?") -> Task:
    status = build_task_status(TaskState.input_required)
    status.message = Message(
        role=MessageRole.AGENT, parts=[TextPart(text=text)], message_id=None
    )
    return Task(id="task-1", context_id="ctx-1", status=status, artifacts=None)


# -- Stored formats ------------------------------------------------------------


def test_an_answer_command_and_a_call_without_replies_read_unchanged():
    command = _continuation_command()
    assert command.reply_id is None
    assert command.reply_text is None
    assert ledger_record().client_replies == []
    stored = ledger_record().model_dump(mode="json")
    stored.pop("client_replies")
    assert AgentCallLedgerRecord.model_validate(stored).client_replies == []


def test_a_binding_has_no_proof_of_delivery_until_set():
    binding = A2AClientReplyBinding(
        reply_id="r-1",
        command_id="continuation-reply-1",
        interaction_id="interaction-1",
        interaction_fingerprint="fp",
        round=0,
        text_digest="digest",
        summary="summary",
        committed_at=NOW,
    )
    assert binding.acknowledged_at is None


def _terminal(record: AgentCallLedgerRecord) -> AgentCallLedgerRecord:
    result = ToolResult(
        call_id=record.invocation_id,
        tool_name=record.tool_name,
        status="completed",
        content=[ResultText(text="done")],
        artifact_refs=[],
    )
    return transition_call(
        record,
        to_state="completed",
        updated_at=NOW + timedelta(seconds=1),
        terminal_result=result,
        terminal_result_digest=sha256(result.model_dump_json().encode()).hexdigest(),
    )


def test_a_terminal_move_blanks_the_reply_text_and_keeps_the_command():
    resuming = ledger_record(state="resuming").model_copy(
        update={"continuation_command": _reply_command()}
    )

    ended = _terminal(resuming)

    assert ended.continuation_command is not None
    assert ended.continuation_command.reply_id == "r-1"
    assert ended.continuation_command.reply_text is None
    assert ended.continuation_command.command_id == "continuation-reply-1"


def test_a_terminal_move_keeps_an_answer_command_whole():
    command = _continuation_command()
    resuming = ledger_record(state="resuming").model_copy(
        update={"continuation_command": command}
    )

    assert _terminal(resuming).continuation_command == command


# -- The message the Agent gets -------------------------------------------------


def _address() -> DirectCallAddress:
    return DirectCallAddress(
        call_record_id="call-1",
        task_id="task-1",
        context_id="context-1",
        endpoint_scope="https://agent.example/a2a",
        agent_id="agent-1",
    )


@pytest.mark.parametrize("interaction_id", ["interaction-1", "free-text-abc"])
def test_a_reply_is_plain_text_keyed_by_its_command(interaction_id):
    client = _client(FakeSdk())

    message = client._build_continuation_message(
        _reply_command(interaction_id=interaction_id), address=_address()
    )

    assert message == {
        "role": "user",
        "message_id": "continuation-reply-1",
        "task_id": "task-1",
        "context_id": "context-1",
        "parts": [{"kind": "text", "text": REPLY_TEXT}],
        "metadata": {"agent_id": "agent-1"},
    }
    assert HYBRO_A2A_INTERACTION_ANSWER_METADATA_KEY not in message["metadata"]


async def test_the_reply_send_uses_the_command_id_as_the_message_id():
    sent = []

    async def send(card, message, kwargs):
        sent.append(message)
        task = build_completed_text_task(
            task_id="task-1", text="Booked.", context_id="ctx-1"
        )
        return {"kind": "task", "result": _task_dict(task)}

    client = _client(FakeSdk(send=send))
    client._remember(_dispatch_command(), task_id="task-1", context_id="ctx-1")

    await client.continue_task(_reply_command())

    assert sent[0].message_id == "continuation-reply-1"


# -- Observation identity: the reply's command id is the cursor -------------------


async def _ask_twice(command: A2AContinuationCommand):
    async def send(card, message, kwargs):
        return {"kind": "task", "result": _task_dict(_asking_task())}

    client = _client(FakeSdk(send=send))
    client._remember(_dispatch_command(), task_id="task-1", context_id="ctx-1")
    return await client.continue_task(command)


async def test_a_re_ask_in_a_replys_response_has_a_new_identity():
    answer = await _ask_twice(_continuation_command())
    reply = await _ask_twice(_reply_command())

    first = answer.interaction_observation
    second = reply.interaction_observation
    assert first.cursor is None
    assert second.cursor == "continuation-reply-1"
    assert second.observation_id == f"{first.observation_id}-continuation-reply-1"
    assert second.source_identity != first.source_identity
    assert second.source_identity.endswith(":continuation-reply-1")
    assert second.interaction_spec == first.interaction_spec


async def test_a_result_in_a_replys_response_carries_the_cursor():
    async def send(card, message, kwargs):
        task = build_completed_text_task(
            task_id="task-1", text="Booked.", context_id="ctx-1"
        )
        return {"kind": "task", "result": _task_dict(task)}

    client = _client(FakeSdk(send=send))
    client._remember(_dispatch_command(), task_id="task-1", context_id="ctx-1")

    receipt = await client.continue_task(_reply_command())

    assert receipt.terminal_observation.cursor == "continuation-reply-1"


async def test_the_continuation_inspection_of_a_reply_carries_the_cursor():
    async def fetch(card, task_id, kwargs):
        return _asking_task()

    client = _client(FakeSdk(fetch=fetch))
    client._remember(_dispatch_command(), task_id="task-1", context_id="ctx-1")

    reply = await client.inspect_continuation(_reply_command())
    answer = await client.inspect_continuation(_continuation_command())

    assert reply.interaction_observation.cursor == "continuation-reply-1"
    assert answer.interaction_observation.cursor is None


async def test_call_recoverys_inspection_carries_the_given_cursor():
    async def fetch(card, task_id, kwargs):
        return _asking_task()

    client = _client(FakeSdk(fetch=fetch))
    command = _dispatch_command()
    client._remember(command, task_id="task-1", context_id="ctx-1")

    plain = await client.inspect(command)
    cursored = await client.inspect(
        A2ADispatchCommand(
            **{
                **command.model_dump(),
                "observation_cursor": "continuation-reply-1",
            }
        )
    )

    assert plain.interaction_observation.cursor is None
    assert cursored.interaction_observation.cursor == "continuation-reply-1"
    assert cursored.interaction_observation.observation_id.endswith(
        "-continuation-reply-1"
    )
