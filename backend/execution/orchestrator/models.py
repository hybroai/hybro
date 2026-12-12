"""Provider-neutral and durable orchestrator contracts."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from common.dto.base import stored_conversation_id
from common.dto.hitl import ClientQuestionKind

from .persistence import TERMINAL_RUN_STATUSES


class ContractModel(BaseModel):
    """Strict base for persisted orchestrator contracts.

    ``serialize_by_alias`` keeps stored keys such as ``room_id`` (see
    ``stored_conversation_id``) in every dump, including digest inputs.
    """

    model_config = ConfigDict(extra="forbid", serialize_by_alias=True)


class ResolvedModelSnapshot(ContractModel):
    route: str
    provider: Literal["openai", "deepseek"]
    model_id: str
    api: Literal["chat_completions", "responses"]
    supports_native_tools: bool
    supports_provider_strict_schema: bool
    supports_local_structured_action: bool
    structured_action_validation: Literal["provider_strict", "local", "unsupported"]
    tool_strategy: Literal["native", "structured_action"]
    context_window: int = Field(gt=0)
    max_output_tokens: int = Field(gt=0)
    temperature: float | None
    provider_timeout_seconds: float = Field(gt=0)
    max_provider_retries: int = Field(ge=0)
    supported_thinking_levels: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _selected_strategy_is_supported(self) -> ResolvedModelSnapshot:
        if self.tool_strategy == "native" and not self.supports_native_tools:
            raise ValueError("native tool strategy requires native tool capability")
        if self.tool_strategy == "structured_action":
            if self.structured_action_validation == "unsupported":
                raise ValueError(
                    "structured-action strategy requires a validation capability"
                )
            if (
                self.structured_action_validation == "provider_strict"
                and not self.supports_provider_strict_schema
            ):
                raise ValueError(
                    "provider-strict strategy requires provider strict schema capability"
                )
            if (
                self.structured_action_validation == "local"
                and not self.supports_local_structured_action
            ):
                raise ValueError(
                    "local structured-action strategy requires local validation capability"
                )
        elif self.structured_action_validation != "unsupported":
            raise ValueError("native tool strategy cannot select structured validation")
        return self


class PromptSnapshot(ContractModel):
    prompt_id: str
    version: str
    content_digest: str
    rendered_system_prompt: str


class OrchestratorProfile(ContractModel):
    profile_id: Literal["fast", "ultimate", "passthrough"]
    # A passthrough Run performs no model turn and needs neither.
    model: ResolvedModelSnapshot | None = None
    prompt: PromptSnapshot | None = None
    thinking_level: str | None = None

    max_model_turns: int = Field(ge=0)
    grace_model_turns: int = Field(ge=0)
    max_agent_calls: int = Field(gt=0)
    max_parallel_calls: int = Field(gt=0)
    max_transport_retries_per_call: int = Field(ge=0)
    max_provider_retries_total: int = Field(default=4, ge=0)
    max_input_tokens_total: int | None = Field(default=None, gt=0)
    max_output_tokens_total: int | None = Field(default=None, gt=0)
    max_compactions: int = Field(ge=0)
    deadline_seconds: float = Field(gt=0)

    initial_routing: Literal["explicit_agent_first", "model_select"]
    tool_execution: Literal["sequential", "parallel"]
    finalization: Literal["pass_through", "light", "synthesize"]

    @model_validator(mode="after")
    def _parallelism_fits_call_budget(self) -> OrchestratorProfile:
        if self.max_parallel_calls > self.max_agent_calls:
            raise ValueError("max_parallel_calls cannot exceed max_agent_calls")
        if self.profile_id != "passthrough" and (
            self.model is None or self.prompt is None
        ):
            raise ValueError("model profiles require a model route and prompt")
        if self.thinking_level is not None and (
            self.model is None
            or self.thinking_level not in self.model.supported_thinking_levels
        ):
            raise ValueError("thinking_level is unsupported by the frozen model route")
        return self


class TextPart(ContractModel):
    kind: Literal["text"] = "text"
    text: str


class DataPart(ContractModel):
    kind: Literal["data"] = "data"
    data: dict[str, object] | list[object]
    mime_type: str = "application/json"
    metadata: dict[str, object] | None = None


class ArtifactRefPart(ContractModel):
    kind: Literal["artifact_ref"] = "artifact_ref"
    artifact_ref: str
    mime_type: str | None = None


ContentPart = Annotated[
    TextPart | DataPart | ArtifactRefPart, Field(discriminator="kind")
]


class UsageRecord(ContractModel):
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cache_read_tokens: int = Field(default=0, ge=0)
    cache_write_tokens: int = Field(default=0, ge=0)


class ToolDefinition(ContractModel):
    name: str
    label: str
    description: str
    input_schema: dict[str, object]
    execution_mode: Literal["sequential", "parallel"]
    side_effect_level: Literal["read", "write", "external"]


class ToolCall(ContractModel):
    call_id: str
    tool_name: str
    arguments: dict[str, object]


TOOL_RESULT_STATUSES = frozenset(
    {"completed", "failed", "canceled", "rejected", "expired"}
)
ToolResultStatus = Literal["completed", "failed", "canceled", "rejected", "expired"]


def _omitted_when_none(value: object) -> bool:
    return value is None


def agent_error_field() -> Any:
    """An optional field left out of the dump when empty.

    The agent's own error code and message: a stored record without them
    dumps exactly as before they existed, so its digest does not change.
    """
    return Field(default=None, exclude_if=_omitted_when_none)


class ToolResult(ContractModel):
    call_id: str
    tool_name: str
    status: ToolResultStatus
    content: list[ContentPart]
    artifact_refs: list[str]
    # Hybro's own code and message; never an agent's.
    error_code: str | None = None
    error_message: str | None = None
    # The agent's own code and message, read from its status metadata, the
    # message already sanitized and bounded by the adapter.
    agent_error_code: str | None = agent_error_field()
    agent_error_message: str | None = agent_error_field()


class ToolBindingRef(ContractModel):
    binding_id: str
    binding_digest: str


class ResolvedTool(ContractModel):
    definition: ToolDefinition
    binding: ToolBindingRef


class ToolInvocation(ContractModel):
    invocation_id: str
    run_id: str
    expected_run_version: int = Field(ge=0)
    assistant_message_id: str
    source_index: int = Field(ge=0)
    causation_id: str
    idempotency_key: str
    tool: ResolvedTool
    arguments: dict[str, object]
    deadline_at: datetime


class ToolAcceptance(ContractModel):
    acceptance_id: str
    invocation_id: str
    idempotency_key: str
    accepted_at: datetime


ToolSuspensionStatus = Literal["waiting_external", "input_required", "auth_required"]


class ToolInteractionQuestion(ContractModel):
    """Typed question inventory carried in the private model transcript."""

    question_id: str
    interaction_kind: str = "questionnaire"
    prompt: str
    answer_kind: str
    required: bool = True
    choices: list[str] | None = None


class ToolInteractionAnswer(ContractModel):
    question_id: str
    answer: str


class ToolInteractionAnswers(ContractModel):
    """The user's answers to one Agent interaction, shown only to the model."""

    interaction_id: str
    answers: list[ToolInteractionAnswer] = Field(default_factory=list)


