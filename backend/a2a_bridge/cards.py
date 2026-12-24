from __future__ import annotations

from typing import Any
from uuid import NAMESPACE_URL, uuid5

from common.protocols import JsonValue

_AGENT_NAMESPACE = uuid5(NAMESPACE_URL, "hybro.kimi-harness-bridge")
_WORD_MIN_LENGTH = 3
_MAX_ROLE_WORDS = 8


def harness_id_of(harness: dict[str, Any]) -> str:
    for key in ("id", "harnessId", "harness_id"):
        value = harness.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def harness_agent_id(harness_id: str) -> str:
    return uuid5(_AGENT_NAMESPACE, f"hybro:kimi-harness:{harness_id.strip()}").hex


def _display_name(harness: dict[str, Any]) -> str:
    name = str(harness.get("name") or "").strip()
    if not name:
        return "Kimi harness"
    if name.lower().startswith("kimi"):
        return name
    return f"Kimi — {name}"


def _role_words(harness: dict[str, Any]) -> list[str]:
    words: list[str] = []
    for key in ("name", "baseLabel", "role", "base"):
        raw = str(harness.get(key) or "")
        for token in raw.replace("—", " ").replace("-", " ").split():
            word = token.strip().lower()
            if len(word) >= _WORD_MIN_LENGTH and word.isalpha() and word not in words:
                words.append(word)
    for required in ("kimi", "harness", "a2a"):
        if required not in words:
            words.insert(0, required)
    return words[:_MAX_ROLE_WORDS]


def build_harness_card(
    harness: dict[str, Any],
    *,
    agent_id: str,
    card_url: str,
) -> dict[str, JsonValue]:
    """Build the A2A 1.0 Agent Card served for one bridged harness.

    A 1.0 card carries its endpoint only in ``supportedInterfaces``: the
    legacy top-level ``url``, ``protocolVersion``, and
    ``stateTransitionHistory`` fields are rejected by a strict protobuf parser.
    """
    name = _display_name(harness)
    role_words = _role_words(harness)
    description = (
        f"{name} is a Kimi harness agent reachable through the Hybro A2A bridge. "
        "Send it a message to start or continue a conversation with the harness."
    )
    skill_description = f"Converse with {name} on its persistent Kimi harness context."
    return {
        "name": name,
        "description": description,
        "version": "1.0.0",
        "supportedInterfaces": [
            {
                "url": card_url,
                "protocolBinding": "JSONRPC",
                "protocolVersion": "1.0",
            }
        ],
        "provider": {"organization": "Hybro"},
        "capabilities": {
            "streaming": False,
            "pushNotifications": False,
        },
        "defaultInputModes": ["text"],
        "defaultOutputModes": ["text"],
        "skills": [
            {
                "id": "converse",
                "name": "Conversation",
                "description": skill_description,
                "tags": list(role_words),
                "examples": ["Hello", "Continue where we left off"],
            }
        ],
    }
