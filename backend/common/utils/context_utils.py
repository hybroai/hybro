"""Render or remove the editor's agent mentions in a stored message."""

from __future__ import annotations

import re

# An id holds no white space, ``<`` or ``>``, so code such as ``List<@NonNull T>`` is
# not the start of a mention.
_AGENT_MENTION_PATTERN = re.compile(r"<@([^|<>\s]+)\|([^>]+)>")
_ADDRESS_PATTERN = re.compile(rf"\s*(?:{_AGENT_MENTION_PATTERN.pattern}\s*)+")


def clean_mention_format(
    text: str, room_agent_set: dict[str, str] | None = None
) -> str:
    """
    Convert <@uuid|name> mentions to clean @AgentName format for storage.

    Args:
        text: Raw message text with mentions like "<@d7d6dbb1-...|N8n Agent>"
        room_agent_set: Dict of {agent_id: agent_name} from room

    Returns:
        Clean text like "@N8n Agent check my email"

    Example:
        Input:  "<@d7d6dbb1-e1ba-48f3-946b-48c6adb98f4d|N8n Personal AI Assistant Agent> can you check me email today?"
        Output: "@N8n Personal AI Assistant Agent can you check me email today?"
    """
    room_agent_set = room_agent_set or {}

    def replace_mention(match: re.Match) -> str:
        agent_id = match.group(1)
        agent_name = match.group(2)
        # Prefer name from room_agent_set if available for consistency
        display_name = room_agent_set.get(agent_id, agent_name)
        return f"@{display_name}"

    cleaned = _AGENT_MENTION_PATTERN.sub(replace_mention, text)
    # Clean up any extra whitespace
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def name_agent_mentions(text: str) -> str:
    """The text with each mention token as ``@AgentName``, and every space and
    line break kept."""

    return _AGENT_MENTION_PATTERN.sub(r"@\2", text)


def drop_address(text: str) -> str:
    """The text without the mentions it starts with, which only say whom it is
    for. One inside a sentence is part of what it says."""

    address = _ADDRESS_PATTERN.match(text)
    return text[address.end() :] if address else text


def split_agent_mentions(text: str) -> tuple[str, list[tuple[str, str]]]:
    """Split a user message into clean text and its explicit Agent mentions.

    The stored message keeps the editor's ``<@agent-id|AgentName>`` token so the
    UI can render it as a chip. A consumer presenting the message to a model
    should not receive that token: it carries an internal id and an editor
    syntax the model cannot interpret.

    Returns the text with those tokens removed, plus the ``(agent_id,
    agent_name)`` pairs in the order they appeared. Line breaks are preserved;
    only the gap the removed token left behind is collapsed.
    """
    source = text or ""
    mentions = [
        (match.group(1), match.group(2))
        for match in _AGENT_MENTION_PATTERN.finditer(source)
    ]
    if not mentions:
        return source.strip(), []

    cleaned = _AGENT_MENTION_PATTERN.sub("", source)
    cleaned = re.sub(r"[^\S\n]{2,}", " ", cleaned)
    cleaned = "\n".join(line.strip() for line in cleaned.split("\n")).strip()
    if not cleaned:
        # A message that is nothing but mentions still needs a turn body.
        cleaned = " ".join(f"@{name}" for _, name in mentions)
    return cleaned, mentions
