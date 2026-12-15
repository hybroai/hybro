"""Narrow injected ports for the orchestrator contracts."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

from .models import (
    CancellationCause,
    OrchestratorRunState,
    ProjectionIntent,
    ResolvedTool,
    StoredStepResult,
    ToolAcceptance,
    ToolDefinition,
    ToolExecutionOutcome,
    ToolInvocation,
    ToolResult,
)
from .persistence import OpenModelLoopRun

StoreOutcome = Literal["accepted", "replayed", "conflict", "error"]


class InvalidParkedInteractionTarget(RuntimeError):
    """Publication was rejected without accepting a public interaction."""


@dataclass(frozen=True, slots=True)
class PendingCallInteraction:
    """The interaction a parked Agent call waits on, and its revision."""

    interaction_id: str
    revision: int


@dataclass(frozen=True, slots=True)
class ParkedInteractionCloseout:
    """Durable exact-child winner returned by parked closeout."""

    result: ToolResult
    local_cancellation_won: bool


class RunStoreResult(Protocol):
    @property
    def outcome(self) -> StoreOutcome: ...

    @property
    def run(self) -> OrchestratorRunState | None: ...


class CancellationSignal(Protocol):
    @property
    def cancelled(self) -> bool: ...

    async def wait(self) -> None: ...


class ToolCatalog(Protocol):
    def list_tools(self, run: OrchestratorRunState) -> list[ToolDefinition]: ...

    def resolve(self, run: OrchestratorRunState, tool_name: str) -> ResolvedTool: ...


class AgentCallDenied(Exception):
    """``accept`` refused a new Agent call because a check rule denies it.

    It carries the id of the rule that decided and no other text, so nothing
    an owner wrote and no exception detail reaches the model or the client.
    """

    def __init__(self, rule_id: str | None) -> None:
        super().__init__("agent call denied by a check rule")
        self.rule_id = rule_id


class AgentCallNeedsAnswer(Exception):
    """``accept`` holds a new Agent call because a check rule answers "ask".

    Nothing is recorded for the call. It carries the id of the rule that
    decided and no other text.
    """

    def __init__(self, rule_id: str | None) -> None:
        super().__init__("agent call needs the owner's answer")
        self.rule_id = rule_id


class ToolRuntime(Protocol):
    async def accept(
        self, invocation: ToolInvocation, *, rule_approved: bool = False
    ) -> ToolAcceptance:
        """Accept a new call. ``rule_approved`` skips only the rule check."""
        ...

    async def execute(
        self,
        invocation: ToolInvocation,
        acceptance: ToolAcceptance,
        *,
        signal: CancellationSignal,
    ) -> ToolExecutionOutcome: ...

    async def dispatch_model_reply(
        self,
        invocation: ToolInvocation,
        *,
        parent_call_record_id: str,
        interaction_fingerprint: str | None,
        signal: CancellationSignal,
    ) -> ToolExecutionOutcome: ...

    async def record_client_question(
        self,
        *,
        conversation_id: str,
        run_id: str,
        client_request_id: str | None,
        interaction_id: str,
        action: Literal["held", "passed_on", "replied"],
        request_ids: list[str],
        round: int = 0,
        reply_summary: str | None = None,
    ) -> None: ...

    async def is_interaction_published(self, interaction_id: str) -> bool: ...

    async def read_pending_interaction(
        self, call_record_id: str
    ) -> PendingCallInteraction | None:
        """The parked call's pending interaction, or None when it moved on."""
        ...

    async def publish_parked_interaction(
        self,
        *,
        call_record_id: str,
        interaction_id: str,
    ) -> None: ...

    async def abandon_parked_interaction(
        self,
        *,
        call_record_id: str,
        interaction_id: str,
    ) -> ParkedInteractionCloseout: ...


class ProjectionDriver(Protocol):
    async def settle(self, run_id: str) -> OrchestratorRunState: ...


class OrchestratorRunStore(Protocol):
    async def create(
        self, run: OrchestratorRunState, *, command_id: str
    ) -> RunStoreResult: ...

    async def load(self, run_id: str) -> OrchestratorRunState | None: ...

    async def cas_mutate(
        self,
        run: OrchestratorRunState,
        *,
        expected_state_version: int,
        command_id: str,
    ) -> RunStoreResult: ...

    async def request_cancellation(
        self,
        run_id: str,
        *,
        expected_state_version: int,
        command_id: str,
        cause: CancellationCause,
        requested_at: datetime,
    ) -> RunStoreResult: ...

    async def repair_canceling_recovery(self, *, limit: int) -> int: ...

    async def schedule_recovery(
        self,
        run_id: str,
        *,
        expected_state_version: int,
        next_attempt_at: datetime,
    ) -> RunStoreResult: ...

    async def claim_recovery(
        self,
        run_id: str,
        *,
        expected_state_version: int,
        owner_id: str,
        lease_expires_at: datetime,
        claimed_at: datetime,
        allow_scheduled: bool = False,
    ) -> RunStoreResult: ...

    async def renew_recovery(
        self,
        run_id: str,
        *,
        expected_state_version: int,
        owner_id: str,
        lease_expires_at: datetime,
    ) -> RunStoreResult: ...

    async def release_recovery(
        self,
        run_id: str,
        *,
        expected_state_version: int,
        owner_id: str,
        next_attempt_at: datetime | None,
        failure_count: int = 0,
        quarantined_at: datetime | None = None,
        quarantine_reason: Literal["terminal_invariant_conflict"] | None = None,
    ) -> RunStoreResult: ...

    async def list_due_runs(
        self, *, due_at: datetime, limit: int
    ) -> list[OrchestratorRunState]: ...

    async def list_open_model_loop_runs(self) -> list[OpenModelLoopRun]:
        """Every open Run of a model-loop profile, whatever its lease."""
        ...

    async def claim_projection_intent(
        self,
        run_id: str,
        intent_id: str,
        *,
        expected_state_version: int,
        owner_id: str,
        lease_expires_at: datetime,
    ) -> RunStoreResult: ...

    async def complete_projection_intent(
        self,
        run_id: str,
        intent_id: str,
        *,
        expected_state_version: int,
        owner_id: str,
    ) -> RunStoreResult: ...

    async def block_projection_intent(
        self,
        run_id: str,
        intent_id: str,
        *,
        expected_state_version: int,
        owner_id: str,
        reason: str,
    ) -> RunStoreResult: ...

    async def release_projection_intent(
        self,
        run_id: str,
        intent_id: str,
        *,
        expected_state_version: int,
        owner_id: str,
        next_attempt_at: datetime,
        now: datetime,
    ) -> RunStoreResult: ...

    async def list_due_projection_intents(
        self, *, due_at: datetime, limit: int
    ) -> list[tuple[str, ProjectionIntent]]: ...

    async def load_step_results(
        self, conversation_id: str, run_ids: list[str]
    ) -> list[StoredStepResult]: ...


class InvocationCheckpointReader(Protocol):
    async def is_acceptance_checkpointed(
        self,
        run_id: str,
        invocation_id: str,
        acceptance_id: str,
        idempotency_key: str,
        binding_digest: str,
    ) -> bool: ...

    async def is_suspension_checkpointed(
        self,
        run_id: str,
        invocation_id: str,
        status: str,
    ) -> bool: ...
