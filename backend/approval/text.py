"""The text of a check rule's question, as the owner decides on it.

The agent's, the skill's and the files' names and the prompt come from others, so
nothing in them may hide text from the owner or add a line: a character that does
not show is a space in a name, and "?" in the prompt.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence

from models.session import SessionFile

# Controls (other than newline and tab), format characters such as bidi controls
# and tag characters, line and paragraph separators, private-use, surrogate and
# unassigned code points, variation selectors, and characters that render as
# blank (Hangul fillers, the braille blank, the combining grapheme joiner).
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
    """A name for one line of the question.

    Hidden characters become spaces, and combining marks past the first two on
    one character are dropped, so the line cannot draw over the others.
    """
    kept: list[str] = []
    marks = 0
    for char in text:
        marks = marks + 1 if unicodedata.category(char).startswith("M") else 0
        if marks > _MARKS_SHOWN:
            continue
        kept.append(" " if _hidden(char) else char)
    return " ".join("".join(kept).split())


def visible_text(text: str) -> str:
    """A prompt as the owner sees it.

    Each hidden character, and each combining mark past the first two on one
    base character, is shown as "?"; other spaces become a plain space; and runs
    of blank lines collapse to one. Nothing in the text renders as nothing,
    draws over the lines above it, or pushes the rest out of view.
    """
    shown: list[str] = []
    marks = 0
    for char in text.replace("\r\n", "\n"):
        category = unicodedata.category(char)
        marks = marks + 1 if category.startswith("M") else 0
        if _hidden(char) or marks > _MARKS_SHOWN:
            shown.append("?")
        else:
            shown.append(" " if category == "Zs" else char)
    return _BLANK_LINES.sub("\n\n", "".join(shown))


def call_question(
    agent: str | None,
    agent_id: str,
    skill: str | None,
    skill_id: str | None,
    *,
    files: Sequence[SessionFile] = (),
) -> str:
    """The question of a rule that says ask about a call to this agent, with a
    line for the files it gets. A name that shows nothing gives way to its id, and
    a skill named like its agent is left out."""
    label = _label(agent, agent_id)
    asked = _label(skill, skill_id)
    if asked and _one_line(skill or "") != label:
        label = f"{label} - {asked}"
    question = f"Allow this call to {label}?"
    if files:
        names = ", ".join(_label(file.name, file.file_id) for file in files)
        question += f"\nFiles: {names}"
    return question


def _label(name: str | None, identifier: str | None) -> str:
    return _one_line(name or "") or _one_line(visible_text(identifier or ""))


__all__ = ["call_question", "visible_text"]