class ToolSuspension(ContractModel):
    invocation_id: str
    status: ToolSuspensionStatus
    observation_cursor: str | None = None
    # Model-reply continuation discriminator. ``accepted`` means the Agent
    # acknowledged the reply and is still working (the response observation
    # arrives later via the parent call's inbox/poll path and must NOT be
    # re-sent). ``transport_uncertain`` means delivery may not have reached the
    # Agent and the idempotent command is safe to re-dispatch. ``None`` for
    # non-model-reply suspensions.
    delivery_state: Literal["accepted", "transport_uncertain"] | None = None
    # Interaction parking metadata carried by input_required/auth_required
    # suspensions so the kernel can present a tool_interaction message and
    # route model-driven replies without reading the runtime ledger.
    call_record_id: str | None = None
    interaction_id: str | None = None
    interaction_fingerprint: str | None = None
    questions: list[ToolInteractionQuestion] = Field(default_factory=list)
    # Set only when the observation carries a client reply's cursor: the
    # round of the question the Agent asks in answer to that reply.
    reply_round: int | None = Field(default=None, ge=1)


ToolExecutionOutcome = ToolResult | ToolSuspension


class HeldCallAnswer(ContractModel):
    """The owner's answer to a check rule's question about one held call.

    Only the container's answer port builds it, so an Agent cannot produce
    one: it is an observation outcome, never an ``execute`` result.
    """

    kind: Literal["held_call_answer"] = "held_call_answer"
    invocation_id: str
    approved: bool


