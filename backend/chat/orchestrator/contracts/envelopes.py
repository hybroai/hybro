"""A room message as a turn's first input.

The resource manifest, the candidate scope and the addressed-agents note are
copied from ``execution/orchestrator_routing.py``; the package may not import it.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .models import (
    AuthorizationBasis,
    CandidateScopeSnapshot,
    PreparedResourceRef,
    RunResourceManifestSnapshot,
    TextPart,
    UserMessage,
)
from .resources import (
    AttachmentResource,
    ResourceCatalogSource,
    assemble_resource_catalog,
)


class UnsupportedEnvelopeError(ValueError):
    """The request envelope asks for something the orchestrator cannot serve."""


@dataclass(frozen=True, slots=True)
class AttachmentEnvelope:
    file_id: str
    mime_type: str | None = None
    size_bytes: int = 0
    content_digest: str = ""


@dataclass(frozen=True, slots=True)
class RoomMessageEnvelope:
    message_text: str
    mode: str
    candidate_agent_ids: list[str]
    attachments: list[AttachmentEnvelope] | None = None
    # Extracted attachment text (PDF/text projections) rendered into the
    # kernel's user message so the LLM can carry attachment facts into agent
    # tasks instead of losing them during task decomposition.
    attachment_texts: list[str] = field(default_factory=list)
    requesting_subject_id: str | None = None
    # The canonical scope source the candidates were resolved from; it feeds
    # the Run's frozen AuthorizationBasis (membership vs all-active-agents).
    scope_source: str = "explicit_selection"
    group_id: str | None = None
    # Model-facing projection of ``message_text``. The stored message keeps the
    # editor's ``<@agent-id|AgentName>`` token so the UI can render a chip, but
    # that token carries an internal id and a syntax the model cannot interpret,
    # so it reads ``@AgentName`` here. ``message_text`` stays the durable record.
    model_text: str | None = None
    # Display names the user explicitly addressed, in the order they appeared.
    # Naming an Agent is a user instruction to use it, so it reaches the model
    # as a separate, platform-authored note rather than as prose.
    addressed_agents: tuple[str, ...] = ()


def _attachments_from_message(content: Any) -> list[AttachmentEnvelope]:
    raw_attachments = getattr(content, "attachments", None)
    if not isinstance(raw_attachments, list):
        return []
    attachments: list[AttachmentEnvelope] = []
    for item in raw_attachments:
        file_id = (
            item.get("file_id")
            if isinstance(item, dict)
            else getattr(item, "file_id", None)
        )
        if not isinstance(file_id, str) or not file_id.strip():
            continue
        attachments.append(
            AttachmentEnvelope(
                file_id=file_id,
                mime_type=(
                    item.get("mime_type")
                    if isinstance(item, dict)
                    else getattr(item, "mime_type", None)
                ),
                size_bytes=(
                    item.get("size_bytes", 0)
                    if isinstance(item, dict)
                    else getattr(item, "size_bytes", 0)
                )
                or 0,
                content_digest=(
                    item.get("sha256", "")
                    if isinstance(item, dict)
                    else getattr(item, "sha256", "")
                )
                or "",
            )
        )
    return attachments


# Scope source → AuthorizationBasis.kind. Scopes outside this map fall back to
# explicit_selection (per-turn user selection; skips room-membership refresh).
# Roster-derived kinds (room_member / saved_group_member) still require
# membership at authorization refresh.
_SCOPE_AUTHORIZATION_KINDS = {
    "mention": "mention",
    "room_default": "room_member",
    "saved_group": "saved_group_member",
    "all_agents": "all_active_agents",
}


def _build_candidate_scope(
    *,
    conversation_id: str,
    agent_ids: list[str],
    scope_source: str = "explicit_selection",
    group_id: str | None = None,
    requesting_subject_id: str | None = None,
) -> CandidateScopeSnapshot:
    basis = AuthorizationBasis(
        kind=_SCOPE_AUTHORIZATION_KINDS.get(scope_source, "explicit_selection"),
        conversation_id=conversation_id,
        group_id=group_id,
        selected_by_user_id=requesting_subject_id or None,
    )
    return CandidateScopeSnapshot(
        snapshot_id=f"scope-{_sha256_hex(json.dumps([conversation_id, sorted(agent_ids), scope_source, group_id or '']))}",
        source=scope_source,
        conversation_id=conversation_id,
        group_id=group_id,
        agent_ids=list(dict.fromkeys(agent_ids)),
        authorization_basis=basis,
    )


def _run_user_message(message_id: str, envelope: RoomMessageEnvelope) -> UserMessage:
    """The user message a Run's first pass is prompted with."""
    return UserMessage(
        message_id=message_id,
        content=[
            *(
                [TextPart(text=_addressed_agents_note(envelope.addressed_agents))]
                if envelope.addressed_agents
                else []
            ),
            TextPart(
                text=(
                    envelope.model_text
                    if envelope.model_text is not None
                    else envelope.message_text
                )
            ),
            *[TextPart(text=block) for block in envelope.attachment_texts],
        ],
        created_at=datetime.now(UTC),
    )


def _addressed_agents_note(names: tuple[str, ...]) -> str:
    """Platform-authored line naming the Agents the user explicitly addressed.

    It is rendered as its own part so the model can tell it apart from the
    user's prose, and it is the only signal that an explicit mention happened:
    in the message itself a mention is a plain ``@AgentName``. The stored
    ``<@agent-id|AgentName>`` token never reaches the model.
    """
    return f"[Explicitly addressed by the user: {', '.join(names)}]"


def _build_resource_manifest(
    *,
    source_message_id: str,
    user_text: str | None,
    attachments: list[AttachmentEnvelope] | None,
    earlier_refs: tuple[PreparedResourceRef, ...] = (),
) -> RunResourceManifestSnapshot:
    entries = assemble_resource_catalog(
        ResourceCatalogSource(
            user_message_id=source_message_id,
            user_text=user_text,
            attachments=[
                AttachmentResource(
                    file_id=attachment.file_id,
                    mime_type=attachment.mime_type,
                    size_bytes=attachment.size_bytes,
                    content_digest=attachment.content_digest,
                )
                for attachment in (attachments or [])
            ],
        )
    )
    refs = [
        PreparedResourceRef(
            ref_id=entry.ref_id,
            kind=entry.kind,
            source_message_id=entry.source_message_id,
            mime_type=entry.mime_type,
            size_bytes=entry.size_bytes,
            content_digest=entry.content_digest,
        )
        for entry in entries
    ]
    current = {ref.ref_id for ref in refs}
    refs.extend(ref for ref in earlier_refs if ref.ref_id not in current)
    return RunResourceManifestSnapshot(
        manifest_id=f"manifest-{_sha256_hex(json.dumps([ref.model_dump(mode='json') for ref in refs]))}",
        refs=refs,
        content_digest=_sha256_hex(
            json.dumps([ref.model_dump(mode="json") for ref in refs])
        ),
    )


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()
