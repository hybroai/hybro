"""A stored message as text.

Copied from ``context_memory/projection.py``; the package may not import it.
"""

from __future__ import annotations

import json
from typing import Any


def build_turn_content(message_text: str, attachments: list[Any] | None = None) -> str:
    content = message_text or ""
    if not attachments:
        return content
    descriptions = [
        _format_attachment_for_turn(attachment) for attachment in attachments
    ]
    return f"{content}\n[Attachments: {', '.join(descriptions)}]"


def _format_attachment_for_turn(attachment: Any) -> str:
    name = _attachment_value(attachment, "file_name", "name") or "attachment"
    mime_type = (
        _attachment_value(attachment, "mime_type", "content_type") or "unknown type"
    )
    size_bytes = _attachment_value(attachment, "size_bytes", "size")
    size = _human_size(size_bytes) if size_bytes else "unknown size"
    return f"{name} ({mime_type}, {size})"


def _attachment_value(attachment: Any, *keys: str) -> Any:
    if isinstance(attachment, dict):
        for key in keys:
            if attachment.get(key) is not None:
                return attachment[key]
        return None
    for key in keys:
        value = getattr(attachment, key, None)
        if value is not None:
            return value
    return None


def _human_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes}B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.0f}KB"
    return f"{size_bytes / (1024 * 1024):.1f}MB"


def extract_raw_message_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        for key in (
            "message_text",
            "response_text",
            "response",
            "content",
            "message",
            "text",
        ):
            value = content.get(key)
            if isinstance(value, str) and value.strip():
                return value
        return ""
    return json.dumps(content, sort_keys=True, default=str)


def extract_message_attachments(content: Any) -> list[Any] | None:
    if isinstance(content, dict):
        attachments = content.get("attachments")
        if isinstance(attachments, list):
            return attachments
    return None