class ClientQuestionAction(ContractModel):
    """A client's action on a question its Session holds for it.

    Only Execution builds it; it is an observation outcome, never an
    ``execute`` result. ``interaction_revision`` is part of the action's
    durable identity: a pass on and the answer's own pass on of one question
    share it.
    """

    kind: Literal["client_question_action"] = "client_question_action"
    interaction_id: str
    interaction_revision: int = Field(ge=1)


class ToolObservation(ContractModel):
    observation_id: str
    invocation_id: str
    outcome: ToolExecutionOutcome | HeldCallAnswer | ClientQuestionAction
    observed_at: datetime
    # The user's answers to the interaction this call was last resumed with.
    interaction_answers: ToolInteractionAnswers | None = None


class RuleHold(ContractModel):
    """A check rule answered "ask": the call waits for the owner's answer.

    ``asked`` until the owner answers; ``approved`` sends the call on to
    acceptance without the rule check, ``refused`` ends it unsent.
    """

    rule_id: str | None = None
    state: Literal["asked", "approved", "refused"]


ToolBatchEntryState = Literal[
    "pending",
    "invalid",
    "acceptance_failed",
    "skipped",
    "accepted",
    "executing",
    "waiting_external",
    "input_required",
    "auth_required",
    "terminal",
]


class ToolBatchEntry(ContractModel):
    call_id: str
    # Durable public binding allocated only after ledger acceptance. It is the
    # sole identity used by canonical Tool rows and Agent Cards.
    opaque_public_call_id: str | None = None
    assistant_message_id: str
    source_index: int = Field(ge=0)
    tool_name: str
    state: ToolBatchEntryState = "pending"
    invocation: ToolInvocation | None = None
    acceptance: ToolAcceptance | None = None
    buffered_terminal_result: ToolResult | None = None
    public_update_index: int = Field(default=0, ge=0)
    public_terminal_emitted: bool = False
    processed_observation_ids: list[str] = Field(default_factory=list)
    # Model-first HITL: an input_required/auth_required entry whose interaction
    # has been surfaced to the model (tool_interaction transcript message) is
    # ``presented`` and must no longer be re-suspended/re-dispatched.
    presented: bool = False
    # Per-entry flush marker so a mixed batch can write terminal results
    # immediately without a second ToolResultMessage at final flush.
    result_flushed: bool = False
    # Runtime call identity of a parked interaction (join routing / closeout).
    suspended_call_record_id: str | None = None
    # This call's Agent-call budget unit is stored, in the same checkpoint as
    # this mark. A restart before the call is decided goes on to acceptance
    # instead of reserving, and failing, a second unit.
    budget_reserved: bool = False
    # A check rule refused this call at acceptance. Only that refusal sets it;
    # the ``agent_call_denied`` error code alone is no proof, because a remote
    # Agent's own error code is copied into accepted, joined and surface
    # entries' results.
    denied_by_rule: bool = False
    # A check rule asked the owner about this call before acceptance. Every
    # decision about a held call reads this flag, never an error code.
    rule_hold: RuleHold | None = None
    # This call waits ``pending`` and unasked because another owner Question
    # of the batch was open: a check rule asked about it, or it is a valid
    # ``request_user_input`` call. It is a new call: the next pass sends it to
    # the rule again, never as a reply to an Agent, and an ask_user call is
    # not refused for an Agent question presented while it waited.
    rule_deferred: bool = False
    # Parent call a ``surface_agent_questions`` entry forwards to the user.
    # Closed by ``observe_tool`` when that parent resolves, because the user's
    # answer flows through the parent continuation, not the surface entry.
    surface_for_call_record_id: str | None = None
    # Private interaction metadata for model-first presentation. The
    # presentation id is platform-owned and only appears in model context/tool
    # schemas; public lifecycle projections continue to use opaque call ids.
    presentation_id: str | None = None
    interaction_id: str | None = None
    interaction_fingerprint: str | None = None
    interaction_questions: list[ToolInteractionQuestion] = Field(default_factory=list)
    # User answers per interaction round, written to the model transcript.
    interaction_answers: list[ToolInteractionAnswers] = Field(default_factory=list)
    # The interaction this entry holds for its Session's client, while it waits
    # there. Keyed by interaction: reset with ``presented`` on a new round, so a
    # new question is not held until the kernel holds it.
    held_interaction_id: str | None = None
    # The round of the question this entry holds: the number of client
    # replies on its call when the Agent asked it. Round 0 is every question
    # before the first reply.
    client_question_round: int = Field(default=0, ge=0)
    # On a ``surface_agent_questions`` entry: the round its presentation was
    # shown to the owner in, written only after a successful publish. None
    # when the publication was refused, or for a Run stored before it existed.
    surfaced_round: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _entry_state_is_consistent(self) -> ToolBatchEntry:
        if len(self.processed_observation_ids) != len(
            set(self.processed_observation_ids)
        ):
            raise ValueError("processed observation IDs must be unique")
        if self.state == "terminal" and self.buffered_terminal_result is None:
            raise ValueError("terminal tool entry requires buffered result")
        if self.acceptance is not None and self.invocation is None:
            raise ValueError("tool acceptance requires an invocation")
        if self.public_terminal_emitted and self.state != "terminal":
            raise ValueError("public Tool terminal requires terminal durable state")
        return self


