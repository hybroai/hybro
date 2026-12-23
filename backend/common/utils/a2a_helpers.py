"""Shared utilities for extracting content from A2A Task/Message objects.

These are stateless, pure functions.
"""

import logging
import uuid
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from common.observability import events as E
from common.types import MessageRole
from common.utils.logger import get_logger

logger = get_logger(__name__)


@dataclass
class ExtractedParts:
    """Structured extraction result from A2A parts."""

    text_parts: list[str] = field(default_factory=list)
    file_parts: list[dict] = field(default_factory=list)
    data_parts: list[dict] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "".join(self.text_parts)

    @property
    def has_non_text(self) -> bool:
        return bool(self.file_parts or self.data_parts)


def extract_parts(parts: list) -> ExtractedParts:
    """Extract and classify all parts from an A2A parts list.

    Handles both direct part objects and discriminated union wrappers (part.root).
    Non-text parts are projected to dicts carrying a flat ``mime_type`` key so
    consumers do not have to read both the canonical field and its aliases.
    """
    result = ExtractedParts()
    for part in parts:
        root = getattr(part, "root", part)
        kind = getattr(root, "kind", None)
        if not isinstance(kind, str):
            direct_kind = getattr(part, "kind", None)
            direct_text = getattr(part, "text", None)
            if isinstance(direct_kind, str) or isinstance(direct_text, str):
                root = part
                kind = direct_kind

        if kind == "text":
            text = getattr(root, "text", None)
            if isinstance(text, str) and text:
                result.text_parts.append(text)
        elif kind == "file":
            result.file_parts.append(_part_dict(root))
        elif kind == "data":
            result.data_parts.append(_part_dict(root))
        else:
            text = getattr(root, "text", None)
            if isinstance(text, str) and text:
                result.text_parts.append(text)
            else:
                logger.emit(E.A2A_PART_SKIPPED, part_kind=kind)
    return result


def _part_dict(root: Any) -> dict[str, Any]:
    if hasattr(root, "model_dump"):
        data = root.model_dump()
    else:
        data = dict(vars(root))
    mime_type = data.get("mime_type") or data.get("mimeType")
    if mime_type and not data.get("mime_type"):
        data["mime_type"] = mime_type
    return data


def get_message_from_task(task: Any) -> Any | None:
    """Extract message from a Task object.

    Per A2A spec, task outputs should be in artifacts. We check:
    1. task.artifacts - A2A-compliant location for task outputs
    2. task.status.message - for agents that reply in the status message
    3. task.history - conversation history (fallback)
    """
    # Check task.artifacts first (A2A-compliant: task outputs go in artifacts)
    if task.artifacts:
        all_parts = []
        for artifact in task.artifacts:
            # Artifact.parts is a list of Part objects
            all_parts.extend(artifact.parts)
        if all_parts:
            logger.emit(
                E.TASK_MESSAGE_RESOLVED,
                source="artifacts",
                task_id=task.id,
                part_count=len(all_parts),
            )
            message = SimpleNamespace(
                kind="message",
                role=MessageRole.AGENT,
                message_id=str(uuid.uuid4()),
                task_id=task.id,
                parts=all_parts,
            )
            return message

    # Check task.status.message (for status updates, less common for final output)
    if task.status and task.status.message:
        logger.emit(E.TASK_MESSAGE_RESOLVED, source="status_message", task_id=task.id)
        return task.status.message

    # Check task.history for the last agent message (fallback)
    if task.history:
        for msg in reversed(task.history):
            role = getattr(msg, "role", None)
            if getattr(role, "value", role) == "agent":
                logger.emit(E.TASK_MESSAGE_RESOLVED, source="history", task_id=task.id)
                return msg

    logger.emit(E.TASK_MESSAGE_NOT_FOUND, task_id=task.id)
    return None


def get_text_from_message(message: Any | None) -> str:
    """Extract text from a Message object via ``extract_parts``."""
    if message is None:
        return ""
    return extract_parts(message.parts).text


def _normalize_part_root(root: dict) -> dict | None:
    """Normalize a raw part dict so Pydantic's ``kind`` discriminator validates."""
    kind = root.get("kind")

    if kind == "text":
        if "text" not in root or root.get("text") is None:
            return None
        return root

    if kind == "file":
        if "file" not in root or root.get("file") is None:
            metadata = root.get("metadata")
            if isinstance(metadata, dict) and metadata.get("file_id"):
                file_id = metadata["file_id"]
                file_info: dict[str, Any] = {
                    "uri": f"/api/v1/files/{file_id}/content",
                }
                name = metadata.get("file_name") or metadata.get("name")
                if name:
                    file_info["name"] = name
                mime_type = metadata.get("mime_type") or metadata.get("mimeType")
                if mime_type:
                    file_info["mimeType"] = mime_type
                out = {"kind": "file", "file": file_info, "metadata": metadata}
                return out
            return None
        return root

    if kind == "data":
        if "data" not in root or root.get("data") is None:
            return None
        return root

    if (
        "metadata" in root
        and isinstance(root["metadata"], dict)
        and root["metadata"].get("file_id")
    ):
        meta = root["metadata"]
        file_id = meta["file_id"]
        file_info = {
            "uri": f"/api/v1/files/{file_id}/content",
        }
        name = meta.get("file_name") or meta.get("name")
        if name:
            file_info["name"] = name
        mime_type = meta.get("mime_type") or meta.get("mimeType")
        if mime_type:
            file_info["mimeType"] = mime_type
        return {"kind": "file", "file": file_info, "metadata": meta}

    if "text" in root and root.get("text") is not None:
        out: dict[str, Any] = {"kind": "text", "text": root["text"]}
        if "metadata" in root:
            out["metadata"] = root["metadata"]
        return out

    if "file" in root and root.get("file") is not None:
        out = {"kind": "file", "file": root["file"]}
        if "metadata" in root:
            out["metadata"] = root["metadata"]
        return out

    if "data" in root and root.get("data") is not None:
        out = {"kind": "data", "data": root["data"]}
        if "metadata" in root:
            out["metadata"] = root["metadata"]
        return out

    if "url" in root or "raw" in root:
        file_info: dict[str, Any] = {}
        if "raw" in root:
            file_info["bytes"] = root["raw"]
        if "url" in root:
            file_info["uri"] = root["url"]
        media_type = (
            root.get("mime_type") or root.get("mimeType") or root.get("mediaType")
        )
        if media_type:
            file_info["mimeType"] = media_type
        filename = root.get("filename") or root.get("name")
        if filename:
            file_info["name"] = filename
        if not file_info:
            return None
        out = {"kind": "file", "file": file_info}
        if "metadata" in root:
            out["metadata"] = root["metadata"]
        return out

    return None


