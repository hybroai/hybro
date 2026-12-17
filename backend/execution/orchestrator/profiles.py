"""Pure profile and provider-capability snapshot resolution."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field, model_validator

from .models import (
    ContractModel,
    OrchestratorProfile,
)


class ProfileConfiguration(ContractModel):
    profile_id: Literal["fast", "ultimate", "passthrough"]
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
    # Reserved profile dimensions, frozen per Run but not yet consumed by the
    # kernel. Production composition pins `explicit_agent_first` (the candidate
    # scope is pre-filtered by the API before the Run starts) and
    # `pass_through` (the final assistant message is delivered unchanged).
    # `model_select` and `synthesize` are deferred product capabilities; do not
    # treat these fields as active behavior, and update the cutover contract
    # test when either becomes consumed.
    initial_routing: Literal["explicit_agent_first", "model_select"]
    tool_execution: Literal["sequential", "parallel"]
    finalization: Literal["pass_through", "light", "synthesize"]

    @model_validator(mode="after")
    def _parallelism_fits_call_budget(self) -> ProfileConfiguration:
        if self.max_parallel_calls > self.max_agent_calls:
            raise ValueError("max_parallel_calls cannot exceed max_agent_calls")
        return self


def resolve_profile_snapshot(config: ProfileConfiguration) -> OrchestratorProfile:
    """Freeze a Run's profile. The core's Runs have no model route or prompt."""

    return OrchestratorProfile(**config.model_dump(), model=None, prompt=None)


def resolve_passthrough_profile(settings: Any) -> OrchestratorProfile:
    """The profile of a Session step: no model turn and one Agent call."""

    return resolve_profile_snapshot(
        ProfileConfiguration(
            profile_id="passthrough",
            max_model_turns=0,
            grace_model_turns=0,
            max_agent_calls=1,
            max_parallel_calls=1,
            max_transport_retries_per_call=(
                settings.orchestrator_passthrough_max_transport_retries_per_call
            ),
            max_compactions=0,
            deadline_seconds=settings.orchestrator_passthrough_deadline_seconds,
            initial_routing="explicit_agent_first",
            tool_execution="sequential",
            finalization="pass_through",
        )
    )
