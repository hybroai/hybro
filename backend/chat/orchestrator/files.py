"""A call's files at send, and the Step's text (B6 3.5, 3.6).

A call names refs: an attachment ref is the chat file's id, an artifact ref
is ``/api/v1/files/{file_id}/content`` of a file a Step of the turn's
Session returned. ``resolve_files`` turns them into file ids of the turn's
Session: an attachment is copied into the Session once (the link's file
map keeps the copy's id), a returned file is used as it is.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from chat.orchestrator.client import PayloadTooLarge
from chat.orchestrator.contracts.transcript import strip_history_label
from chat.orchestrator.memory import artifact_ref
from chat.orchestrator.turns import TurnCall, TurnFile
from common.utils.context_utils import drop_address, name_agent_mentions
from room_files import FileTooLargeError

if TYPE_CHECKING:
    from chat.orchestrator.host import ChatTurnHost

# Precedes the person's message in a Step's text (D17).
LABEL = "[The user's original message]"
# A Step's text limit, as the core's and the tool's.
STEP_TEXT_LIMIT = 10_000
# The core's limit on a Step's files together (``models/session.py``).
MAX_CALL_FILES_BYTES = 25 * 1024 * 1024
# The largest chat file a copy reads (today's attachment limit).
MAX_COPY_BYTES = 5 * 1024 * 1024
_SEPARATOR = "\n\n" + LABEL + "\n"


class ChatFileReader(Protocol):
    """The chat room's files (``room_files``' service)."""

    async def get_for_room_file(
        self, conversation_id: str, file_id: str
    ) -> dict[str, Any] | None: ...

    async def get_bytes(self, file_id: str, *, max_bytes: int) -> bytes | None: ...


@dataclass(frozen=True, slots=True)
class FileFailure:
    """Why a call's files cannot be sent: the call's failed result."""

    code: str
    message: str


FILE_NOT_FOUND = FileFailure(
    "file_not_found", "A file of this call is no longer available."
)
FILE_TOO_LARGE = FileFailure("file_too_large", "A file of this call is too large.")
FILES_TOO_LARGE = FileFailure(
    "files_too_large", "The files of this call are larger than 25 MiB together."
)


def step_text(task: str, person_text: str, accepts_text: bool) -> str:
    """The Step's text (D17): the task, then the person's message under
    ``LABEL`` when the agent takes text, room is left and the task does not
    already say the same (white space and leading mentions aside). The message's
    mentions read ``@AgentName``. A history label the model copied from the
    transcript is dropped first. Lengths in code points, as the limit counts
    them."""

    task = strip_history_label(task)
    if not accepts_text or not person_text.strip():
        return task
    message = name_agent_mentions(person_text)
    unaddressed = name_agent_mentions(drop_address(person_text))
    if task.split() in (message.split(), unaddressed.split()):
        return task
    room = STEP_TEXT_LIMIT - len(task) - len(_SEPARATOR)
    if room <= 0:
        return task
    return task + _SEPARATOR + message[:room]


def call_file_refs(arguments: dict[str, Any]) -> list[str]:
    """The refs a call names: artifacts, then attachments, in its order."""

    return [
        *(arguments.get("artifact_refs") or []),
        *(arguments.get("attachment_refs") or []),
    ]


@dataclass(frozen=True, slots=True)
class _Artifact:
    file_id: str
    size_bytes: int
    in_session: bool


def _artifacts(host: ChatTurnHost) -> dict[str, _Artifact]:
    """The returned files a call of the turn can name, by ref: the turn's
    offered files and its calls' replies (sent in the turn's Session, since
    a switch moves only a turn with no receipt)."""

    turn = host.turn
    found = {
        file.ref_id: _Artifact(
            file.file_id, file.size_bytes, file.session_id == turn.session_id
        )
        for file in turn.files
        if file.kind == "artifact"
    }
    for call in turn.calls:
        for reply in call.reply_files:
            file_id = str(reply.get("file_id") or "")
            if file_id:
                found[artifact_ref(file_id)] = _Artifact(
                    file_id, int(reply.get("size_bytes") or 0), True
                )
    return found


async def resolve_files(
    host: ChatTurnHost, call: TurnCall, *, recopy: bool = False
) -> list[str] | FileFailure:
    """The file ids of the turn's Session for ``call``'s refs, in order.

    Checks the stored sizes first (25 MiB together), then copies each
    attachment the link's map has no copy of in the turn's Session, one
    after another, and keeps each copy in the map. ``recopy`` copies every
    attachment again. A storage or Mongo error propagates (Q6); a
    ``SessionGone`` on a copy goes to the caller's close handler.
    """

    turn = host.turn
    session_id = host.session_id
    artifacts = _artifacts(host)
    attachments = {
        file.ref_id: file for file in turn.files if file.kind == "attachment"
    }
    documents = await _documents(host, call, attachments, artifacts)
    if isinstance(documents, FileFailure):
        return documents
    link = await host.deps.links.get(turn.room_id)
    copies = (
        dict(link.files)
        if link is not None and link.state == "open" and link.session_id == session_id
        else {}
    )
    file_ids: list[str] = []
    for ref in call.file_refs:
        if ref not in attachments:
            file_ids.append(artifacts[ref].file_id)
            continue
        chat_file_id = attachments[ref].file_id
        copy_id = None if recopy else copies.get(chat_file_id)
        if copy_id is None:
            copied = await _copy(host, chat_file_id, documents[ref], session_id)
            if isinstance(copied, FileFailure):
                return copied
            copy_id = copied
        file_ids.append(copy_id)
    return file_ids


async def _documents(
    host: ChatTurnHost,
    call: TurnCall,
    attachments: dict[str, TurnFile],
    artifacts: dict[str, _Artifact],
) -> dict[str, dict[str, Any]] | FileFailure:
    """Each attachment's stored document (the chat-room guard: a ready file
    of this room), and the checks before any copy: every ref is a file the
    turn's Session can hold, and the stored sizes (the core checks those;
    a message's size can be 0) are at most 25 MiB together."""

    reader = host.deps.chat_files
    documents: dict[str, dict[str, Any]] = {}
    total = 0
    for ref in call.file_refs:
        if ref not in attachments:
            artifact = artifacts.get(ref)
            # A returned file of an old Session cannot be pointed at.
            if artifact is None or not artifact.in_session:
                return FILE_NOT_FOUND
            total += artifact.size_bytes
            continue
        if reader is None:
            return FILE_NOT_FOUND
        document = await reader.get_for_room_file(
            host.turn.room_id, attachments[ref].file_id
        )
        if document is None:
            return FILE_NOT_FOUND
        documents[ref] = document
        total += int(document.get("size_bytes") or 0)
    if total > MAX_CALL_FILES_BYTES:
        return FILES_TOO_LARGE
    return documents


