"""The bundled orchestrator's stored records and their ids."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

# An ordered tuple, so the partial index's options are the same in every
# process (a frozenset's order changes with string hashing).
OPEN_TURN_STATUSES = ("accepted", "running", "waiting", "canceling", "settling")

TurnStatus = Literal[
    "accepted",
    "running",
    "waiting",
    "canceling",
    "settling",
    "completed",
    "failed",
    "canceled",
    "budget_exhausted",
]
LinkState = Literal["open", "closed", "deleting"]


def _utc_milliseconds(value: datetime) -> datetime:
    """Aware UTC truncated to milliseconds, as BSON stores it.

    Motor returns naive datetimes and BSON keeps only milliseconds, so a
    read-back record compares equal to a fresh one only after this.
    """

    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    else:
        value = value.astimezone(UTC)
    return value.replace(microsecond=(value.microsecond // 1000) * 1000)


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TurnCall(_Record):
    """One agent call of a turn: its Step and what was sent."""

    call_id: str
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    step_id: str
    agent_id: str | None = None
    skill_id: str | None = None
    # The whole body of POST /sessions/messages, written before the first
    # attempt so every retry sends the same body.
    send_body: dict[str, Any] | None = None
    step_state: str | None = None
    result: dict[str, Any] | None = None


class ChatTurn(_Record):
    """One room turn the bundled orchestrator plans (``chat_turns``)."""

    turn_id: str
    room_id: str
    room_epoch: int = Field(ge=1)
    user_message_id: str | None = None
    client_request_id: str
    session_id: str | None = None
    mode: str
    profile: str
    status: TurnStatus
    reason: str | None = None
    calls: list[TurnCall] = Field(default_factory=list)
    memory_user_text: str | None = None
    memory_answer_text: str | None = None
    driver_id: str | None = None
    state_version: int = Field(ge=0)
    created_at: datetime
    updated_at: datetime

    _utc_times = field_validator("created_at", "updated_at")(_utc_milliseconds)


class RoomSessionLink(_Record):
    """A room's Session with the Client API (``chat_room_sessions``)."""

    room_id: str
    session_id: str
    session_count: int = Field(ge=1)
    past_session_ids: list[str] = Field(default_factory=list)
    state: LinkState
    # None after a new Session opens.
    stream_cursor: int | None = None
    opened_at: datetime
    state_version: int = Field(ge=0)

    _utc_times = field_validator("opened_at")(_utc_milliseconds)


class TurnRoomBusy(Exception):
    """The room already has an open turn; ``turn`` is that turn."""

    def __init__(self, turn: ChatTurn) -> None:
        super().__init__("the room has an open turn")
        self.turn = turn


class TurnRequestTaken(Exception):
    """The room's ``client_request_id`` is taken; ``turn`` is its turn."""

    def __init__(self, turn: ChatTurn) -> None:
        super().__init__("the request id has a turn")
        self.turn = turn


def new_turn_id() -> str:
    return "turn_" + secrets.token_hex(16)


def step_id(turn_id: str, index: int) -> str:
    """The Step's ``client_request_id``: the same on every retry."""

    return f"{turn_id}:{index}"


def call_id(turn_id: str, index: int) -> str:
    """The tool call id of a room frame: ``^inv_[A-Za-z0-9_-]{8,128}$``."""

    return f"inv_{turn_id[5:]}_{index}"


__all__ = [
    "OPEN_TURN_STATUSES",
    "ChatTurn",
    "LinkState",
    "RoomSessionLink",
    "TurnCall",
    "TurnRequestTaken",
    "TurnRoomBusy",
    "TurnStatus",
    "call_id",
    "new_turn_id",
    "step_id",
]
