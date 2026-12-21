"""How an A2A task's frames become a Step's reply: its text and its files.

Copied, not moved, from ``orchestrator_direct_client.py`` for the step path:
the artifact merge of ``DirectA2AStream._remember_artifact_text``, the text
join of ``_task_to_observation_kwargs``, ``_agent_error`` and
``_is_retryable_agent_card_fetch_error``. Piece 9 deletes the direct client;
``tests/test_task_text.py`` runs its cases against this copy.

``task`` and ``message`` frames are snapshots; ``status_update`` and
``artifact_update`` frames are deltas. An artifact update replaces or, with
``append``, extends the artifact of its id; a final status without a message
keeps the earlier artifact text; status text equal to the artifact text after
trimming is kept once. An artifact's data parts follow the text, each as compact
JSON on its own line; its file parts are the reply's files, and a reply of files
only names them. File parts of a status message are not read.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from common.a2a_constants import (
    HYBRO_A2A_ERROR_METADATA_KEY,
    normalize_task_state_value,
)
from common.utils.a2a_helpers import (
    append_artifact_to_task_dict,
    extract_parts,
    get_text_from_message,
)

from .artifact_storage import MAX_FILE_PARTS, MAX_TOTAL_ENCODED_BYTES

TERMINAL_STATES = frozenset({"completed", "failed", "canceled", "rejected", "expired"})
QUESTION_STATES = frozenset({"input-required", "auth-required"})
_AGENT_ERROR_CODE = re.compile(r"[A-Za-z][A-Za-z0-9_.:-]{0,63}")

AgentErrorText = Callable[[str], str]


def task_state(task: Any) -> str:
    """The task's state; anything unknown counts as working."""
    return normalize_task_state_value(task.status.state) or "working"


class ReplyFilesOverLimit(Exception):
    """A stream sent more file parts, or more bytes of them, than a reply keeps."""


def _artifact_entry(artifact: Any) -> dict[str, Any]:
    """One artifact's id and its parts, as ``append_artifact_to_task_dict`` merges:
    a text, or the dict of a file or a data part."""
    extracted = extract_parts(list(artifact.parts or []))
    return {
        "artifact_id": artifact.artifact_id,
        "parts": [
            *extracted.text_parts,
            *extracted.file_parts,
            *extracted.data_parts,
        ],
    }


def _entries(task: Any) -> list[dict[str, Any]]:
    return [_artifact_entry(artifact) for artifact in task.artifacts or []]


def _parts(entries: Iterable[dict[str, Any]], kind: str) -> list[Any]:
    parts = [part for entry in entries for part in entry["parts"]]
    if kind == "text":
        return [part for part in parts if isinstance(part, str)]
    return [p for p in parts if not isinstance(p, str) and p["kind"] == kind]


