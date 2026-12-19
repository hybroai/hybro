"""How an A2A task's frames become a Step's reply text.

Copied, not moved, from ``orchestrator_direct_client.py`` for the step path:
the artifact merge of ``DirectA2AStream._remember_artifact_text``, the text
join of ``_task_to_observation_kwargs``, ``_agent_error`` and
``_is_retryable_agent_card_fetch_error``. Piece 9 deletes the direct client;
``tests/test_task_text.py`` runs its cases against this copy.

``task`` and ``message`` frames are snapshots; ``status_update`` and
``artifact_update`` frames are deltas. An artifact update replaces or, with
``append``, extends the artifact of its id; a final status without a message
keeps the earlier artifact text; status text equal to the artifact text after
trimming is kept once. Returned files and data parts are not kept: a reply of
files only names them.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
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

TERMINAL_STATES = frozenset({"completed", "failed", "canceled", "rejected", "expired"})
QUESTION_STATES = frozenset({"input-required", "auth-required"})
_AGENT_ERROR_CODE = re.compile(r"[A-Za-z][A-Za-z0-9_.:-]{0,63}")

AgentErrorText = Callable[[str], str]


def task_state(task: Any) -> str:
    """The task's state; anything unknown counts as working."""
    return normalize_task_state_value(task.status.state) or "working"


def _artifact_value(artifact: Any, field: str) -> Any:
    if isinstance(artifact, Mapping):
        return artifact.get(field)
    return getattr(artifact, field, None)


def artifact_text_entry(artifact: Any) -> dict[str, Any]:
    """One artifact's id and text parts, as ``append_artifact_to_task_dict`` merges."""
    return {
        "artifact_id": artifact.artifact_id,
        "parts": extract_parts(list(artifact.parts)).text_parts,
    }


def reply_text(task: Any, *, earlier_artifact_text: Sequence[str] = ()) -> str:
    """The task's reply text: its status text and its artifacts' text.

    ``earlier_artifact_text`` is artifact text the task does not carry itself:
    a stream's status update is a delta, so the text of earlier frames is
    passed in and treated like the task's own artifact text.
    """
    text = get_text_from_message(getattr(task.status, "message", None))
    artifact_text_parts: list[str] = list(earlier_artifact_text)
    generated_file_descriptions: list[str] = []
    for artifact in list(task.artifacts or []):
        parts = _artifact_value(artifact, "parts") or []
        extracted = extract_parts(list(parts))
        artifact_text_parts.extend(extracted.text_parts)
        for file_part in extracted.file_parts:
            file = file_part.get("file") if isinstance(file_part, Mapping) else None
            name = (file.get("name") if isinstance(file, Mapping) else None) or "file"
            mime_type = (
                file.get("mime_type") or file.get("mimeType")
                if isinstance(file, Mapping)
                else None
            ) or "binary"
            generated_file_descriptions.append(f"{name} ({mime_type})")
    if artifact_text_parts:
        artifact_text = "".join(artifact_text_parts)
        # Agents often repeat the result in the final status message; keep it once.
        if text and text.strip() != artifact_text.strip():
            text = f"{text}\n{artifact_text}".strip()
        else:
            text = artifact_text
    if not text and generated_file_descriptions:
        text = f"[Generated file: {', '.join(generated_file_descriptions)}]"
    return text


class StreamText:
    """The artifact text a stream has delivered so far, and its final text."""

    def __init__(self) -> None:
        self._artifact_texts: list[dict[str, Any]] = []

    def add(self, frame: str, task: Any) -> str | None:
        """Take one parsed frame; the reply text when the task ended, else None."""
        if frame == "artifact_update":
            for artifact in task.artifacts or []:
                self._artifact_texts = append_artifact_to_task_dict(
                    self._artifact_texts,
                    artifact_text_entry(artifact),
                    append=bool(artifact.append),
                )
        elif frame != "status_update":
            self._artifact_texts = [
                artifact_text_entry(artifact) for artifact in task.artifacts or []
            ]
        if task_state(task) not in TERMINAL_STATES:
            return None
        # A terminal status update is a delta without artifacts, so the
        # answer that arrived in earlier frames is added back.
        return reply_text(
            task,
            earlier_artifact_text=(
                [text for entry in self._artifact_texts for text in entry["parts"]]
                if frame == "status_update"
                else ()
            ),
        )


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
    "StreamText",
    "agent_error",
    "artifact_text_entry",
    "is_retryable_agent_card_fetch_error",
    "reply_text",
    "task_state",
]
