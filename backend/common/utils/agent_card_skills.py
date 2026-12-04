"""How Hybro reads an Agent Card's name, modes and skills.

A step's tool catalog (``execution``) and agent discovery (``agent``) both use
these rules, so a client offers the skills and file types the core accepts.
Stored Cards come from remote agents, so every field is read defensively.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class CardSkill:
    # The identity a step names in ``skill_id``.
    skill_id: str
    # The card's non-blank skill name, else ``skill_id``.
    name: str
    # The skill's description, else the agent's, else "".
    description: str


@dataclass(frozen=True, slots=True)
class AgentCardSkills:
    name: str
    description: str
    input_modes: list[str]
    output_modes: list[str]
    # Card order, repeats dropped. Empty: a step calls the whole agent.
    skills: tuple[CardSkill, ...]


def agent_card_skills(
    raw_card: dict[str, Any],
    *,
    agent_id: str,
    registry_name: str | None,
    registry_description: str | None,
) -> AgentCardSkills:
    name = str(raw_card.get("name") or registry_name or agent_id)
    description = str(raw_card.get("description") or registry_description or "")
    input_modes = _mode_list(
        raw_card,
        "defaultInputModes",
        "default_input_modes",
        "input_modes",
        default=["text"],
    )
    output_modes = _mode_list(
        raw_card,
        "defaultOutputModes",
        "default_output_modes",
        "output_modes",
        default=[],
    )
    skills: list[CardSkill] = []
    seen: set[str] = set()
    for skill in _skill_items(raw_card):
        skill_name = _nonblank_string(skill.get("name"))
        skill_id = _nonblank_string(skill.get("id")) or skill_name
        if skill_id is None or skill_id in seen:
            continue
        seen.add(skill_id)
        skills.append(
            CardSkill(
                skill_id=skill_id,
                name=skill_name or skill_id,
                description=str(skill.get("description") or description or ""),
            )
        )
    return AgentCardSkills(
        name=name,
        description=description,
        input_modes=input_modes,
        output_modes=output_modes,
        skills=tuple(skills),
    )


def _mode_list(raw_card: dict[str, Any], *keys: str, default: list[str]) -> list[str]:
    for key in keys:
        value = raw_card.get(key)
        if isinstance(value, list):
            return [str(item) for item in value]
    return list(default)


def _skill_items(raw_card: dict[str, Any]) -> list[dict[str, Any]]:
    skills = raw_card.get("skills")
    if not isinstance(skills, list) or not skills:
        return []
    items: list[dict[str, Any]] = []
    for skill in skills:
        if isinstance(skill, dict):
            items.append(skill)
        elif hasattr(skill, "model_dump"):
            dumped = skill.model_dump(mode="json")
            if isinstance(dumped, dict):
                items.append(dumped)
    return items


def _nonblank_string(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value
    return None


__all__ = ["AgentCardSkills", "CardSkill", "agent_card_skills"]
