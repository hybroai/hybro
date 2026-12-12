"""A turn's memory of the room (old 5.6 "Memory", D27).

The turn record keeps what today's room memory keeps: the user's text as
memory renders it (``memory_user_text``) and the stored answer
(``memory_answer_text``). At turn start the room's earlier turns of the
same epoch become the model's background context, through today's window
rules (``execution/orchestrator_routing.py``: the last 10 messages, each cut
to 4,000 characters, starting with a user message), with each kept turn's
record of user answers attached.

The same read gives the earlier files (B6 3.4): the files each turn offered
and the files its calls returned, as today's ``_run_resources`` labels a
Run's, selected as ``_earlier_resources`` selects them (newest turn first,
each ref once, at most 20 of the last 50 turns), without a returned file of
another Session than the current one.

The imports from ``execution`` and ``context_memory`` are B1 debt, listed in
``tests/test_module_boundaries.py`` and removed in PR 8.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from chat.orchestrator.repository import MongoChatTurnStore
from chat.orchestrator.turns import ChatTurn, TurnFile, TurnMemory
from common.dto import MessageRecord
from common.utils.context_utils import clean_mention_format
from context_memory.projection import (
    build_turn_content,
    extract_message_attachments,
    extract_raw_message_text,
)
from execution.orchestrator.models import (
    ModelMessage,
    ModelTextPart,
    PreparedResourceRef,
)
from execution.orchestrator.transcript import resolved_user_answers
from execution.orchestrator_routing import (
    _MAX_EARLIER_RESOURCE_TURNS,
    _MAX_EARLIER_RESOURCES,
    _attach_turn_records,
    _earlier_turn_record,
    _history_entries,
)

# The turns one history read takes; the window keeps 10 messages of them.
HISTORY_TURNS = 50
ANSWER_AGENT_ID = "system:hybro"
_RECORD_HEADER = "[platform record of this earlier turn]"
_OLDER_HEADER = "[platform record of older turns in this room]"


def artifact_ref(file_id: str) -> str:
    """A returned file's ref: its content URL, as today's refs are."""

    return f"/api/v1/files/{file_id}/content"


def returned_file(
    reply: dict[str, Any], *, session_id: str | None, source_message_id: str | None
) -> TurnFile:
    """One of a Step's ``reply_files`` as a file the model can name."""

    return TurnFile(
        ref_id=artifact_ref(reply["file_id"]),
        kind="artifact",
        file_id=reply["file_id"],
        name=reply.get("name") or "",
        mime_type=reply.get("mime_type"),
        size_bytes=reply.get("size_bytes") or 0,
        session_id=session_id,
        source_message_id=source_message_id,
    )


def resource_ref(file: TurnFile) -> PreparedResourceRef:
    """A file as the manifest's ref."""

    return PreparedResourceRef(
        ref_id=file.ref_id,
        kind=file.kind,
        source_message_id=file.source_message_id or "",
        mime_type=file.mime_type,
        size_bytes=file.size_bytes,
        content_digest=file.content_digest,
    )


def memory_user_text(message: MessageRecord, room_agent_set: dict[str, str]) -> str:
    """The user's text as room memory renders it
    (``context_memory.projection.project_message_from_history``)."""

    content = message.content
    clean = clean_mention_format(extract_raw_message_text(content), room_agent_set)
    return build_turn_content(clean, extract_message_attachments(content))


@dataclass(frozen=True, slots=True)
class _HistoryItem:
    """One message, shaped as room memory's turns for ``_history_entries``."""

    turn_id: str
    role: str
    content: str
    agent_id: str | None = None
    brief_summary: str | None = None


@dataclass(frozen=True, slots=True)
class _History:
    conversation_history: list[_HistoryItem] = field(default_factory=list)


def _user_key(user_message_id: str | None, turn_id: str) -> str:
    return f"message:{user_message_id or turn_id}"