def sanitize_artifact_parts(parts: list[dict]) -> list[dict]:
    """Remove malformed part dicts and normalize legacy shapes before persistence/read.

    Each A2A Part variant requires its discriminator + payload:
      - TextPart:  kind='text' + text (str)
      - FilePart:  kind='file' + file (dict)
      - DataPart:  kind='data' + data (dict)

    Legacy rows may omit ``kind`` (e.g. ``{"text": "hello"}``); those are
    coerced to the canonical shape so Pydantic validation succeeds on read.

    Returns a new list with invalid entries stripped.
    """
    cleaned: list[dict] = []
    for p in parts:
        if not isinstance(p, dict):
            logger.emit(
                E.INVALID_ARTIFACT_PART_DROPPED,
                part_type=type(p).__name__,
                reason="not_mapping",
            )
            continue
        root = p.get("root", p)
        if not isinstance(root, dict):
            logger.emit(
                E.INVALID_ARTIFACT_PART_DROPPED,
                part_type=type(root).__name__,
                reason="root_not_mapping",
            )
            continue
        normalized_root = _normalize_part_root(root)
        if normalized_root is None:
            logger.emit(
                E.INVALID_ARTIFACT_PART_DROPPED,
                level=logging.DEBUG,
                reason="unrecognized_shape",
            )
            continue
        if "root" in p and p.get("root") is root:
            cleaned.append({**p, "root": normalized_root})
        else:
            cleaned.append(normalized_root)
    return cleaned


def sanitize_task_dict(task: dict) -> dict:
    """Sanitize a raw Task dict from MongoDB before Pydantic validation."""
    for artifact in task.get("artifacts") or []:
        parts = artifact.get("parts")
        if parts and isinstance(parts, list):
            artifact["parts"] = sanitize_artifact_parts(parts)

    for msg in task.get("history") or []:
        parts = msg.get("parts")
        if parts and isinstance(parts, list):
            msg["parts"] = sanitize_artifact_parts(parts)

    status = task.get("status") or {}
    status_msg = status.get("message") or {}
    parts = status_msg.get("parts")
    if parts and isinstance(parts, list):
        status_msg["parts"] = sanitize_artifact_parts(parts)

    return task


def append_artifact_to_task_dict(
    existing_artifacts: list[dict] | None,
    new_artifact: dict,
    append: bool = False,
) -> list[dict]:
    """Append or merge an artifact into an existing artifacts list per A2A spec.

    Implements the A2A artifact streaming semantics:
    - If append=False: Create new artifact or replace existing with same artifactId
    - If append=True: Extend parts of existing artifact with same artifactId

    Args:
        existing_artifacts: Current list of artifact dicts (may be None)
        new_artifact: The new artifact dict to add/merge
        append: If True, extend parts of existing artifact; if False, replace/create

    Returns:
        Updated list of artifact dicts
    """
    if existing_artifacts is None:
        existing_artifacts = []

    artifact_id = new_artifact.get("artifactId") or new_artifact.get("artifact_id")
    if not artifact_id:
        logger.emit(E.TASK_ARTIFACT_ID_NOT_FOUND)
        existing_artifacts.append(new_artifact)
        return existing_artifacts

    existing_index = None
    for i, art in enumerate(existing_artifacts):
        art_id = art.get("artifactId") or art.get("artifact_id")
        if art_id == artifact_id:
            existing_index = i
            break

    if not append:
        if existing_index is not None:
            logger.emit(
                E.TASK_ARTIFACT_MERGED, artifact_id=artifact_id, merge_action="replaced"
            )
            existing_artifacts[existing_index] = new_artifact
        else:
            logger.emit(
                E.TASK_ARTIFACT_MERGED, artifact_id=artifact_id, merge_action="added"
            )
            existing_artifacts.append(new_artifact)
    elif existing_index is not None:
        logger.emit(
            E.TASK_ARTIFACT_MERGED, artifact_id=artifact_id, merge_action="appended"
        )
        existing_parts = existing_artifacts[existing_index].get("parts", [])
        new_parts = new_artifact.get("parts", [])
        existing_artifacts[existing_index]["parts"] = existing_parts + new_parts
    else:
        logger.emit(E.TASK_ARTIFACT_APPEND_TARGET_NOT_FOUND, artifact_id=artifact_id)
        existing_artifacts.append(new_artifact)

    return existing_artifacts
