"""``Execution``: runs each Agent call as a task and reports its outcome."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime

from a2a_adapter import step_call
from common.observability import events as E
from common.observability import get_logger, log_id
from events import Change
from execution.call import Sleep, run_call, time_limit_exceeded
from execution.models import AgentCall, CallOutcome
from execution.protocols import AgentCallRepository, CallEnded

logger = get_logger(__name__)

UNENDED_PAGE = 100


@dataclass(slots=True)
class _Running:
    """A call of this process: created, and its exchange with the agent not
    ended. ``task`` is None until ``start``."""

    progress: step_call.CallProgress = field(default_factory=step_call.CallProgress)
    task: asyncio.Task[None] | None = None
    stopped: bool = False


class Execution:
    """Owns ``core_agent_calls`` and the tasks that run the calls.

    ``create``, ``end`` and ``delete`` are writes inside a commit ``session``
    opens; ``start`` runs a created call, within its time limit, and hands its
    outcome to ``CallEnded``. ``stop_call`` stops a call whose record a commit
    ended or deleted. It never decides what follows a result.

    The calls of this process are in memory from ``create`` until their
    exchange with the agent ends, which is before the end commit: a stop never
    interrupts an end commit.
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
        self._running: dict[str, _Running] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._shutting_down = False

    def bind(self, ended: CallEnded) -> None:
        self._ended = ended

    async def ensure_indexes(self) -> None:
        await self._calls.ensure_indexes()

    async def create(self, change: Change, call: AgentCall) -> None:
        """Write the call; ``start`` follows the commit, else ``forget``."""
        await self._calls.create(change, call)
        self._running[call.call_id] = _Running()

    def forget(self, call_id: str) -> None:
        """Drop a created call whose commit did not succeed."""
        self._running.pop(call_id, None)

    async def end(self, change: Change, call_id: str, outcome: CallOutcome) -> None:
        await self._calls.end(change, call_id, outcome)

    async def delete(self, change: Change, session_id: str) -> None:
        await self._calls.delete(change, session_id)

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

    def start(self, call: AgentCall, prompt: str, *, time_limit: float) -> None:
        """Run a created call, for at most ``time_limit`` seconds."""
        if self._ended is None:
            raise RuntimeError("Execution.start before bind")
        running = self._running.get(call.call_id)
        if running is None:
            # A cancel, a close or a delete stopped it after the commit
            # that created it.
            self._not_started(call, "stopped")
            return
        if self._shutting_down:
            # The call stays ``running`` for the next start pass.
            self.forget(call.call_id)
            self._not_started(call, "shutting_down")
            return
        running.task = asyncio.create_task(
            self._run(call, prompt, running, self._ended, time_limit)
        )
        self._tasks.add(running.task)
        running.task.add_done_callback(self._tasks.discard)

    def stop_call(self, call_id: str) -> None:
        """Stop a call whose record is already ended or deleted. Its task closes
        the exchange with the agent, then tells the agent once."""
        running = self._running.pop(call_id, None)
        if running is None:
            return
        running.stopped = True
        if running.task is not None:
            running.task.cancel()

    async def _run(
        self,
        call: AgentCall,
        prompt: str,
        running: _Running,
        ended: CallEnded,
        time_limit: float,
    ) -> None:
        started = time.monotonic()
        over_limit = False
        try:
            async with asyncio.timeout(time_limit):
                outcome, exc = await run_call(
                    call,
                    prompt,
                    progress=running.progress,
                    secret_values=self._secret_values,
                    sleep=self._sleep,
                )
        except TimeoutError:
            # ``run_call`` lets no ``TimeoutError`` through: this is the limit.
            over_limit = True
            outcome, exc = time_limit_exceeded(running.progress), None
        except asyncio.CancelledError:
            if not running.stopped:
                # Shutdown: the record stays ``running``.
                raise
            # The stop is handled here; the task goes on to tell the agent.
            asyncio.current_task().uncancel()
            self._log_ended(call, "canceled", None, started)
            await step_call.cancel_task(running.progress, agent_url=call.agent_url)
            return
        finally:
            self.forget(call.call_id)
        fields = {}
        if exc is not None:
            fields["error_class"] = type(exc).__name__
        code = outcome.error.code if outcome.error else None
        self._log_ended(call, outcome.state, code, started, **fields)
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
        if over_limit:
            # Also when a cancel, a close or a delete committed first: it found
            # no call to stop.
            await step_call.cancel_task(running.progress, agent_url=call.agent_url)

    @staticmethod
    def _not_started(call: AgentCall, reason: str) -> None:
        logger.emit(
            E.STEP_CALL_NOT_STARTED,
            session_id=log_id(call.session_id),
            step_id=log_id(call.step_id),
            call_id=log_id(call.call_id),
            reason=reason,
        )

    @staticmethod
    def _log_ended(
        call: AgentCall, state: str, code: str | None, started: float, **fields: str
    ) -> None:
        logger.emit(
            E.STEP_CALL_ENDED,
            session_id=log_id(call.session_id),
            step_id=log_id(call.step_id),
            call_id=log_id(call.call_id),
            state=state,
            code=code,
            duration_ms=int((time.monotonic() - started) * 1000),
            **fields,
        )

    async def wait_idle(self) -> None:
        """Wait until no call task is running (tests and shutdown)."""
        while self._tasks:
            # ``wait`` yields to the loop also when every task is already done, so
            # their callbacks can take them out of the set; ``gather`` does not.
            await asyncio.wait(self._tasks)

    async def stop(self) -> None:
        """Cancel the running calls, and start no other; their records stay
        ``running`` and no agent is told."""
        self._shutting_down = True
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


__all__ = ["UNENDED_PAGE", "Execution"]