class ToolCallBatch(ContractModel):
    assistant_message_id: str
    entries: list[ToolBatchEntry]
    results_flushed: bool = False
    # Canonical turn ownership. Batches created within the same active internal
    # turn share this id so cross-batch turn_end can gather the ordered tool id
    # union and defer closing until every entry is terminal.
    internal_turn_id: str | None = None

    @model_validator(mode="after")
    def _call_ids_are_unique(self) -> ToolCallBatch:
        call_ids = [entry.call_id for entry in self.entries]
        if len(call_ids) != len(set(call_ids)):
            raise ValueError("tool batch call IDs must be unique")
        if any(
            entry.assistant_message_id != self.assistant_message_id
            for entry in self.entries
        ):
            raise ValueError("tool batch entries must belong to the assistant message")
        return self


class UserMessage(ContractModel):
    kind: Literal["user"] = "user"
    message_id: str
    content: list[ContentPart]
    created_at: datetime


FinishReason = Literal[
    "stop", "tool_calls", "length", "content_filter", "error", "aborted"
]


class AssistantMessage(ContractModel):
    kind: Literal["assistant"] = "assistant"
    message_id: str
    content: list[ContentPart]
    tool_calls: list[ToolCall]
    finish_reason: FinishReason
    usage: UsageRecord | None
    created_at: datetime


class ToolResultMessage(ContractModel):
    kind: Literal["tool_result"] = "tool_result"
    message_id: str
    call_id: str
    tool_name: str
    status: ToolResultStatus
    content: list[ContentPart]
    artifact_refs: list[str]
    is_error: bool
    error_code: str | None = None
    error_message: str | None = None
    agent_error_code: str | None = agent_error_field()
    agent_error_message: str | None = agent_error_field()
    interaction_answers: list[ToolInteractionAnswers] = Field(default_factory=list)
    created_at: datetime


class ToolInteractionMessage(ContractModel):
    """Model-visible agent input request presented before the call resolves.

    Distinct from ``ToolResultMessage``: the call's real ToolResultMessage is
    still written exactly once when the call terminalizes, while this message
    lets the model continue reasoning without marking the batch flushed.
    """

    kind: Literal["tool_interaction"] = "tool_interaction"
    message_id: str
    call_id: str
    tool_name: str
    presentation_id: str | None = None
    interaction_id: str
    interaction_fingerprint: str
    questions: list[ToolInteractionQuestion] = Field(default_factory=list)
    artifact_refs: list[str] = Field(default_factory=list)
    agent_label: str | None = None
    # Answers to this call's earlier rounds, so a follow-up round keeps them.
    interaction_answers: list[ToolInteractionAnswers] = Field(default_factory=list)
    created_at: datetime


class SessionNotice(ContractModel):
    kind: Literal["session_notice"] = "session_notice"
    notice_id: str
    code: str
    content: str
    related_call_id: str | None = None
    created_at: datetime


AgentMessage = Annotated[
    UserMessage
    | AssistantMessage
    | ToolResultMessage
    | ToolInteractionMessage
    | SessionNotice,
    Field(discriminator="kind"),
]


class ModelTextPart(ContractModel):
    kind: Literal["text"] = "text"
    text: str


class ModelToolCallPart(ContractModel):
    kind: Literal["tool_call"] = "tool_call"
    call_id: str
    tool_name: str
    arguments: dict[str, object]


class ModelToolResultPart(ContractModel):
    kind: Literal["tool_result"] = "tool_result"
    call_id: str
    tool_name: str
    content: list[ModelTextPart]
    is_error: bool


ModelContentPart = Annotated[
    ModelTextPart | ModelToolCallPart | ModelToolResultPart,
    Field(discriminator="kind"),
]


