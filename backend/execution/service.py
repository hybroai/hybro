"""``Execution``: runs each Agent call as a task and reports its outcome."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable, Iterable
from datetime import datetime

from common.observability import events as E
from common.observability import get_logger, log_id
from events import Change
from execution.call import Sleep, run_call
from execution.models import AgentCall, CallOutcome
from execution.protocols import AgentCallRepository, CallEnded

logger = get_logger(__name__)

UNENDED_PAGE = 100


class Execution:
    """Owns ``core_agent_calls`` and the tasks that run the calls.

    ``create`` and ``end`` are writes inside a commit ``session`` opens;
    ``start`` runs a created call and hands its outcome to ``CallEnded``.
    It never decides what follows a result.
    """

    def __init__(
        self,
        calls: AgentCallRepository,
        *,
        secret_values: Callable[[], Iterable[str]],
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._calls = calls
        self._secret_values = secret_values
        self._sleep = sleep
        self._ended: CallEnded | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._stopped = False

    def bind(self, ended: CallEnded) -> None:
        self._ended = ended

    async def ensure_indexes(self) -> None:
        await self._calls.ensure_indexes()

    async def create(self, change: Change, call: AgentCall) -> None:
        await self._calls.create(change, call)

    async def end(self, change: Change, call_id: str, outcome: CallOutcome) -> None:
        await self._calls.end(change, call_id, outcome)

    async def times(
        self, call_ids: list[str]
    ) -> dict[str, tuple[datetime | None, datetime | None]]:
        return await self._calls.times(call_ids)

    async def unended(self) -> AsyncIterator[AgentCall]:
        """Every running call, in call id order, read in pages."""
        after = ""
        while True:
            page = await self._calls.unended(after=after, limit=UNENDED_PAGE)
            for call in page:
                yield call
            if len(page) < UNENDED_PAGE:
                return
            after = page[-1].call_id

    def start(self, call: AgentCall, prompt: str) -> None:
        if self._ended is None:
            raise RuntimeError("Execution.start before bind")
        if self._stopped:
            # Shutting down: the call stays ``running`` for the next start pass.
            logger.emit(
                E.STEP_CALL_NOT_STARTED,
                session_id=log_id(call.session_id),
                step_id=log_id(call.step_id),
                call_id=log_id(call.call_id),
                reason="shutting_down",
            )
            return
        task = asyncio.create_task(self._run(call, prompt, self._ended))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _run(self, call: AgentCall, prompt: str, ended: CallEnded) -> None:
        started = time.monotonic()
        outcome, exc = await run_call(
            call, prompt, secret_values=self._secret_values, sleep=self._sleep
        )
        fields = {}
        if exc is not None:
            fields["error_class"] = type(exc).__name__
        logger.emit(
            E.STEP_CALL_ENDED,
            session_id=log_id(call.session_id),
            step_id=log_id(call.step_id),
            call_id=log_id(call.call_id),
            state=outcome.state,
            code=outcome.error.code if outcome.error else None,
            duration_ms=int((time.monotonic() - started) * 1000),
            **fields,
        )
        try:
            await ended.call_ended(call, outcome)
        except Exception as exc:
            # ``call_ended`` logs its own dropped writes; this is a bug in it.
            logger.emit(
                E.STEP_WRITE_DROPPED,
                exc=exc,
                session_id=log_id(call.session_id),
                change="end",
                why="failed",
            )

    async def wait_idle(self) -> None:
        """Wait until no call task is running (tests and shutdown)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def stop(self) -> None:
        """Cancel the running calls, and start no other; their records stay
        ``running``."""
        self._stopped = True
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


__all__ = ["UNENDED_PAGE", "Execution"]
