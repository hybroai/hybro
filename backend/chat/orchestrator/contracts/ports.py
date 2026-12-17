"""What the model loop needs from its host.

Copied from ``execution/orchestrator/ports.py``; the package may not import it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Literal, Protocol

from .budget import BudgetPolicy
from .models import (
    AssistantMessage,
    ModelStreamEvent,
    ModelTurnRequest,
    OrchestratorRunState,
    PendingTermination,
    PreparedResourceRef,
    ResolvedTool,
    ToolDefinition,
)
from .run_state import (
    IDFactory,
    KernelLifecycle,
    KernelRunResult,
    SupervisorHITLPort,
    SystemClock,
)


class CancellationSignal(Protocol):
    @property
    def cancelled(self) -> bool: ...

    async def wait(self) -> None: ...


class ModelRuntime(Protocol):
    def stream_turn(
        self,
        request: ModelTurnRequest,
        *,
        signal: CancellationSignal,
    ) -> AsyncIterator[ModelStreamEvent]: ...


class ToolCatalog(Protocol):
    def list_tools(self, run: OrchestratorRunState) -> list[ToolDefinition]: ...

    def resolve(self, run: OrchestratorRunState, tool_name: str) -> ResolvedTool: ...


class ModelLoop(Protocol):
    """One model turn of a Run, as the Run lifecycle sees it."""

    async def step(
        self,
        run: OrchestratorRunState,
        *,
        signal: CancellationSignal,
        lifecycle: KernelLifecycle | None,
    ) -> KernelRunResult | None:
        """Take one model turn; None means take another loop iteration."""
        ...


class ModelLoopHost(Protocol):
    """The Run lifecycle members the model loop reads at call time."""

    clock: SystemClock
    id_factory: IDFactory
    tool_catalog: ToolCatalog
    budget_policy: BudgetPolicy
    supervisor_hitl: SupervisorHITLPort | None
    model_runtime: ModelRuntime
    # Opaque to the lifecycle side; the model loop's ``ContextCompiler``.
    context_compiler: object
    public_secret_values: tuple[str, ...]
    artifact_metadata_reader: (
        Callable[..., Awaitable[PreparedResourceRef | None]] | None
    )

    async def _load(self, run_id: str) -> OrchestratorRunState: ...

    async def _checkpoint(
        self,
        run: OrchestratorRunState,
        *,
        updates: dict[str, object],
        command_id: str,
    ) -> OrchestratorRunState: ...

    async def _emit(
        self,
        lifecycle: KernelLifecycle | None,
        event_type: str,
        run: OrchestratorRunState,
        payload: dict[str, object],
    ) -> None: ...

    async def _terminate(
        self,
        run: OrchestratorRunState,
        *,
        status: Literal["failed", "canceled", "budget_exhausted"],
        reason: str,
        cancellation_cause: (
            Literal[
                "user_requested", "room_closed", "shutdown", "policy", "owner_refused"
            ]
            | None
        ) = None,
    ) -> KernelRunResult: ...

    async def _close_active_attempt(
        self,
        run: OrchestratorRunState,
        *,
        disposition: Literal["error", "aborted"],
        error_summary: str | None = None,
        termination: PendingTermination | None = None,
    ) -> tuple[OrchestratorRunState, str | None]: ...

    async def _ensure_tool_batch(
        self, run: OrchestratorRunState, assistant: AssistantMessage
    ) -> OrchestratorRunState: ...

    async def _execute_tool_batch(
        self,
        run: OrchestratorRunState,
        assistant: AssistantMessage,
        signal: CancellationSignal,
        *,
        lifecycle: KernelLifecycle | None = None,
    ) -> KernelRunResult | Literal["retry", "decide"] | None: ...

    async def _finalize_canonical_answer(
        self,
        run: OrchestratorRunState,
        assistant: AssistantMessage,
        *,
        lifecycle: KernelLifecycle | None,
    ) -> KernelRunResult: ...

    def _tool_label(self, run: OrchestratorRunState, tool_name: str) -> str | None: ...

    def _stable_id(self, run: OrchestratorRunState, *parts: object) -> str: ...

    async def _record_model_event(
        self,
        run: OrchestratorRunState,
        turn_id: str,
        event: ModelStreamEvent,
        *,
        message_id: str | None = None,
    ) -> OrchestratorRunState: ...

    async def _append_assistant(
        self, run: OrchestratorRunState, assistant: AssistantMessage
    ) -> OrchestratorRunState: ...

    async def _reserve_model_retry(
        self, run: OrchestratorRunState
    ) -> OrchestratorRunState | KernelRunResult: ...