class ModelMessage(ContractModel):
    role: Literal["user", "assistant", "tool"]
    content: list[ModelContentPart]


class ModelTurnRequest(ContractModel):
    turn_id: str
    model: ResolvedModelSnapshot
    system_prompt: str
    messages: list[ModelMessage]
    tools: list[ToolDefinition]
    tool_choice: Literal["auto", "none", "required"] = "auto"
    purpose: Literal["agent_turn", "compaction"] = "agent_turn"
    thinking_level: str | None = None
    remaining_provider_retries: int = Field(default=0, ge=0)
    absolute_deadline_at: datetime | None = None


class CompactionResult(ContractModel):
    summary: str
    provider_attempts: int = Field(default=0, ge=0)
    usage: UsageRecord | None = None


class ModelStreamEvent(ContractModel):
    kind: Literal[
        "attempt_started",
        "retry_scheduled",
        "attempt_failed",
        "text_delta",
        "reasoning_delta",
        "tool_call_start",
        "tool_call_arguments_delta",
        "tool_call_end",
        "usage",
        "finish",
        "error",
    ]
    attempt: int | None = Field(default=None, ge=1)
    provider_request_id: str | None = None
    error_class: (
        Literal[
            "authentication",
            "rate_limit",
            "timeout",
            "network",
            "provider_5xx",
            "context_overflow",
            "invalid_request",
            "content_filter",
            "aborted",
            "unknown",
        ]
        | None
    ) = None
    retryable: bool | None = None
    retry_delay_ms: int | None = Field(default=None, ge=0)
    error_code: str | None = None
    error_message: str | None = None
    call_id: str | None = None
    tool_name: str | None = None
    delta: str | None = None
    usage: UsageRecord | None = None
    finish_reason: str | None = None

    @model_validator(mode="after")
    def _retry_events_have_durable_accounting_metadata(self) -> ModelStreamEvent:
        if self.kind == "attempt_started" and self.attempt is None:
            raise ValueError("attempt_started requires an attempt number")
        if self.kind in {"attempt_failed", "retry_scheduled"}:
            missing = [
                name
                for name, value in (
                    ("attempt", self.attempt),
                    ("error_class", self.error_class),
                    ("retryable", self.retryable),
                )
                if value is None
            ]
            if missing:
                raise ValueError(f"{self.kind} requires " + ", ".join(missing))
        if self.kind == "retry_scheduled" and self.retryable is not True:
            raise ValueError("retry_scheduled requires retryable=true")
        if self.kind == "error" and self.error_class is None:
            raise ValueError("error requires error_class")
        return self


_HISTORICAL_TASK_LABEL = re.compile(
    r"\A(?:\s*\[historical plan, not evidence[^\]\n]*\][ \t]*(?:\n|\Z))+"
)


class AgentToolInput(ContractModel):
    """Platform-owned arguments for one privately bound Agent tool."""

    task: str = Field(min_length=1, max_length=20_000)
    context_refs: list[str] = Field(default_factory=list)
    artifact_refs: list[str] = Field(default_factory=list)
    attachment_refs: list[str] = Field(default_factory=list)

    @field_validator("task")
    @classmethod
    def _strip_copied_history_label(cls, value: str) -> str:
        # The transcript labels earlier calls' tasks as historical plans; a
        # model that copies such a task must not forward the label to an Agent.
        stripped = _HISTORICAL_TASK_LABEL.sub("", value)
        if not stripped.strip():
            raise ValueError("task is empty after removing the history label")
        return stripped


class PreparedResourceRef(ContractModel):
    ref_id: str
    kind: Literal["context", "artifact", "attachment"]
    source_message_id: str
    mime_type: str | None = None
    size_bytes: int = Field(default=0, ge=0)
    content_digest: str


class RunResourceManifestSnapshot(ContractModel):
    schema_version: Literal[1] = 1
    manifest_id: str
    refs: list[PreparedResourceRef] = Field(default_factory=list)
    content_digest: str


class FrozenToolCatalogEntry(ContractModel):
    definition: ToolDefinition
    binding: ToolBindingRef
    # Denormalized input contract so the synchronous catalog can rebuild the
    # per-turn ref enum without hitting the binding store.
    input_modes: list[str] = Field(default_factory=list)
    # Base Agent Card name (skill-qualified labels stay in ``definition.label``).
    # Optional for catalogs frozen before this field existed.
    agent_display_name: str | None = None


