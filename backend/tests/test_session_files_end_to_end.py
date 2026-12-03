"""A client's file reaches the agent, and so does a file an agent returned.

The pieces are the real ones, joined at their seams: the Session facade adds
the file to the real ``RoomFiles`` (in-memory metadata, memory content store)
and sends the step; the room send's attachment resolution and claim store the
step's message; the router builds the Run's manifest from it; the kernel
dispatches the passthrough call; the call manifest is frozen from its
arguments; and the real materializer reads the bytes into an A2A file part.
"""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from conversation.attachments import ResolvedAttachments, resolve_room_attachments
from execution.adapters.resources import RoomFilesResourceMaterializer
from execution.orchestrator.a2a_runtime.catalog_assembler import (
    agent_tool_input_schema,
)
from execution.orchestrator.a2a_runtime.resources import (
    freeze_call_manifest,
    resource_is_compatible,
)
from execution.orchestrator.models import ToolDefinition
from execution.orchestrator_routing import (
    _attachments_from_message,
    _build_resource_manifest,
)
from models.room import MessageContent
from room_files import RoomFiles
from tests._orchestrator_a2a_helpers import binding
from tests._orchestrator_helpers import NeverCancelled
from tests.fakes.room_files import MemoryFileContentStore
from tests.test_orchestrator_passthrough import (
    AGENT,
    answer,
    make_passthrough_kernel,
    make_passthrough_run,
)
from tests.test_room_files import AlwaysValidLeases, InMemoryCollection, room_lifecycle
from tests.test_session_facade import CI, OWNER, Harness, make_harness

INPUT_MODES = ["application/pdf", "text/csv"]
STEP_MESSAGE = "user-1"  # the passthrough harness's user message


async def _send_step(h: Harness, session_id: str, step_id: str, files: list[str]):
    await h.send(
        client=CI,
        session_id=session_id,
        client_label=None,
        client_request_id=step_id,
        text="summarize this",
        files=files,
    )
    return h.engine.executed[-1]


async def _deliver(room_files: RoomFiles, request) -> list[dict]:
    """The room send, the Run and the agent call for one step; returns the
    file parts the agent receives."""
    resolved = await resolve_room_attachments(
        file_ids=list(request.inline_file_ids or []),
        conversation_id=request.conversation_id,
        attachment_reader=room_files,
    )
    assert isinstance(resolved, ResolvedAttachments)
    file_ids = [attachment.file_id for attachment in resolved.attachments]
    # The step's message claims and commits its files, as persistence does.
    await room_files.claim_references(
        conversation_id=request.conversation_id,
        owner_id=OWNER.user_id,
        message_id=f"message-{request.client_request_id}",
        file_ids=file_ids,
    )
    await room_files.commit_references(
        message_id=f"message-{request.client_request_id}", file_ids=file_ids
    )
    content = MessageContent(
        message_text="summarize this", attachments=resolved.attachments
    )
    manifest = _build_resource_manifest(
        source_message_id=STEP_MESSAGE,
        user_text=content.message_text,
        attachments=_attachments_from_message(content),
    )
    accepted = [
        ref.ref_id
        for ref in manifest.refs
        if ref.kind == "attachment"
        and resource_is_compatible(
            kind=ref.kind, mime_type=ref.mime_type, input_modes=INPUT_MODES
        )
    ]
    tool = ToolDefinition(
        name=AGENT,
        label="Reader",
        description="Reader Agent",
        input_schema=agent_tool_input_schema([], [], accepted),
        execution_mode="parallel",
        side_effect_level="external",
    )
    kernel, _store, _model, runtime, history, run_id = await make_passthrough_kernel(
        run=make_passthrough_run(text="summarize this", resource_manifest=manifest),
        tools=[tool],
    )
    runtime.answers[AGENT] = [answer("done")]
    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    assert result.run.status == "completed"
    arguments = result.run.tool_batches[0].entries[0].invocation.arguments
    assert arguments["attachment_refs"] == list(request.inline_file_ids)

    agent = binding().model_copy(
        update={"input_modes": INPUT_MODES, "compatible_resource_refs": accepted}
    )
    frozen = freeze_call_manifest(
        arguments=arguments,
        run_manifest=manifest,
        binding=agent,
        source_conversation_id=request.conversation_id,
        source_room_epoch=1,
    )
    materializer = RoomFilesResourceMaterializer(
        room_files=room_files, artifact_writer=AsyncMock()
    )
    parts = await materializer.materialize(
        frozen,
        conversation_id=request.conversation_id,
        room_epoch=1,
        allowed_input_modes=INPUT_MODES,
        deadline_at=datetime.now(UTC) + timedelta(minutes=1),
    )
    return [part.payload for part in parts if part.kind == "file"]


async def test_a_step_hands_the_agent_its_file_and_a_later_step_a_returned_one():
    now = datetime(2026, 12, 3, tzinfo=UTC)
    clock = {"now": now}
    rooms = InMemoryCollection()
    # The Session's container, as the harness names it.
    rooms.docs.append(
        {
            "room_id": "conv-1",
            "room_owner_id": OWNER.user_id,
            "lifecycle_state": "active",
        }
    )
    room_files = RoomFiles(
        metadata=InMemoryCollection(),
        content=MemoryFileContentStore(),
        room_lifecycle=room_lifecycle(rooms),
        agent_messages=SimpleNamespace(find_one=AsyncMock(return_value=None)),
        now=lambda: clock["now"],
    )
    room_files._leases = AlwaysValidLeases()
    h = make_harness(files=room_files)
    opened = await h.send(client=CI)
    session_id = opened.session_id

    # The client adds a file and a step points at it.
    added = await h.facade.add_file(
        session_id,
        content=b"%PDF-1.7 quarterly numbers",
        file_name="report.pdf",
        content_type="application/pdf",
        owner=OWNER,
        client=CI,
    )
    first = await _send_step(h, session_id, "s1", [added.file_id])
    [part] = await _deliver(room_files, first)
    assert part == {
        "name": added.file_id,
        "bytes": base64.b64encode(b"%PDF-1.7 quarterly numbers").decode(),
        "mime_type": "application/pdf",
    }

    # The first step's agent returned a file; a second step points at it.
    returned = await room_files.store_agent_artifact(
        conversation_id="conv-1",
        source_message_id="command-1",
        origin_key="origin-1",
        content=b"q,value\n1,2\n",
        file_name="chart-data.csv",
        mime_type="text/csv",
    )
    returned_id = returned["file_id"]
    second = await _send_step(h, session_id, "s2", [returned_id])
    [part] = await _deliver(room_files, second)
    assert part["name"] == returned_id
    assert base64.b64decode(part["bytes"]) == b"q,value\n1,2\n"
    assert part["mime_type"] == "text/csv"

    # The step's message keeps the returned file from the daily sweep.
    clock["now"] = now + timedelta(hours=49)
    # The sweep of returned files ``recover`` runs (its other passes need a
    # room store this test does not have).
    swept = await room_files._recover_superseded_agent_artifacts(
        clock["now"] - timedelta(hours=24)
    )
    assert swept == 0
    assert await room_files.get_for_room_file("conv-1", returned_id) is not None
