import asyncio
import contextvars
from collections.abc import Awaitable
from typing import Any

from common.observability.logging import get_log_context


def traced_create_task(
    coro: Awaitable[Any],
    *,
    name: str | None = None,
) -> asyncio.Task:
    context = contextvars.copy_context()
    return asyncio.create_task(coro, name=name, context=context)


def get_current_trace_id() -> str | None:
    return get_log_context().get("trace_id")


__all__ = [
    "get_current_trace_id",
    "traced_create_task",
]
