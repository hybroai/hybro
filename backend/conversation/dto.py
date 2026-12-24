"""Data shapes owned by the conversation module."""

from dataclasses import dataclass
from typing import Any, Literal


@dataclass(frozen=True)
class UserMessageInsertResult:
    """Atomic user-message insert outcome returned by persistence adapters."""

    message_id: str
    created: bool
    document: dict[str, Any]


@dataclass(frozen=True)
class TimelinePosition:
    timeline_sort_us: int
    source: Literal["user", "agent"]
    message_id: str


@dataclass(frozen=True)
class RoomTimelineEntry:
    source: Literal["user", "agent"]
    message: Any


@dataclass(frozen=True)
class RoomTimelinePage:
    entries: list[RoomTimelineEntry]
    has_more: bool
    next_position: TimelinePosition | None


__all__ = [
    "RoomTimelineEntry",
    "RoomTimelinePage",
    "TimelinePosition",
    "UserMessageInsertResult",
]
