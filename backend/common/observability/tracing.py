import asyncio
import contextvars
from collections.abc import Awaitable
from contextlib import nullcontext
from typing import Any, ContextManager

from common.observability.logging import get_log_context


class NoopTracingProvider:
    def start_span(
        self,
        name: str,
        attributes: dict[str, str] | None = None,
    ) -> ContextManager[None]:
        return nullcontext()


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
    "NoopTracingProvider",
    "get_current_trace_id",
    "traced_create_task",
]