class FrozenToolCatalogSnapshot(ContractModel):
    schema_version: Literal[1] = 1
    catalog_id: str
    entries: list[FrozenToolCatalogEntry]
    created_at: datetime

    @model_validator(mode="after")
    def _tool_names_and_bindings_are_unique(self) -> FrozenToolCatalogSnapshot:
        names = [entry.definition.name for entry in self.entries]
        bindings = [entry.binding.binding_id for entry in self.entries]
        if len(names) != len(set(names)):
            raise ValueError("frozen tool names must be unique")
        if len(bindings) != len(set(bindings)):
            raise ValueError("frozen tool binding IDs must be unique")
        return self


class RunRequestSnapshot(ContractModel):
    request_fingerprint: str
    room_epoch: int = Field(ge=1)
    requesting_subject_id: str = Field(min_length=1, max_length=256)
    user_message_id: str
    quoted_message_id: str | None = None
    attachment_refs: list[str] = Field(default_factory=list)
    # The kinds this Run holds for its Session's client. The Session reads the
    # Run's copy, never a recomputed set; a Run stored before this field loads
    # with none.
    client_question_kinds: list[ClientQuestionKind] = Field(default_factory=list)
    # The skill a passthrough Step names, chosen from the frozen catalog at
    # dispatch. Left out of the dump when None, so a Run without one stores
    # as before; a Run stored before this field loads with None.
    skill_id: str | None = Field(default=None, exclude_if=_omitted_when_none)


class RecoveryClaim(ContractModel):
    kind: Literal["execution", "cancellation"] = "execution"
    owner_id: str | None = None
    lease_expires_at: datetime | None = None
    next_attempt_at: datetime | None = None
    # Consecutive KernelConflict count; non-invariant adapter failures reset it.
    failure_count: int = Field(default=0, ge=0)
    quarantined_at: datetime | None = None
    quarantine_reason: Literal["terminal_invariant_conflict"] | None = None

    @model_validator(mode="after")
    def _quarantine_fields_are_paired(self) -> RecoveryClaim:
        if (self.quarantined_at is None) != (self.quarantine_reason is None):
            raise ValueError("recovery quarantine timestamp and reason must be paired")
        if self.quarantined_at is not None and self.owner_id is not None:
            raise ValueError("quarantined recovery cannot retain an owner")
        return self


ProjectionIntentStatus = Literal["pending", "claimed", "completed", "blocked"]


class ProjectionIntent(ContractModel):
    intent_id: str
    kind: str
    target: str
    dedupe_key: str
    required: bool
    event_id: str
    event_sequence: int = Field(gt=0)
    causation_id: str
    payload: dict[str, object]
    status: ProjectionIntentStatus
    blocked_reason: str | None = None
    claim_owner: str | None = None
    claim_expires_at: datetime | None = None
    attempt_count: int = Field(default=0, ge=0)
    next_attempt_at: datetime | None = None


class BudgetState(ContractModel):
    model_turns_used: int = Field(default=0, ge=0)
    grace_turns_used: int = Field(default=0, ge=0)
    agent_calls_used: int = Field(default=0, ge=0)
    parallel_calls_active: int = Field(default=0, ge=0)
    provider_retries_used: int = Field(default=0, ge=0)
    provider_attempt_keys: list[str] = Field(default_factory=list)
    usage_by_attempt: dict[str, UsageRecord] = Field(default_factory=dict)
    transport_retries_used: int = Field(default=0, ge=0)
    compactions_used: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    deadline_at: datetime
    # Set while the Run is suspended; the deadline clock is stopped meanwhile.
    suspended_at: datetime | None = None
    wrap_up_requested: bool = False

    @model_validator(mode="after")
    def _attempt_inventory_is_unique(self) -> BudgetState:
        if len(self.provider_attempt_keys) != len(set(self.provider_attempt_keys)):
            raise ValueError("provider attempt keys must be unique")
        if not set(self.usage_by_attempt).issubset(self.provider_attempt_keys):
            raise ValueError("usage ledger keys must identify recorded attempts")
        return self


