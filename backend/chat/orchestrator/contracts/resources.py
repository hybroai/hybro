"""The files a turn may pass to an Agent.

Copied from ``execution/resource_catalog.py`` and
``execution/orchestrator/a2a_runtime/resources.py``;
the package may not import them.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Literal

ResourceKind = Literal["context", "artifact", "attachment"]


@dataclass(frozen=True, slots=True)
class ResourceCatalogEntry:
    """One live resource the model may reference by id.

    Field shape intentionally mirrors the orchestrator's ``PreparedResourceRef``
    so the orchestrator can convert with no information loss.
    """

    ref_id: str
    kind: ResourceKind
    source_message_id: str
    mime_type: str | None = None
    size_bytes: int = 0
    content_digest: str = ""


@dataclass(frozen=True, slots=True)
class AttachmentResource:
    file_id: str
    mime_type: str | None
    size_bytes: int
    content_digest: str


@dataclass(frozen=True, slots=True)
class ResourceCatalogSource:
    """Inputs available to assemble the catalog for a turn."""

    user_message_id: str
    user_text: str | None = None
    attachments: Sequence[AttachmentResource] = field(default_factory=tuple)
    artifact_refs: Sequence[str] = field(default_factory=tuple)


def user_text_ref_id(user_message_id: str) -> str:
    return f"ctx:message:{user_message_id}"


def assemble_resource_catalog(
    source: ResourceCatalogSource,
) -> list[ResourceCatalogEntry]:
    """Assemble the live catalog from a turn's inputs.

    User text becomes a single ``context`` ref; attachments and already-produced
    artifacts are emitted as their own refs. Ordering is stable and every ref id
    is deduplicated while preserving first-seen order.
    """
    entries: list[ResourceCatalogEntry] = []
    seen: set[str] = set()

    def add(entry: ResourceCatalogEntry) -> None:
        if entry.ref_id in seen:
            return
        seen.add(entry.ref_id)
        entries.append(entry)

    if source.user_text is not None and source.user_text.strip():
        text = source.user_text
        add(
            ResourceCatalogEntry(
                ref_id=user_text_ref_id(source.user_message_id),
                kind="context",
                source_message_id=source.user_message_id,
                mime_type="text/plain",
                size_bytes=len(text.encode("utf-8")),
                content_digest=sha256(text.encode("utf-8")).hexdigest(),
            )
        )

    for attachment in source.attachments:
        add(
            ResourceCatalogEntry(
                ref_id=attachment.file_id,
                kind="attachment",
                source_message_id=source.user_message_id,
                mime_type=attachment.mime_type,
                size_bytes=attachment.size_bytes,
                content_digest=attachment.content_digest,
            )
        )

    for artifact_ref in source.artifact_refs:
        if not artifact_ref:
            continue
        add(
            ResourceCatalogEntry(
                ref_id=artifact_ref,
                kind="artifact",
                source_message_id=source.user_message_id,
                mime_type=None,
                size_bytes=0,
                content_digest="",
            )
        )

    return entries


def resource_is_compatible(
    *, kind: str, mime_type: str | None, input_modes: list[str]
) -> bool:
    """Whether an agent accepts a resource of ``kind``/``mime_type``.

    Single source of truth for resource-to-agent compatibility, shared by the
    catalog assembler (schema enum) and ``freeze_call_manifest`` (authorization)
    so the model can never be offered a ref that would later be denied.
    """
    modes = {mode.lower() for mode in input_modes}
    if kind == "context":
        return "text" in modes or "text/plain" in modes
    if "file" in modes or "*/*" in modes:
        return True
    if mime_type is None:
        return False
    normalized = mime_type.lower()
    major = normalized.split("/", 1)[0] + "/*" if "/" in normalized else normalized
    return normalized in modes or major in modes