async def _copy(
    host: ChatTurnHost,
    chat_file_id: str,
    document: dict[str, Any],
    session_id: str,
) -> str | FileFailure:
    # steps.py imports this module.
    from chat.orchestrator.steps import WAITING_CALL_SECONDS

    reader = host.deps.chat_files
    assert reader is not None
    try:
        content = await reader.get_bytes(chat_file_id, max_bytes=MAX_COPY_BYTES)
    except FileTooLargeError:
        return FILE_TOO_LARGE
    if content is None:
        return FILE_NOT_FOUND
    try:
        added = await host.client.add_file(
            session_id,
            name=str(document.get("file_name") or chat_file_id),
            mime_type=str(document.get("mime_type") or "application/octet-stream"),
            content=content,
            waits=host.task,
            deadline=host.client_clock() + WAITING_CALL_SECONDS,
        )
    except PayloadTooLarge:
        return FILE_TOO_LARGE
    # No match (the link closed, moved or is being deleted) keeps no entry;
    # the copy is still a file of the Session.
    await host.deps.links.set_file(
        host.turn.room_id, session_id, chat_file_id, added.file_id
    )
    return added.file_id


__all__ = [
    "FILES_TOO_LARGE",
    "FILE_NOT_FOUND",
    "FILE_TOO_LARGE",
    "LABEL",
    "MAX_CALL_FILES_BYTES",
    "ChatFileReader",
    "FileFailure",
    "call_file_refs",
    "resolve_files",
    "step_text",
]
