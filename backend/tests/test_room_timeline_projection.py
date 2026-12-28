from __future__ import annotations

import ast
import inspect
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from common.types import Task, TaskState, TaskStatus
from conversation.attachments import AttachmentMetadataReader
from conversation.dto import RoomTimelineEntry, RoomTimelinePage
from conversation.message_reads import RoomMessageReader
from conversation.timeline_projection import (
    HITLProjectionReader,
    RoomTimelineProjector,
    _public_user_message_extend_info,
)
from models.room import (
    MessageContent,
    RoomAgentMessage,
    RoomUserMessage,
    UserAttachment,
)


def _page(*messages) -> RoomTimelinePage:
    return RoomTimelinePage(
        entries=[
            RoomTimelineEntry(
                source="user" if isinstance(message, RoomUserMessage) else "agent",
                message=message,
            )
            for message in messages
        ],
        has_more=False,
        next_position=None,
    )


def _projector(*, hitl=None, attachment=None) -> RoomTimelineProjector:
    return RoomTimelineProjector(
        hitl_reader=hitl
        or SimpleNamespace(get_hitl_request=AsyncMock(return_value=None)),
        attachment_metadata_reader=attachment
        or SimpleNamespace(get_for_room_file=AsyncMock(return_value=None)),
    )


def test_runtime_timeline_method_keeps_only_query_and_response_orchestration():
    source = inspect.getsource(RoomMessageReader.inquiry_room_messages_by_room_id)

    assert "decode_timeline_cursor" in source
    assert "get_timeline_page" in source
    assert "_require_timeline_projector().project(page)" in source
    assert "encode_timeline_cursor" in source
    assert "public_persisted_task_data" not in source
    assert "RoomMessage(" not in source
    assert "get_for_room_file" not in source


def test_projector_is_projection_only_and_uses_narrow_ports():
    source = Path("conversation/timeline_projection.py").read_text()
    init_signature = inspect.signature(RoomTimelineProjector)

    assert "RoomCenterRoomMessageRequest" not in source
    assert "RoomCenterRoomMessageResponse" not in source
    assert "decode_timeline_cursor" not in source
    assert "get_timeline_page" not in source
    assert init_signature.parameters["hitl_reader"].annotation == "HITLProjectionReader"
    assert (
        init_signature.parameters["attachment_metadata_reader"].annotation
        == "AttachmentMetadataReader"
    )
    assert set(HITLProjectionReader.__dict__) >= {"get_hitl_request"}
    assert set(AttachmentMetadataReader.__dict__) >= {"get_for_room_file"}


def test_container_binds_narrow_timeline_projector_dependencies():
    source = Path("container.py").read_text()

    assert "RoomTimelineProjector(" in source
    assert "hitl_reader=StoredHITLRequestReader(" in source
    assert 'mongo_dal.collection("hitl_requests")' in source
    assert "get_for_room_file=file_storage.get_for_room_file" in source
    assert "conversation_runtime.bind_timeline_projector(" in source


class _HITLRequests:
    """A ``hitl_requests`` collection holding one stored 0.4.x request."""

    def __init__(self, document: dict) -> None:
        self.document = document
        self.filters: list[dict] = []

    async def find_one(self, query: dict, *args, **kwargs):
        self.filters.append(query)
        if query == {"request_id": self.document["request_id"]}:
            return dict(self.document)
        return None


async def test_the_stored_request_reader_reads_by_request_id():
    from conversation.repository.hitl_requests import (
        HITL_REQUESTS_COLLECTION,
        StoredHITLRequestReader,
    )

    stored = {"request_id": "hitl-1", "room_id": "room-1", "status": "answered"}
    collection = _HITLRequests(stored)
    reader = StoredHITLRequestReader(collection)  # type: ignore[arg-type]

    assert await reader.get_hitl_request("hitl-1") == stored
    assert await reader.get_hitl_request("hitl-2") is None
    assert collection.filters == [{"request_id": "hitl-1"}, {"request_id": "hitl-2"}]
    assert HITL_REQUESTS_COLLECTION == "hitl_requests"


def test_missing_projector_fails_fast():
    with pytest.raises(RuntimeError, match="timeline projector"):
        RoomMessageReader(
            facade=None, timeline_projector=None
        )._require_timeline_projector()


async def test_user_attachment_projection_is_room_scoped_ordered_and_immutable():
    first_attachment = UserAttachment(
        file_id="file-1",
        mime_type="text/plain",
        file_name="one.txt",
        size_bytes=3,
        file_url="PRIVATE_OLD_URL",
    )
    first = RoomUserMessage(
        conversation_id="room-1",
        message_id="user-1",
        message_content=MessageContent(
            message_text="first",
            attachments=[first_attachment],
        ),
    )
    second = RoomAgentMessage(
        conversation_id="room-1",
        message_id="agent-1",
        agent_id="agent-1",
        message_content=MessageContent(message_text="second"),
    )
    attachment_reader = SimpleNamespace(
        get_for_room_file=AsyncMock(
            return_value={
                "room_id": "room-1",
                "file_id": "file-1",
                "status": "ready",
                "content_url": "/api/v1/files/file-1/content",
            }
        )
    )

    projected = await _projector(attachment=attachment_reader).project(
        _page(first, second)
    )

    assert [message.message_id for message in projected] == ["user-1", "agent-1"]
    assert (
        projected[0].message_content.attachments[0].file_url
        == "/api/v1/files/file-1/content"
    )
    assert first_attachment.file_url == "PRIVATE_OLD_URL"
    attachment_reader.get_for_room_file.assert_awaited_once_with("room-1", "file-1")


