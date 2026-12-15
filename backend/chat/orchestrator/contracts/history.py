"""Earlier turns as model messages.

Copied from ``execution/orchestrator_routing.py``; the package may not import it.
"""

from __future__ import annotations

from typing import Any

from .models import ModelMessage, ModelTextPart, PreparedResourceRef

_MAX_ROOM_HISTORY_MESSAGES = 10
_MAX_ROOM_HISTORY_CHARS_PER_MESSAGE = 4_000

# Earlier attachments and Agent artifacts a follow-up Run may select by ref.
_MAX_EARLIER_RESOURCES = 20
_MAX_EARLIER_RESOURCE_TURNS = 50


def _attach_turn_records(messages: list[ModelMessage], records: dict[int, str]) -> None:
    """Append each earlier turn's record after that turn's answer.

    Keyed by the user message index; attaching to the following assistant
    message keeps the history alternating.
    """
    for index, record in records.items():
        target = (
            index + 1
            if index + 1 < len(messages) and messages[index + 1].role == "assistant"
            else index
        )
        messages[target] = ModelMessage(
            role=messages[target].role,
            content=[*messages[target].content, ModelTextPart(text=record)],
        )


def _history_entries(
    state: Any, current_turn_id: str
) -> tuple[list[tuple[str | None, ModelMessage]], list[str]]:
    """Recent history as ``(user turn id or None, message)`` plus all user turns.

    The window keeps the most recent messages and starts with a user turn.
    """
    user_turn_ids: list[str] = []
    # (user turn id or None for an answer, message) in history order.
    entries: list[tuple[str | None, ModelMessage]] = []
    for turn in state.conversation_history:
        if turn.turn_id == current_turn_id:
            continue
        content = turn.content or turn.brief_summary
        if not isinstance(content, str) or not content.strip():
            continue
        content = content.strip()[:_MAX_ROOM_HISTORY_CHARS_PER_MESSAGE]
        if turn.role == "user":
            user_turn_ids.append(turn.turn_id)
            entries.append(
                (
                    turn.turn_id,
                    ModelMessage(role="user", content=[ModelTextPart(text=content)]),
                )
            )
        elif turn.role == "supervisor" or (
            turn.role == "agent" and turn.agent_id == "system:hybro"
        ):
            entries.append(
                (
                    None,
                    ModelMessage(
                        role="assistant", content=[ModelTextPart(text=content)]
                    ),
                )
            )
    entries = entries[-_MAX_ROOM_HISTORY_MESSAGES:]
    while entries and entries[0][1].role != "user":
        entries.pop(0)
    return entries, user_turn_ids


def _earlier_turn_record(
    answers: list[tuple[str, str]],
    resources: list[tuple[str, PreparedResourceRef, str]],
    *,
    header: str,
) -> str | None:
    """Platform note with a turn's user answers and still-selectable files."""
    if not answers and not resources:
        return None
    lines = [header]
    if answers:
        lines.append("The user gave these answers; treat them as user-supplied facts:")
        lines.extend(
            f"- Question: {question}\n  Answer: {answer}"
            for question, answer in answers
        )
    if resources:
        lines.append(
            "Files that Agents can still receive by reference "
            "(pass the id through attachment_refs or artifact_refs):"
        )
        lines.extend(
            f"- {ref.ref_id}: {label}" for _turn, ref, label in reversed(resources)
        )
    return "\n".join(lines)
