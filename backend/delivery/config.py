from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

DEFAULT_TERMINAL_PROCESSING_STATUSES = frozenset(
    {
        "completed",
        "failed",
        "canceled",
        "rejected",
        "expired",
        "rate_limited",
        "error",
    }
)


@dataclass(frozen=True)
class DeliveryConfig:
    heartbeat_interval_seconds: float = 30.0
    sse_connection_queue_maxsize: int = 100
    shutdown_drain_seconds: float = 5.0
    terminal_dedup_ttl_seconds: int = 300
    terminal_reservation_ttl_seconds: int = 30
    terminal_dedup_cache_maxsize: int = 10_000
    terminal_processing_statuses: frozenset[str] | Iterable[str] = field(
        default_factory=lambda: DEFAULT_TERMINAL_PROCESSING_STATUSES
    )

    def __post_init__(self) -> None:
        _require_positive("heartbeat_interval_seconds", self.heartbeat_interval_seconds)
        _require_positive(
            "sse_connection_queue_maxsize", self.sse_connection_queue_maxsize
        )
        _require_positive("shutdown_drain_seconds", self.shutdown_drain_seconds)
        _require_positive("terminal_dedup_ttl_seconds", self.terminal_dedup_ttl_seconds)
        _require_positive(
            "terminal_reservation_ttl_seconds",
            self.terminal_reservation_ttl_seconds,
        )
        _require_positive(
            "terminal_dedup_cache_maxsize",
            self.terminal_dedup_cache_maxsize,
        )

        object.__setattr__(
            self,
            "terminal_processing_statuses",
            _normalize_terminal_statuses(self.terminal_processing_statuses),
        )


def _require_positive(field_name: str, value: float | int) -> None:
    _require_at_least(field_name, value, 0, strict=True)


def _require_at_least(
    field_name: str,
    value: float | int,
    minimum: float | int,
    *,
    strict: bool = False,
) -> None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ValueError(f"{field_name} must be numeric")
    invalid = value <= minimum if strict else value < minimum
    if invalid:
        qualifier = "greater than" if strict else "greater than or equal to"
        raise ValueError(f"{field_name} must be {qualifier} {minimum}")


def _normalize_terminal_statuses(
    value: frozenset[str] | Iterable[str],
) -> frozenset[str]:
    if isinstance(value, str):
        raise ValueError("terminal_processing_statuses must be an iterable of strings")
    statuses = []
    for status in value:
        if not isinstance(status, str):
            raise ValueError("terminal_processing_statuses must contain only strings")
        normalized = status.strip().lower()
        if not normalized:
            raise ValueError("terminal_processing_statuses must not contain blanks")
        statuses.append(normalized)
    if not statuses:
        raise ValueError("terminal_processing_statuses must not be empty")
    return frozenset(statuses)


__all__ = ["DeliveryConfig"]
