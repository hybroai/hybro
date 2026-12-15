"""Pure bounded-loop budget policy."""

from __future__ import annotations

from datetime import datetime, timedelta

from .models import BudgetState, OrchestratorProfile


class BudgetExceeded(RuntimeError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class BudgetPolicy:
    def record_provider_attempt(
        self,
        budget: BudgetState,
        profile: OrchestratorProfile,
        *,
        attempt_key: str,
        retry: bool,
    ) -> BudgetState:
        if attempt_key in budget.provider_attempt_keys:
            return budget
        retries = budget.provider_retries_used + (1 if retry else 0)
        if retries > profile.max_provider_retries_total:
            raise BudgetExceeded("provider_retries")
        return budget.model_copy(
            update={
                "provider_attempt_keys": [
                    *budget.provider_attempt_keys,
                    attempt_key,
                ],
                "provider_retries_used": retries,
            }
        )

    def before_tool_call(
        self, budget: BudgetState, profile: OrchestratorProfile, *, now: datetime
    ) -> None:
        if now >= budget.deadline_at:
            raise BudgetExceeded("deadline")
        if budget.wrap_up_requested:
            raise BudgetExceeded("grace_tools_disabled")
        if budget.agent_calls_used >= profile.max_agent_calls:
            raise BudgetExceeded("tool_calls")

    def record_tool_calls(self, budget: BudgetState, count: int) -> BudgetState:
        return budget.model_copy(
            update={"agent_calls_used": budget.agent_calls_used + count}
        )


def resumed_deadline_at(budget: BudgetState, *, now: datetime) -> datetime:
    """Return the deadline after resuming at ``now``, extended by the pause."""
    if budget.suspended_at is None:
        return budget.deadline_at
    return budget.deadline_at + max(now - budget.suspended_at, timedelta(0))


def apply_suspension_clock(
    budget: BudgetState, *, suspended: bool, now: datetime
) -> BudgetState:
    """Stop the deadline clock while suspended; extend the deadline on resume."""
    if suspended:
        if budget.suspended_at is not None:
            return budget
        return budget.model_copy(update={"suspended_at": now})
    if budget.suspended_at is None:
        return budget
    return budget.model_copy(
        update={
            "deadline_at": resumed_deadline_at(budget, now=now),
            "suspended_at": None,
        }
    )


__all__ = [
    "BudgetExceeded",
    "BudgetPolicy",
    "apply_suspension_clock",
    "resumed_deadline_at",
]