def _turn_resources(memory: TurnMemory) -> list[tuple[TurnFile, str]]:
    """A turn's files with their labels, as ``_run_resources`` gives a Run's:
    the files it offered, then each call's returned files, each ref once."""

    producers: dict[str, str] = {}
    targets = {target.tool_name: target for target in memory.tool_targets}
    files = list(memory.files)
    for call in memory.calls:
        target = targets.get(call.tool_name)
        for reply in call.reply_files:
            # No switch happens after a receipt: every returned file is in
            # the turn's final Session.
            file = returned_file(
                reply,
                session_id=memory.session_id,
                source_message_id=memory.user_message_id,
            )
            files.append(file)
            if target is not None:
                producers.setdefault(file.ref_id, target.agent_name or target.label)
    resources: list[tuple[TurnFile, str]] = []
    seen: set[str] = set()
    for file in files:
        if file.ref_id in seen:
            continue
        seen.add(file.ref_id)
        mime = file.mime_type or "unknown type"
        if file.kind == "attachment":
            resources.append((file, f"attachment the user uploaded ({mime})"))
            continue
        label = f"Artifact ({mime})"
        producer = producers.get(file.ref_id)
        resources.append(
            (file, f"{label} produced by {producer}" if producer else label)
        )
    return resources


def _earlier_files(
    user_keys: list[str],
    memories: dict[str, TurnMemory],
    current_session: str | None,
) -> list[tuple[str, TurnFile, str]]:
    """The newest earlier files, as ``_earlier_resources`` selects them; a
    returned file of another Session is skipped before it counts."""

    found: list[tuple[str, TurnFile, str]] = []
    seen: set[str] = set()
    for key in reversed(user_keys[-_MAX_EARLIER_RESOURCE_TURNS:]):
        memory = memories.get(key)
        if memory is None:
            continue
        for file, label in reversed(_turn_resources(memory)):
            if file.ref_id in seen:
                continue
            if file.kind == "artifact" and (
                current_session is None or file.session_id != current_session
            ):
                continue
            seen.add(file.ref_id)
            found.append((key, file, label))
            if len(found) >= _MAX_EARLIER_RESOURCES:
                return found
    return found


async def turn_history(
    store: MongoChatTurnStore, turn: ChatTurn, current_session: str | None
) -> tuple[list[Any], list[TurnFile]]:
    """The model's background context for ``turn`` and the earlier files.

    The context: earlier turns of its room and epoch, oldest first, each
    kept turn with its record of answers and files, and the older turns'
    files on the first message. The files: newest first, at most 20, none
    returned in a Session other than ``current_session``.
    """

    memories = await store.history(
        turn.room_id,
        room_epoch=turn.room_epoch,
        before=turn.created_at,
        limit=HISTORY_TURNS,
    )
    items: list[_HistoryItem] = []
    turn_ids: dict[str, str] = {}
    by_key: dict[str, TurnMemory] = {}
    for memory in memories:
        key = _user_key(memory.user_message_id, memory.turn_id)
        turn_ids[key] = memory.turn_id
        by_key[key] = memory
        items.append(
            _HistoryItem(turn_id=key, role="user", content=memory.memory_user_text)
        )
        if memory.memory_answer_text:
            items.append(
                _HistoryItem(
                    turn_id=f"answer:{memory.turn_id}",
                    role="agent",
                    agent_id=ANSWER_AGENT_ID,
                    content=memory.memory_answer_text,
                )
            )
    entries, user_keys = _history_entries(
        _History(items), _user_key(turn.user_message_id, turn.turn_id)
    )
    earlier = _earlier_files(user_keys, by_key, current_session)
    kept_keys = {key for key, _ in entries if key is not None}
    kept = [turn_ids[key] for key, _ in entries if key is not None]
    transcripts = await store.transcripts(kept)
    messages = [message for _, message in entries]
    records: dict[int, str] = {}
    for index, (key, _message) in enumerate(entries):
        if key is None:
            continue
        record = _earlier_turn_record(
            resolved_user_answers(transcripts.get(turn_ids[key], [])),
            [item for item in earlier if item[0] == key],  # type: ignore[misc]
            header=_RECORD_HEADER,
        )
        if record:
            records[index] = record
    older = _earlier_turn_record(
        [],
        [item for item in earlier if item[0] not in kept_keys],  # type: ignore[misc]
        header=_OLDER_HEADER,
    )
    if older and messages:
        messages[0] = ModelMessage(
            role=messages[0].role,
            content=[*messages[0].content, ModelTextPart(text=older)],
        )
    _attach_turn_records(messages, records)
    return messages, [file for _, file, _label in earlier]


__all__ = [
    "ANSWER_AGENT_ID",
    "HISTORY_TURNS",
    "artifact_ref",
    "memory_user_text",
    "resource_ref",
    "returned_file",
    "turn_history",
]
