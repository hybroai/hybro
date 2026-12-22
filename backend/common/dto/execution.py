from datetime import datetime
from enum import Enum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from common.dto.base import FrozenDTO


class RunState(str, Enum):
    QUEUED = "queued"
    PROCESSING = "processing"
    AWAITING_INPUT = "awaiting_input"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELED = "canceled"


class _StrictAgentScope(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MentionAgentScope(_StrictAgentScope):
    source: Literal["mention"]
    agent_ids: list[str] = Field(min_length=1)


class RoomDefaultAgentScope(_StrictAgentScope):
    source: Literal["room_default"]


class AllAgentsScope(_StrictAgentScope):
    source: Literal["all_agents"]


class SavedGroupAgentScope(_StrictAgentScope):
    source: Literal["saved_group"]
    group_id: str = Field(min_length=1)


AgentScopeInput = Annotated[
    MentionAgentScope | RoomDefaultAgentScope | AllAgentsScope | SavedGroupAgentScope,
    Field(discriminator="source"),
]


class ExecutionRequest(FrozenDTO):
    conversation_id: str
    sender_id: str
    sender_name: str | None = None
    message: dict[str, JsonValue] | None = None
    message_text: str | None = None
    attachments: list[dict[str, JsonValue]] | None = None
    inline_file_ids: list[str] | None = None
    parent_message_id: str | None = None
    client_request_id: str | None = None
    mode: Literal["direct", "supervisor", "passthrough"] = "direct"
    agent_scope: AgentScopeInput = Field(
        default_factory=lambda: RoomDefaultAgentScope(source="room_default")
    )
    # The skill of the mentioned agent a passthrough Step calls; None calls the
    # first skill. Part of the request fingerprint only when set.
    skill_id: str | None = None
    # Active seconds a passthrough Step asks for; the Run takes it when below
    # its profile's deadline. Only a session send sets it. Part of the request
    # fingerprint only when set.
    time_limit_seconds: int | None = None


class ExecutionAck(FrozenDTO):
    conversation_id: str | None = None
    message_id: str | None = None
    dispatch_root_message_id: str | None = None
    user_id: str | None = None
    user_name: str | None = None
    message: dict[str, JsonValue] | None = None
    message_list: list[dict[str, JsonValue]] | None = None
    scope_resolution_error: dict[str, JsonValue] | None = None
    preflight_outcome: Literal["ready", "completed", "failed", "canceled"] | None = None
    preflight_details: dict[str, JsonValue] | str | None = None
    success: bool = True
    error: str | None = None
    status_code: int = 200
    should_start_orchestration: bool = True


# Why the owner's side canceled a Run: the owner asked (Stop, or a rejected
# question), or the owner closed the session.
OwnerCancelCause = Literal["user_requested", "room_closed"]


class CancellationAck(FrozenDTO):
    status: str
    cancellation_applied: bool
    reconciled: bool


class RunInfo(FrozenDTO):
    run_id: str
    conversation_id: str
    state: RunState | str
    trigger_message_id: str | None = None
    agent_id: str | None = None
    parent_run_id: str | None = None
    seq: int = 0
    error_code: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    error: str | None = None


__all__ = [
    "AgentScopeInput",
    "OwnerCancelCause",
    "AllAgentsScope",
    "ExecutionAck",
    "ExecutionRequest",
    "MentionAgentScope",
    "RoomDefaultAgentScope",
    "RunInfo",
    "RunState",
    "SavedGroupAgentScope",
]
