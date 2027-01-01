"""The bundled orchestrator's stored records and their ids."""

from __future__ import annotations

import re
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

from chat.orchestrator.contracts.models import AgentMessage, OrchestratorRunState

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
# A chat file id (``room_files.normalize_file_id``): the key of a link's file
# map, so it can never hold ``.`` or ``$``.
CHAT_FILE_ID = re.compile(r"^[0-9a-f]{32}$")
# The most of the person's text a Step can carry.
PERSON_TEXT_LIMIT = 10_000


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
    # The agent's name, for an earlier file's producer label.
    agent_name: str | None = None


class TurnSettlement(_Record):
    """How far the turn's settlement got; each flag is set after its step."""

    final_message_id: str | None = None
    final_stored: bool = False
    answer_written: bool = False
    settled_written: bool = False


QuestionSource = Literal["step", "user_input"]
QuestionKind = Literal["information", "permission", "sign_in", "user_input"]
QuestionStatus = Literal[
    "queued", "shown", "answered", "canceled", "expired", "dropped"
]
# The open statuses of a card; the others are its end.
OPEN_QUESTION_STATUSES = ("queued", "shown")
QuestionCause = Literal["card", "read", "end", "cancel", "expiry", "drop"]


class QuestionRequest(_Record):
    """One request of a card: one item of the question, as the room shows it."""

    request_id: str
    # The question's item; ``None`` for a question with no items and for
    # ``request_user_input``.
    item_id: str | None = None
    prompt: str
    prompt_type: str
    # The choices the card shows, cut to the frame's bounds, and their full
    # values, which the card's answer is matched against.
    choices: list[str] = Field(default_factory=list)
    choice_values: list[str] = Field(default_factory=list)
    answer_kind: str | None = None
    allow_other: bool = False
    required: bool = True


class TurnQuestion(_Record):
    """One card the turn has or had. Written only by the turn's task."""

    interaction_id: str
    source: QuestionSource
    kind: QuestionKind
    step_id: str | None = None
    call_id: str | None = None
    # The assistant message of the batch that opened the card.
    message_id: str | None = None
    status: QuestionStatus
    cause: QuestionCause | None = None
    # What decided the close: the Step's read, or the answer.
    decided_by: str | None = None
    # 1 when shown; one more on each status change after.
    interaction_version: int = Field(default=0, ge=0)
    requests: list[QuestionRequest] = Field(default_factory=list)
    created_at: datetime
    shown_at: datetime | None = None
    # Only for ``request_user_input``.
    expires_at: datetime | None = None
    # The checkpointed answer text per request id, once applied.
    answer: dict[str, str] | None = None

    _utc_times = field_validator("created_at", "shown_at", "expires_at")(
        lambda value: None if value is None else _utc_milliseconds(value)
    )

    @property
    def open(self) -> bool:
        return self.status in OPEN_QUESTION_STATUSES


DecisionKind = Literal["answer", "cancel", "expiry"]


class QuestionDecision(_Record):
    """The decision of a ``request_user_input`` card
    (``chat_question_decisions``); the first insert wins."""

    interaction_id: str
    room_id: str
    turn_id: str
    kind: DecisionKind
    answers: dict[str, str] | None = None
    digest: str | None = None
    created_at: datetime

    _utc_times = field_validator("created_at")(_utc_milliseconds)


class TurnCall(_Record):
    """One agent call of a turn: its Step and what was sent.

    A join (a reply to the parked question of an earlier call) has
    ``join_of``, the parked call's id, the parked call's ``step_id``, no
    ``send_body``; its reply text is its ``task`` argument.
    """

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
    # The refs the model named, artifacts then attachments, in its order.
    file_refs: list[str] = Field(default_factory=list)
    # The Step's ``reply_files`` as the core gave them.
    reply_files: list[dict[str, Any]] = Field(default_factory=list)
    # The one re-copy after a send's ``file_not_found`` was used.
    files_recopied: bool = False
    join_of: str | None = None
    # The call's entry closed while its Step's cancel failed: the turn's end
    # cancels the Step again.
    cancel_pending: bool = False

    _utc_times = field_validator("receipt_at")(
        lambda value: None if value is None else _utc_milliseconds(value)
    )


