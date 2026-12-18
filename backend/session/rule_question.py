"""The question a check rule asks the owner about one agent call.

The two answers it takes, its id, and its text. This module imports nothing
from ``session``: the waiter and the question reads use its words.

The text is what the owner decides on, so it shows the task the agent would
get, says what it cut or hid, and never shows a secret.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from common.utils.agent_card_skills import agent_card_skills

# The only two answers to a check rule's question. Exactly the first approves.
APPROVE = "Approve"
REJECT = "Reject"
# The longest call task text the question shows the owner.
TASK_TEXT_LIMIT = 2_000
# Bounds on the rest of the question, so that the whole of it stays inside the
# 4,000 characters the Room shows of a question prompt.
LABEL_LIMIT = 200
ARGUMENT_NAME_LIMIT = 64
ARGUMENT_NAMES_SHOWN = 10

# ``sanitize(text, secret_values=...)``: the text with every secret masked.
Sanitize = Callable[..., str]

# Characters a question shows as "?": controls (other than newline and tab),
# format characters such as bidi controls and tag characters, line and
# paragraph separators, private-use, surrogate and unassigned code points,
# variation selectors, and characters that render as blank (Hangul fillers,
# the braille blank, the combining grapheme joiner).
_HIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Co", "Cs", "Cn", "Zl", "Zp"})
_BLANK_CHARACTERS = frozenset("\u034f\u115f\u1160\u2800\u3164\uffa0")
# Combining marks shown on one base character; the rest of a run is hidden.
_MARKS_SHOWN = 2
_BLANK_LINES = re.compile(r"\n(?:[^\S\n]*\n){2,}")


def _hidden(char: str) -> bool:
    if char in "\n\t":
        return False
    point = ord(char)
    return (
        unicodedata.category(char) in _HIDDEN_CATEGORIES
        or char in _BLANK_CHARACTERS
        or 0xFE00 <= point <= 0xFE0F
        or 0xE0100 <= point <= 0xE01EF
    )


def _one_line(text: str) -> str:
    """Text for one line of a rule question.

    Hidden characters become spaces, and combining marks past the first two
    on one character are dropped, so the line cannot draw over the others.
    """
    kept: list[str] = []
    marks = 0
    for char in text:
        marks = marks + 1 if unicodedata.category(char).startswith("M") else 0
        if marks > _MARKS_SHOWN:
            continue
        kept.append(" " if _hidden(char) else char)
    return " ".join("".join(kept).split())


def _visible_text(text: str) -> tuple[str, int]:
    """Task text as the owner sees it, and how many characters it hid.

    Each hidden character, and each combining mark past the first two on one
    base character, is shown as "?"; other spaces become a plain space; and
    runs of blank lines collapse to one. Nothing in the text renders as
    nothing, draws over the lines above it, or pushes the rest out of view.
    """
    shown: list[str] = []
    hidden = 0
    marks = 0
    for char in text.replace("\r\n", "\n"):
        category = unicodedata.category(char)
        marks = marks + 1 if category.startswith("M") else 0
        if _hidden(char) or marks > _MARKS_SHOWN:
            shown.append("?")
            hidden += 1
        else:
            shown.append(" " if category == "Zs" else char)
    return _BLANK_LINES.sub("\n\n", "".join(shown)), hidden


def _argument_name(name: str, sanitize: Sanitize, secrets: Iterable[str]) -> str:
    """One argument name as the question names it: plain and bounded."""
    safe = sanitize(name, secret_values=secrets)
    plain = "".join(
        char if char.isascii() and (char.isalnum() or char in "_-.") else "_"
        for char in safe
    )
    return plain[:ARGUMENT_NAME_LIMIT] or "_"


def rule_question_text(
    label: str,
    arguments: Mapping[str, Any],
    *,
    sanitize: Sanitize,
    secrets: tuple[str, ...],
) -> str:
    """Fixed question text, with the call's task text the owner approves.

    Hybro's notes (a cut task text, the other arguments) come right after the
    question line and before the task text, so nothing in the task text can
    add to them or move them. The text is cut after it is sanitized, so a cut
    never splits a secret before it is masked.
    """
    label = _one_line(sanitize(label, secret_values=secrets))
    lines = [f"Allow this call to {label[:LABEL_LIMIT]}?"]
    task = arguments.get("task")
    body = ""
    if isinstance(task, str) and task.strip():
        shown, hidden = _visible_text(sanitize(task.strip(), secret_values=secrets))
        # Again, for a secret a hidden character had split.
        shown = sanitize(shown, secret_values=secrets)
        body = shown[:TASK_TEXT_LIMIT]
        if len(shown) > TASK_TEXT_LIMIT:
            lines.append(
                f"The task text is {len(shown):,} characters long; only "
                f"the first {TASK_TEXT_LIMIT:,} are shown below."
            )
        if hidden:
            lines.append(
                f"The task text has {hidden:,} hidden or control "
                'characters, shown as "?".'
            )
    else:
        lines.append("The call has no task text.")
    others = sorted(
        _argument_name(name, sanitize, secrets)
        for name in arguments
        if not (name == "task" and body)
    )
    if others:
        named = ", ".join(others[:ARGUMENT_NAMES_SHOWN])
        more = len(others) - ARGUMENT_NAMES_SHOWN
        if more > 0:
            named = f"{named}, and {more} more"
        lines.append(f"The call also sends these arguments, not shown: {named}.")
    text = "\n".join(lines)
    return f"{text}\n\n{body}" if body else text


def call_label(
    raw_card: dict[str, Any],
    *,
    agent_id: str,
    registry_name: str | None,
    skill_id: str | None,
) -> str:
    """The agent and skill a call names, as the Run's tool label shows them.

    Without ``skill_id`` the call takes the card's first skill. A skill the
    card does not list is named by its id: the Run refuses it later.
    """
    card = agent_card_skills(
        raw_card,
        agent_id=agent_id,
        registry_name=registry_name,
        registry_description=None,
    )
    if skill_id is None:
        skill = card.skills[0].name if card.skills else None
    else:
        skill = next((s.name for s in card.skills if s.skill_id == skill_id), skill_id)
    label = card.name if skill is None else f"{card.name} - {skill}"
    return label.strip()[:120] or "Agent"


def step_question_id(user_message_id: str) -> str:
    """The question of one Step; the same id each time it is created."""
    digest = hashlib.sha256(f"{user_message_id}:rule-ask".encode()).hexdigest()
    return f"step-ask-{digest}"


__all__ = [
    "APPROVE",
    "REJECT",
    "Sanitize",
    "call_label",
    "rule_question_text",
    "step_question_id",
]