def _files(entries: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return [part.get("file") or {} for part in _parts(entries, "file")]


def _over_limit(files: list[dict[str, Any]]) -> bool:
    encoded = sum(len(file.get("bytes") or "") for file in files)
    return len(files) > MAX_FILE_PARTS or encoded > MAX_TOTAL_ENCODED_BYTES


def _text(task: Any, entries: list[dict[str, Any]]) -> str:
    """The reply text of a task whose artifacts are ``entries``."""
    text = get_text_from_message(getattr(task.status, "message", None))
    artifact_text = "".join(_parts(entries, "text"))
    # Agents often repeat the result in the final status message; keep it once.
    if artifact_text and text and text.strip() != artifact_text.strip():
        text = f"{text}\n{artifact_text}".strip()
    else:
        text = artifact_text or text
    data = [
        json.dumps(part["data"], ensure_ascii=False, separators=(",", ":"))
        for part in _parts(entries, "data")
    ]
    if data:
        text = "\n".join([text, *data] if text else data)
    if not text and (files := _files(entries)):
        named = ", ".join(
            f"{file.get('name') or 'file'} ({file.get('mimeType') or 'binary'})"
            for file in files
        )
        text = f"[Generated file: {named}]"
    return text


def reply_text(task: Any) -> str:
    """The task's reply text: its status text and its artifacts' text and data."""
    return _text(task, _entries(task))


def reply_files(task: Any) -> list[dict[str, Any]]:
    """The file of each file part of the task's artifacts: its ``name``,
    ``mimeType``, and ``bytes`` (base64) or ``uri``."""
    return _files(_entries(task))


class StreamText:
    """The artifacts a stream has delivered so far, and its final reply."""

    def __init__(self) -> None:
        self._entries: list[dict[str, Any]] = []

    def add(self, frame: str, task: Any) -> str | None:
        """Take one parsed frame; the reply text when the task ended, else None.
        ``ReplyFilesOverLimit`` when the files held now are over a limit."""
        brought: list[dict[str, Any]] = []
        if frame == "artifact_update":
            for artifact in task.artifacts or []:
                entry = _artifact_entry(artifact)
                brought.append(entry)
                self._entries = append_artifact_to_task_dict(
                    self._entries, entry, append=bool(artifact.append)
                )
        elif frame != "status_update":
            brought = self._entries = _entries(task)
        # Only a frame that brings a file can pass a limit; a long text of many
        # frames is not counted again for each.
        if _files(brought) and _over_limit(self.files):
            raise ReplyFilesOverLimit
        if task_state(task) not in TERMINAL_STATES:
            return None
        # A terminal status update is a delta without artifacts, so the answer
        # is what arrived in earlier frames.
        return _text(task, self._entries)

    @property
    def files(self) -> list[dict[str, Any]]:
        """The file of each file part held now, as ``reply_files``."""
        return _files(self._entries)


def agent_error(
    task: Any, agent_error_text: AgentErrorText
) -> tuple[str | None, str | None]:
    """Read the agent's own failure code from the documented metadata key.

    Untrusted remote data: only a short identifier code and the message made
    public by ``agent_error_text`` are kept; anything else is ignored.
    """
    message = getattr(getattr(task, "status", None), "message", None)
    metadata = getattr(message, "metadata", None)
    raw = (
        metadata.get(HYBRO_A2A_ERROR_METADATA_KEY)
        if isinstance(metadata, Mapping)
        else None
    )
    if not isinstance(raw, Mapping):
        return None, None
    code = raw.get("code")
    if not isinstance(code, str) or not _AGENT_ERROR_CODE.fullmatch(code):
        return None, None
    text = raw.get("message")
    if not isinstance(text, str) or not text.strip():
        return code, None
    return code, agent_error_text(text) or None


_RETRYABLE_AGENT_CARD_STATUS_CODES = frozenset({408, 425, 429})
_NETWORK_EXCEPTION_NAMES = frozenset(
    {
        "ClientConnectorError",
        "ConnectError",
        "ConnectTimeout",
        "ConnectionResetError",
        "NetworkError",
        "PoolTimeout",
        "ProxyError",
        "ReadError",
        "ReadTimeout",
        "RemoteProtocolError",
        "ServerDisconnectedError",
        "WriteError",
        "WriteTimeout",
        "gaierror",
    }
)
_NETWORK_ERROR_MARKERS = (
    "all connection attempts failed",
    "connection refused",
    "connection reset",
    "connection timed out",
    "network is unreachable",
    "name or service not known",
    "server disconnected",
    "temporary failure in name resolution",
    "timed out",
)


def _exception_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        current = current.__cause__ or current.__context__
    return chain


def _exception_status_code(exc: BaseException) -> int | None:
    for current in _exception_chain(exc):
        value = getattr(current, "status_code", None)
        if type(value) is int:
            return value
        response = getattr(current, "response", None)
        value = getattr(response, "status_code", None)
        if type(value) is int:
            return value
    return None


def is_retryable_agent_card_fetch_error(exc: BaseException) -> bool:
    """A card fetch failure that a later attempt may not repeat."""
    status_code = _exception_status_code(exc)
    if status_code is not None:
        return status_code in _RETRYABLE_AGENT_CARD_STATUS_CODES or status_code >= 500
    for current in _exception_chain(exc):
        if isinstance(current, (ConnectionError, TimeoutError)):
            return True
        if current.__class__.__name__ in _NETWORK_EXCEPTION_NAMES:
            return True
        message = str(current).lower()
        if any(marker in message for marker in _NETWORK_ERROR_MARKERS):
            return True
    return False


__all__ = [
    "QUESTION_STATES",
    "TERMINAL_STATES",
    "AgentErrorText",
    "ReplyFilesOverLimit",
    "StreamText",
    "agent_error",
    "is_retryable_agent_card_fetch_error",
    "reply_files",
    "reply_text",
    "task_state",
]
