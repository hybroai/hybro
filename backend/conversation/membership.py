from __future__ import annotations

from uuid import UUID


def normalize_room_agent_set(room_agent_set: dict | None) -> dict[str, str]:
    if not room_agent_set:
        return {}

    keys_look_like_ids = sum(1 for key in room_agent_set if _looks_like_agent_id(key))
    values_look_like_ids = sum(
        1 for value in room_agent_set.values() if _looks_like_agent_id(value)
    )
    if keys_look_like_ids >= values_look_like_ids:
        return {str(key): str(value) for key, value in room_agent_set.items()}
    return {
        str(agent_id): str(agent_name)
        for agent_name, agent_id in room_agent_set.items()
        if isinstance(agent_id, str)
    }


def _looks_like_agent_id(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        UUID(value)
        return True
    except ValueError:
        return False