class AuthorizationBasis(ContractModel):
    kind: Literal[
        "room_member",
        "saved_group_member",
        "explicit_selection",
        "mention",
        "all_active_agents",
    ]
    conversation_id: str | None = stored_conversation_id(None)
    group_id: str | None = None
    selected_by_user_id: str | None = None
    checked_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class CandidateAgentSnapshot(ContractModel):
    agent_id: str
    name: str | None = None
    role: str | None = None
    capability_summary: str = ""
    status: str | None = None
    source: str | None = None
    capabilities: list[str] = Field(default_factory=list)
    input_modes: list[str] = Field(default_factory=lambda: ["text"])
    output_modes: list[str] = Field(default_factory=list)
    supports_file_upload: bool = False
    success_rate: float | None = None


class CandidateScopeSnapshot(ContractModel):
    snapshot_id: str
    revision: int = Field(default=1, ge=1)
    source: str
    conversation_id: str = stored_conversation_id()
    group_id: str | None = None
    agent_ids: list[str]
    agents: list[CandidateAgentSnapshot] = Field(default_factory=list)
    room_membership_version: str | None = None
    group_version: str | None = None
    resolved_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    authorization_basis: AuthorizationBasis


CancellationCause = Literal[
    "user_requested", "room_closed", "shutdown", "policy", "owner_refused"
]


class PendingTermination(ContractModel):
    """A decision to end the Run, stored before its turn is closed.

    The close publishes the turn's error or abort first; a restart before the
    terminal status is stored finishes this decision instead of resuming.
    """

    status: Literal["failed", "canceled", "budget_exhausted"]
    reason: str
    cancellation_cause: CancellationCause | None = None


RunStatus = Literal[
    "queued",
    "running",
    "waiting_external",
    "awaiting_user",
    "canceling",
    "finalizing",
    "completed",
    "failed",
    "canceled",
    "budget_exhausted",
]


class OrchestratorRunState(ContractModel):
    # Only canonical schema-6 Runs exist; scripts/delete_legacy_orchestrator_runs.py
    # removed the v5 and legacy-family documents.
    schema_version: Literal[6] = 6
    lifecycle_family: Literal["canonical"] = "canonical"
    run_id: str
    # Explicit persisted execution-engine ownership, fixed at Run creation and
    # never re-evaluated afterwards (production cutover invariant). Runs owned by
    # the legacy executor are identified by their absence from this store, so
    # this schema only ever persists the "orchestrator" generation today; the
    # discriminator exists so future runtime generations can be routed the same
    # way without guessing from store identity.
    runtime_generation: Literal["orchestrator"] = "orchestrator"
    session_id: str
    conversation_id: str = stored_conversation_id()
    client_request_id: str | None
    request: RunRequestSnapshot
    profile: OrchestratorProfile
    candidate_scope: CandidateScopeSnapshot
    status: RunStatus
    transcript: list[AgentMessage]
    background_context: list[ModelMessage] = Field(default_factory=list)
    tool_catalog: FrozenToolCatalogSnapshot | None = None
    resource_manifest: RunResourceManifestSnapshot | None = None
    tool_batches: list[ToolCallBatch] = Field(default_factory=list)
    artifact_refs: list[str]
    budget: BudgetState
    compaction_summary: str | None = None
    compaction_baseline_tokens: int | None = Field(default=None, ge=0)
    active_internal_turn_id: str | None = None
    active_assistant_message_id: str | None = None
    active_attempt: int | None = Field(default=None, ge=1)
    consecutive_model_joins: int = Field(default=0, ge=0)
    greatest_public_text_offset: int = Field(default=0, ge=0)
    active_public_text: str = Field(default="", max_length=32_000)
    proposed_final_message_id: str | None
    terminal_reason: str | None
    cancellation_command_id: str | None = None
    cancellation_requested_at: datetime | None = None
    cancellation_cause: CancellationCause | None = None
    # The check rule that last refused a new Agent call in this Run. A
    # passthrough Run settles with it as the reason it was denied.
    denied_rule_id: str | None = None
    pending_termination: PendingTermination | None = None
    projection_state: Literal["pending", "settled", "blocked"]
    recovery_claim: RecoveryClaim
    projection_outbox: list[ProjectionIntent]
    processed_command_ids: list[str]
    state_version: int = Field(ge=0)
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def _aggregate_identity_and_uniqueness(  # noqa: C901
        self,
    ) -> OrchestratorRunState:
        batch_message_ids = [batch.assistant_message_id for batch in self.tool_batches]
        if len(batch_message_ids) != len(set(batch_message_ids)):
            raise ValueError("tool batch assistant message IDs must be unique")
        batch_call_ids = [
            entry.call_id for batch in self.tool_batches for entry in batch.entries
        ]
        inventories = (
            ("tool batch call IDs", batch_call_ids),
            ("artifact refs", self.artifact_refs),
            ("processed command IDs", self.processed_command_ids),
            (
                "projection intent IDs",
                [item.intent_id for item in self.projection_outbox],
            ),
        )
        for label, values in inventories:
            if len(values) != len(set(values)):
                raise ValueError(f"{label} must be unique")
        public_call_ids = [
            entry.opaque_public_call_id
            for batch in self.tool_batches
            for entry in batch.entries
            if entry.opaque_public_call_id is not None
        ]
        if len(public_call_ids) != len(set(public_call_ids)):
            raise ValueError("opaque public call IDs must be unique")
        cancellation_metadata = (
            self.cancellation_command_id,
            self.cancellation_requested_at,
            self.cancellation_cause,
        )
        if self.status == "canceling":
            if any(value is None for value in cancellation_metadata):
                raise ValueError(
                    "canceling Runs require complete cancellation metadata"
                )
            if self.recovery_claim.kind != "cancellation":
                raise ValueError("canceling Runs require cancellation recovery")
        elif self.status == "canceled":
            if self.cancellation_cause is None:
                raise ValueError("canceled canonical Runs require a cancellation cause")
            if (self.cancellation_command_id is None) != (
                self.cancellation_requested_at is None
            ):
                raise ValueError("canceled Run command metadata must be paired")
        elif any(value is not None for value in cancellation_metadata):
            raise ValueError(
                "cancellation metadata is valid only for canceling or canceled Runs"
            )
        for batch in self.tool_batches:
            for entry in batch.entries:
                if entry.acceptance is not None and not entry.opaque_public_call_id:
                    raise ValueError(
                        "accepted canonical tool entries require a public call ID"
                    )
        if self.greatest_public_text_offset != len(self.active_public_text):
            raise ValueError(
                "canonical public offset must match active text checkpoint"
            )
        if self.status in TERMINAL_RUN_STATUSES:
            if any(
                (
                    self.active_internal_turn_id,
                    self.active_assistant_message_id,
                    self.active_attempt,
                    self.active_public_text,
                )
            ):
                raise ValueError(
                    "terminal canonical Runs cannot retain active lifecycle state"
                )
            if any(
                entry.state != "terminal"
                for batch in self.tool_batches
                for entry in batch.entries
            ):
                raise ValueError(
                    "terminal canonical Runs cannot retain open declared Tools"
                )
            if any(not batch.results_flushed for batch in self.tool_batches):
                raise ValueError(
                    "terminal canonical Runs require every Tool batch flushed"
                )
        return self


