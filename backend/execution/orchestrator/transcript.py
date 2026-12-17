"""Reads over a Run's transcript."""

from __future__ import annotations

from .models import (
    AssistantMessage,
    ToolInteractionMessage,
    ToolResultMessage,
)


def unresolved_call_ids(messages: list[object]) -> set[str]:
    calls: set[str] = set()
    results: set[str] = set()
    for message in messages:
        if isinstance(message, AssistantMessage):
            calls.update(call.call_id for call in message.tool_calls)
        elif isinstance(message, (ToolResultMessage, ToolInteractionMessage)):
            results.add(message.call_id)
    return calls - results


__all__ = [
    "unresolved_call_ids",
]
