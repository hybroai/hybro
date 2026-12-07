"""A turn's memory of the room (old 5.6 "Memory", D27).

The turn record keeps what today's room memory keeps: the user's text as
memory renders it (``memory_user_text``) and the stored answer
(``memory_answer_text``). At turn start the room's earlier turns of the
same epoch become the model's background context, through today's window
rules (``execution/orchestrator_routing.py``: the last 10 messages, each cut
to 4,000 characters, starting with a user message), with each kept turn's
record of user answers attached.

The imports from ``execution`` and ``context_memory`` are B1 debt, listed in
``tests/test_module_boundaries.py`` and removed in PR 8.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from chat.orchestrator.repository import MongoChatTurnStore
from chat.orchestrator.turns import ChatTurn
from common.dto import MessageRecord
from common.utils.context_utils import clean_mention_format
from context_memory.projection import (
    build_turn_content,
    extract_message_attachments,
    extract_raw_message_text,
)
from execution.orchestrator.transcript import resolved_user_answers
from execution.orchestrator_routing import (
    _attach_turn_records,
    _earlier_turn_record,
    _history_entries,
)

# The turns one history read takes; the window keeps 10 messages of them.
HISTORY_TURNS = 50
ANSWER_AGENT_ID = "system:hybro"
_RECORD_HEADER = "[platform record of this earlier turn]"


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


async def turn_history(store: MongoChatTurnStore, turn: ChatTurn) -> list[Any]:
    """The model's background context for ``turn``: earlier turns of its
    room and epoch, oldest first, each kept turn with its answers record."""

    memories = await store.history(
        turn.room_id,
        room_epoch=turn.room_epoch,
        before=turn.created_at,
        limit=HISTORY_TURNS,
    )
    items: list[_HistoryItem] = []
    turn_ids: dict[str, str] = {}
    for memory in memories:
        key = _user_key(memory.user_message_id, memory.turn_id)
        turn_ids[key] = memory.turn_id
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
    entries, _ = _history_entries(
        _History(items), _user_key(turn.user_message_id, turn.turn_id)
    )
    kept = [turn_ids[key] for key, _ in entries if key is not None]
    transcripts = await store.transcripts(kept)
    messages = [message for _, message in entries]
    records: dict[int, str] = {}
    for index, (key, _message) in enumerate(entries):
        if key is None:
            continue
        record = _earlier_turn_record(
            resolved_user_answers(transcripts.get(turn_ids[key], [])),
            [],
            header=_RECORD_HEADER,
        )
        if record:
            records[index] = record
    _attach_turn_records(messages, records)
    return messages


__all__ = ["ANSWER_AGENT_ID", "HISTORY_TURNS", "memory_user_text", "turn_history"]