class StoredStepResult(ContractModel):
    """What a settled passthrough Run returned, as the Run store projects it.

    The ``result_*`` fields and the error fields are the first batch's first
    entry's buffered result (the passthrough dispatch). Neither the agent's
    answer (``content``) nor Hybro's ``error_message`` is projected.
    """

    run_id: str
    status: RunStatus
    terminal_reason: str | None = None
    result_status: ToolResultStatus | None = None
    artifact_refs: list[str] = Field(default_factory=list)
    error_code: str | None = None
    agent_error_code: str | None = None
    agent_error_message: str | None = None


EVENT_TYPES = frozenset(
    {
        "run_started",
        "turn_started",
        "message_started",
        "message_updated",
        "message_completed",
        "tool_call_accepted",
        "tool_call_updated",
        "tool_call_completed",
        "turn_completed",
        "run_waiting_external",
        "run_awaiting_user",
        "run_finalizing",
        "run_completed",
        "run_failed",
        "run_canceled",
        "run_budget_exhausted",
    }
)
EventType = Literal[
    "run_started",
    "turn_started",
    "message_started",
    "message_updated",
    "message_completed",
    "tool_call_accepted",
    "tool_call_updated",
    "tool_call_completed",
    "turn_completed",
    "run_waiting_external",
    "run_awaiting_user",
    "run_finalizing",
    "run_completed",
    "run_failed",
    "run_canceled",
    "run_budget_exhausted",
]


class OrchestratorEvent(ContractModel):
    schema_version: Literal[2] = 2
    event_id: str
    event_type: EventType
    session_id: str
    run_id: str
    conversation_id: str = stored_conversation_id()
    room_epoch: int = Field(ge=1)
    sequence: int = Field(gt=0)
    state_version: int = Field(ge=0)
    causation_id: str
    correlation_id: str | None = None
    payload: dict[str, object]
    created_at: datetime
