"""Bounded non-destructive model-context compilation."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Literal

from chat.orchestrator.contracts.models import (
    ModelMessage,
    OrchestratorRunState,
    ToolDefinition,
)
from chat.orchestrator.contracts.transcript import (
    agent_messages_to_model,
    unresolved_call_ids,
)


class UnresolvedToolBatchError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class CompiledContext:
    kind: Literal["ready", "needs_compaction", "context_unfit"]
    messages: list[ModelMessage]
    estimated_input_tokens: int
    reserved_output_tokens: int


class DeterministicTokenEstimator:
    """Conservative estimator for provider framing plus serialized content."""

    def estimate_text(self, text: str) -> int:
        return max(1, (len(text.encode("utf-8")) + 2) // 3)

    def estimate_messages(self, messages: list[ModelMessage]) -> int:
        payload = [message.model_dump(mode="json") for message in messages]
        return self.estimate_text(json.dumps(payload, separators=(",", ":"))) + 4 * len(
            messages
        )

    def estimate_tools(self, tools: list[ToolDefinition]) -> int:
        payload = [tool.model_dump(mode="json") for tool in tools]
        return self.estimate_text(json.dumps(payload, separators=(",", ":")))


class ContextCompiler:
    def __init__(self, estimator: DeterministicTokenEstimator | None = None) -> None:
        self.estimator = estimator or DeterministicTokenEstimator()

    def compile(
        self,
        run: OrchestratorRunState,
        *,
        tools: list[ToolDefinition],
        background: list[ModelMessage] | None = None,
    ) -> CompiledContext:
        if unresolved_call_ids(run.transcript):
            raise UnresolvedToolBatchError(
                "cannot compile a model turn while tool calls are unresolved"
            )
        background = background or []
        reserve = run.profile.model.max_output_tokens
        mandatory = (
            self.estimator.estimate_text(run.profile.prompt.rendered_system_prompt)
            + self.estimator.estimate_tools(tools)
            + self.estimator.estimate_messages(background)
            + reserve
        )
        if mandatory > run.profile.model.context_window:
            return CompiledContext(
                kind="context_unfit",
                messages=[],
                estimated_input_tokens=mandatory - reserve,
                reserved_output_tokens=reserve,
            )

        converted = agent_messages_to_model(
            run.transcript, prepare_orchestration_context=True
        )
        full = [*background, *converted]
        estimate = mandatory - reserve + self.estimator.estimate_messages(converted)
        fits = estimate + reserve <= run.profile.model.context_window
        return CompiledContext(
            kind="ready" if fits else "needs_compaction",
            messages=full,
            estimated_input_tokens=estimate,
            reserved_output_tokens=reserve,
        )


__all__ = [
    "CompiledContext",
    "ContextCompiler",
    "DeterministicTokenEstimator",
    "UnresolvedToolBatchError",
]
