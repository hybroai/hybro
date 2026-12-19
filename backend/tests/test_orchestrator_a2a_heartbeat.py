"""Inline file artifacts of an Agent's answer, stored before the observation.

``a2a_adapter.orchestrator_direct_client`` commits inline file bytes through
the epoch owner, and turns a failed commit into a failed terminal observation.
"""

from __future__ import annotations

import base64

import pytest

from a2a_adapter.orchestrator_direct_client import (
    _failed_materialization_observation_kwargs,
    _materialize_task_artifacts_epoch_fenced,
    _task_to_observation_kwargs,
)
from common.types import Artifact, FileContent, FilePart, Part, Task, TaskStatus
from tests.test_orchestrator_direct_client_adapter import NormalizedA2AObservation


class MockEpochOwner:
    def __init__(self):
        self.commits: list[dict] = []

    async def commit(
        self,
        *,
        conversation_id: str,
        room_epoch: int,
        source_message_id: str,
        origin_key: str,
        content: bytes,
        content_sha256: str,
        file_name: str,
        mime_type: str,
        max_bytes: int,
    ) -> str:
        file_id = f"file-{len(self.commits) + 1}"
        self.commits.append(
            {
                "room_id": conversation_id,
                "room_epoch": room_epoch,
                "source_message_id": source_message_id,
                "origin_key": origin_key,
                "content": content,
                "content_sha256": content_sha256,
                "file_name": file_name,
                "mime_type": mime_type,
            }
        )
        return f"/api/v1/files/{file_id}/content"


@pytest.mark.asyncio
async def test_epoch_fenced_file_with_bytes_materialization():
    """Test that inline FileWithBytes is materialized through the epoch owner before observation construction."""
    epoch_owner = MockEpochOwner()
    image_bytes = b"fake-png-image-binary-data"
    encoded_b64 = base64.b64encode(image_bytes).decode()

    task = Task(
        id="task-img-1",
        context_id="ctx-1",
        status=TaskStatus(state="completed"),
        artifacts=[
            Artifact(
                artifact_id="art-1",
                parts=[
                    Part(
                        root=FilePart(
                            file=FileContent(
                                name="story_cover.png",
                                mime_type="image/png",
                                bytes=encoded_b64,
                            )
                        )
                    )
                ],
            )
        ],
    )

    await _materialize_task_artifacts_epoch_fenced(
        task,
        epoch_owner=epoch_owner,
        conversation_id="room-1",
        room_epoch=1,
        call_record_id="call-1",
        message_id="msg-1",
    )

    # Check that epoch owner committed the file under the epoch fence
    assert len(epoch_owner.commits) == 1
    commit = epoch_owner.commits[0]
    assert commit["room_id"] == "room-1"
    assert commit["room_epoch"] == 1
    assert commit["file_name"] == "story_cover.png"
    assert commit["content"] == image_bytes
    assert commit["mime_type"] == "image/png"

    # Check that the task artifact was mutated to point to the room URL with bytes cleared
    part = task.artifacts[0].parts[0]
    root = getattr(part, "root", part)
    assert root.file.uri == "/api/v1/files/file-1/content"
    assert root.file.bytes is None

    # Check observation kwargs
    kwargs = _task_to_observation_kwargs(
        task,
        source_kind="direct",
        call_record_id="call-1",
        binding_scope="scope",
        agent_id="img-agent",
        task_id="task-img-1",
        context_id="ctx-1",
        agent_error_text=str,
    )
    assert kwargs["artifact_refs"] == ["/api/v1/files/file-1/content"]
    assert (
        "[Generated file: story_cover.png (image/png)]" in kwargs["content"][0]["text"]
    )

    # Verify size is tiny (under 1KB)
    obs = NormalizedA2AObservation(**kwargs)
    json_bytes = len(obs.model_dump_json().encode())
    assert json_bytes < 1024


@pytest.mark.asyncio
async def test_materialization_fails_closed_when_epoch_owner_missing():
    """Test that materialization fails closed with RuntimeError when epoch_owner is missing."""
    image_bytes = b"fake-png-image-binary-data"
    encoded_b64 = base64.b64encode(image_bytes).decode()

    task = Task(
        id="task-img-2",
        context_id="ctx-2",
        status=TaskStatus(state="completed"),
        artifacts=[
            Artifact(
                artifact_id="art-2",
                parts=[
                    Part(
                        root=FilePart(
                            file=FileContent(
                                name="story_cover.png",
                                mime_type="image/png",
                                bytes=encoded_b64,
                            )
                        )
                    )
                ],
            )
        ],
    )

    with pytest.raises(RuntimeError, match="epoch_owner"):
        await _materialize_task_artifacts_epoch_fenced(
            task,
            epoch_owner=None,
            conversation_id="room-1",
            room_epoch=1,
            call_record_id="call-1",
            message_id="msg-1",
        )


@pytest.mark.asyncio
async def test_materialization_invalid_base64_raises():
    """Test that invalid base64 in FileWithBytes raises ValueError."""
    epoch_owner = MockEpochOwner()
    task = Task(
        id="task-img-3",
        context_id="ctx-3",
        status=TaskStatus(state="completed"),
        artifacts=[
            Artifact(
                artifact_id="art-3",
                parts=[
                    Part(
                        root=FilePart(
                            file=FileContent(
                                name="broken.png",
                                mime_type="image/png",
                                bytes="not-valid-base64@@@!!!",
                            )
                        )
                    )
                ],
            )
        ],
    )

    with pytest.raises(ValueError, match="invalid base64"):
        await _materialize_task_artifacts_epoch_fenced(
            task,
            epoch_owner=epoch_owner,
            conversation_id="room-1",
            room_epoch=1,
            call_record_id="call-1",
            message_id="msg-1",
        )


@pytest.mark.asyncio
async def test_failed_materialization_observation_kwargs_creates_valid_normalized_observation():
    """Test that _failed_materialization_observation_kwargs produces all required NormalizedA2AObservation fields."""
    kwargs = _failed_materialization_observation_kwargs(
        source_kind="direct",
        call_record_id="call-123",
        binding_scope="scope-abc",
        agent_id="img-agent",
        task_id="task-456",
        context_id="ctx-789",
        error_message="Storage cluster offline",
        cursor="1",
    )
    obs = NormalizedA2AObservation(**kwargs)
    assert obs.observation_id == "direct-call-123-task-456-materialization-failed-1"
    assert obs.status == "failed"
    assert obs.event_kind == "terminal"
    assert obs.observed_at is not None
    assert obs.source_identity == "direct:scope-abc:task-456:terminal:1"
    assert obs.content[0].text == "Storage cluster offline"
    assert obs.error_code == "artifact_materialization_failed"
