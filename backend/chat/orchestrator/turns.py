"""The bundled orchestrator's stored records and their ids.

The ``loop_state`` field's type comes from ``execution.orchestrator.models``:
B1 debt, listed in ``tests/test_module_boundaries.py`` and removed in PR 8.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    field_validator,
    model_validator,
)

from execution.orchestrator.models import AgentMessage, OrchestratorRunState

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
# Why a turn is canceled: the user's Stop or its room's close.
CancelCause = Literal["user_requested", "room_closed"]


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


def _normalized(value: Any) -> Any:
    """``value`` with every nested model dumped and every datetime made UTC
    and cut to milliseconds.

    A model instance is dumped, so pydantic validates it again: it does not
    re-validate an instance, and the loop's states come from ``model_copy``,
    which does not validate either.
    """

    if isinstance(value, BaseModel):
        value = value.model_dump()
    if isinstance(value, datetime):
        return _utc_milliseconds(value)
    if isinstance(value, dict):
        return {key: _normalized(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_normalized(item) for item in value]
    return value


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ToolTarget(_Record):
    """Which agent and skill a catalog tool sends a Step to."""

    tool_name: str
    agent_id: str
    skill_id: str | None = None
    label: str


class TurnSettlement(_Record):
    """How far the turn's settlement got; each flag is set after its step."""

    final_message_id: str | None = None
    final_stored: bool = False
    answer_written: bool = False
    settled_written: bool = False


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
    # The model's tool call id, which the batch entry and the transcript use.
    model_call_id: str | None = None
    assistant_message_id: str | None = None
    # When the core's receipt arrived, for the 60-s read.
    receipt_at: datetime | None = None

    _utc_times = field_validator("receipt_at")(
        lambda value: None if value is None else _utc_milliseconds(value)
    )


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
    # The model loop's state; the loop reads and writes only this.
    loop_state: OrchestratorRunState | None = None
    tool_targets: list[ToolTarget] = Field(default_factory=list)
    settlement: TurnSettlement | None = None
    # Set, best effort, when the turn's own task left it open (B3 O8, O10):
    # recovery then closes the turn instead of resuming it.
    left_open_at: datetime | None = None
    # A cancel request, stored before any task is told, and read by every
    # runner before its body. Its one writer is the store's
    # ``request_cancel``; ``replace`` never writes it.
    cancel_requested: CancelCause | None = None
    state_version: int = Field(ge=0)
    created_at: datetime
    updated_at: datetime

    _utc_times = field_validator("created_at", "updated_at")(_utc_milliseconds)

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, data: Any) -> Any:
        """Every datetime, nested ones included, UTC and cut to milliseconds,
        as BSON keeps it, so a write's copy equals what a read returns."""

        return _normalized(data)


class TurnMemory(_Record):
    """One earlier turn of the room, as the history read projects it."""

    turn_id: str
    user_message_id: str | None = None
    memory_user_text: str
    memory_answer_text: str | None = None
    room_epoch: int
    created_at: datetime

    _utc_times = field_validator("created_at")(_utc_milliseconds)


TRANSCRIPT = TypeAdapter(list[AgentMessage])


def validate_transcript(value: Any) -> list[Any]:
    """A stored transcript as typed messages, its datetimes restored to UTC."""

    return TRANSCRIPT.validate_python(_normalized(value))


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


# A turn's id starts with this, so a reader can tell it from a core Run's.
TURN_ID_PREFIX = "turn_"


def new_turn_id() -> str:
    return TURN_ID_PREFIX + secrets.token_hex(16)


def step_id(turn_id: str, index: int) -> str:
    """The Step's ``client_request_id``: the same on every retry."""

    return f"{turn_id}:{index}"


def call_id(turn_id: str, index: int) -> str:
    """The tool call id of a room frame: ``^inv_[A-Za-z0-9_-]{8,128}$``."""

    return f"inv_{turn_id[5:]}_{index}"


__all__ = [
    "OPEN_TURN_STATUSES",
    "CancelCause",
    "ChatTurn",
    "LinkState",
    "RoomSessionLink",
    "TurnCall",
    "TurnRequestTaken",
    "TurnRoomBusy",
    "TurnMemory",
    "TurnSettlement",
    "TurnStatus",
    "ToolTarget",
    "TURN_ID_PREFIX",
    "call_id",
    "new_turn_id",
    "step_id",
    "validate_transcript",
]