class TurnFile(_Record):
    """One file a turn offers the model by reference."""

    ref_id: str
    kind: Literal["attachment", "artifact"]
    file_id: str
    name: str = ""
    mime_type: str | None = None
    size_bytes: int = Field(default=0, ge=0)
    content_digest: str = ""
    # The Session that holds a returned file; ``None`` for an attachment.
    session_id: str | None = None
    # The user message of the turn that first offered the file.
    source_message_id: str | None = None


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
    questions: list[TurnQuestion] = Field(default_factory=list)
    memory_user_text: str | None = None
    memory_answer_text: str | None = None
    driver_id: str | None = None
    # The model loop's state; the loop reads and writes only this.
    loop_state: OrchestratorRunState | None = None
    tool_targets: list[ToolTarget] = Field(default_factory=list)
    settlement: TurnSettlement | None = None
    # Set, best effort, when the turn's own task left it open:
    # recovery then closes the turn instead of resuming it.
    left_open_at: datetime | None = None
    # A cancel request, stored before any task is told, and read by every
    # runner before its body. Its one writer is the store's
    # ``request_cancel``; ``replace`` never writes it.
    cancel_requested: CancelCause | None = None
    # The files the turn offers at its start, oldest first: the earlier
    # files, then its attachments (newest last), so a later turn's
    # newest-first selection evicts the oldest. Written once, with the loop
    # state.
    files: list[TurnFile] = Field(default_factory=list)
    # The person's stored message text, cut to a Step's limit, written at
    # turn start so a resumed turn builds the same Step text.
    person_text: str = Field(default="", max_length=PERSON_TEXT_LIMIT)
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


class MemoryCall(_Record):
    """An earlier turn's call, as the history read projects it."""

    tool_name: str
    reply_files: list[dict[str, Any]] = Field(default_factory=list)


class MemoryTarget(_Record):
    """An earlier turn's tool target, as the history read projects it."""

    tool_name: str
    label: str
    agent_name: str | None = None


class TurnMemory(_Record):
    """One earlier turn of the room, as the history read projects it."""

    turn_id: str
    user_message_id: str | None = None
    memory_user_text: str
    memory_answer_text: str | None = None
    room_epoch: int
    session_id: str | None = None
    files: list[TurnFile] = Field(default_factory=list)
    calls: list[MemoryCall] = Field(default_factory=list)
    tool_targets: list[MemoryTarget] = Field(default_factory=list)
    created_at: datetime

    _utc_times = field_validator("created_at")(_utc_milliseconds)


# The fields that a released version stored in a turn and that its models no longer
# have, each as its path from the turn with the stored names; a list on the path
# means each of its items. A field that a release stored gets its path here in the
# change that removes it: a stored turn is refused for any other unknown field.
RETIRED_FIELDS: tuple[tuple[str, ...], ...] = (
    ("loop_state", "denied_rule_id"),
    ("loop_state", "projection_outbox"),
    ("loop_state", "projection_state"),
)


def without_retired_fields(document: dict[str, Any]) -> dict[str, Any]:
    """The stored turn ``document``, or a part of it at its place, with every
    ``RETIRED_FIELDS`` path removed in place."""

    for path in RETIRED_FIELDS:
        _remove(document, path)
    return document


def _remove(value: Any, path: tuple[str, ...]) -> None:
    if isinstance(value, list):
        for item in value:
            _remove(item, path)
    elif isinstance(value, dict):
        name, *rest = path
        if rest:
            _remove(value.get(name), tuple(rest))
        else:
            value.pop(name, None)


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
    # The file map of the current Session: chat file id to the id of its
    # copy in the Session. Emptied when the next Session opens.
    files: dict[str, str] = Field(default_factory=dict)

    _utc_times = field_validator("opened_at")(_utc_milliseconds)

    @field_validator("files")
    @classmethod
    def _chat_file_keys(cls, value: dict[str, str]) -> dict[str, str]:
        if any(not CHAT_FILE_ID.fullmatch(key) for key in value):
            raise ValueError("a file map key is a chat file id")
        return value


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
    "CHAT_FILE_ID",
    "OPEN_TURN_STATUSES",
    "PERSON_TEXT_LIMIT",
    "RETIRED_FIELDS",
    "OPEN_QUESTION_STATUSES",
    "DecisionKind",
    "QuestionCause",
    "QuestionDecision",
    "QuestionKind",
    "QuestionRequest",
    "QuestionSource",
    "QuestionStatus",
    "TurnQuestion",
    "CancelCause",
    "ChatTurn",
    "LinkState",
    "RoomSessionLink",
    "MemoryCall",
    "MemoryTarget",
    "TurnCall",
    "TurnFile",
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
    "without_retired_fields",
]