async def test_agent_projection_carries_durable_public_agent_name():
    agent = RoomAgentMessage(
        conversation_id="room-1",
        message_id="agent-1",
        agent_id="private-agent-id",
        message_content=MessageContent(message_text="done"),
        extend_info={
            "public_agent_name": "Weather Agent",
            "public_task_label": "Weather Agent - Get Current Weather",
        },
    )

    projected = await _projector().project(_page(agent))

    assert projected[0].extend_info["public_agent_name"] == "Weather Agent"
    assert projected[0].extend_info["public_task_label"] == (
        "Weather Agent - Get Current Weather"
    )


async def test_missing_room_attachment_drops_existing_untrusted_url_without_fallback():
    attachment = UserAttachment(
        file_id="file-1",
        mime_type="text/plain",
        file_name="one.txt",
        size_bytes=3,
        file_url="PRIVATE_UNTRUSTED_URL",
    )
    user = RoomUserMessage(
        conversation_id="room-1",
        message_id="user-1",
        message_content=MessageContent(attachments=[attachment]),
    )

    projected = await _projector().project(_page(user))

    assert projected[0].message_content.attachments[0].file_url is None
    assert attachment.file_url == "PRIVATE_UNTRUSTED_URL"


def _hitl_message() -> tuple[RoomAgentMessage, Task]:
    task = Task(
        id="task-1",
        contextId="context-1",
        status=TaskStatus(state=TaskState.input_required),
        metadata={"hitl_request_id": "hitl-1", "private": "PRIVATE_SENTINEL"},
    )
    return (
        RoomAgentMessage(
            conversation_id="room-1",
            message_id="agent-1",
            agent_id="agent-1",
            message_content=MessageContent(message_task=task),
        ),
        task,
    )


def test_room_runtime_has_no_duplicate_a2a_response_handler():
    runtime_tree = ast.parse(Path("conversation/runtime.py").read_text())
    room_services = next(
        node
        for node in runtime_tree.body
        if isinstance(node, ast.ClassDef) and node.name == "ConversationRuntime"
    )
    runtime_methods = {
        node.name
        for node in room_services.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }
    assert "handle_a2a_response_for_room" not in runtime_methods
    assert "_trusted_hitl_projection" not in runtime_methods


async def test_trusted_hitl_projection_uses_verified_record_and_redacts_agent_prompt():
    message, task = _hitl_message()
    reader = SimpleNamespace(
        get_hitl_request=AsyncMock(
            return_value={
                "request_id": "hitl-1",
                "room_id": "room-1",
                "public_source": "agent",
                "application_route": "a2a_resume",
                "status": "pending",
                "display_message_id": "agent-1",
                "agent_id": "agent-1",
                "a2a_task_id": "task-1",
                "a2a_context_id": "context-1",
                "prompt": "PRIVATE_SENTINEL",
            }
        )
    )

    metadata, request_id = await _projector(hitl=reader).trusted_hitl_projection(
        message, task
    )

    assert request_id == "hitl-1"
    assert metadata == {
        "hitl_request_id": "hitl-1",
        "hitl_prompt": "The agent needs additional information.",
        "hitl_prompt_type": "text",
        "hitl_choices": None,
        "hitl_a2a_task_id": "task-1",
        "hitl_a2a_context_id": "context-1",
        "hitl_question_count": 1,
        "hitl_question_index": 0,
    }


@pytest.mark.parametrize(
    "request_overrides",
    [
        {"agent_id": "other-agent"},
        {"a2a_task_id": "other-task"},
        {"a2a_context_id": "other-context"},
    ],
)
async def test_trusted_hitl_projection_fails_closed_on_identity_mismatch(
    request_overrides,
):
    message, task = _hitl_message()
    private_sentinel = "PRIVATE_SENTINEL_mismatched_hitl_request"
    reader = SimpleNamespace(
        get_hitl_request=AsyncMock(
            return_value={
                "request_id": "hitl-1",
                "room_id": "room-1",
                "public_source": "agent",
                "application_route": "a2a_resume",
                "agent_id": "agent-1",
                "display_message_id": "agent-1",
                "a2a_task_id": "task-1",
                "a2a_context_id": "context-1",
                "prompt": private_sentinel,
                "prompt_type": "choice",
                "choices": [private_sentinel],
                **request_overrides,
            }
        )
    )

    assert await _projector(hitl=reader).trusted_hitl_projection(message, task) == (
        None,
        None,
    )


@pytest.mark.parametrize(
    "record",
    [
        {"request_id": "other"},
        {
            "request_id": "hitl-1",
            "room_id": "room-1",
            "public_source": "agent",
            "application_route": "a2a_resume",
            "status": "canceled",
            "display_message_id": "agent-1",
        },
    ],
)
async def test_untrusted_or_canceled_hitl_projection_fails_closed(record):
    message, task = _hitl_message()
    reader = SimpleNamespace(get_hitl_request=AsyncMock(return_value=record))

    assert await _projector(hitl=reader).trusted_hitl_projection(message, task) == (
        None,
        None,
    )


async def test_hitl_reader_error_fails_closed(caplog):
    message, task = _hitl_message()
    reader = SimpleNamespace(
        get_hitl_request=AsyncMock(side_effect=RuntimeError("database unavailable"))
    )

    assert await _projector(hitl=reader).trusted_hitl_projection(message, task) == (
        None,
        None,
    )
    assert "hitl_projection_verification_failed" in caplog.text


def test_public_user_extend_info_never_exposes_completion_kind():
    # Messages stored by an older version still have the field.
    projected = _public_user_message_extend_info(
        {"turn_completion_kind": "synthesis", "quote_id": "q-1"}
    )

    assert projected == {"quote_id": "q-1"}
