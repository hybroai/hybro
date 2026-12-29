"""``Execution``: runs each Agent call as a task and reports its outcome."""

from __future__ import annotations

import asyncio
import time
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Iterable,
    Sequence,
)
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

from a2a_adapter import step_call
from common.observability import events as E
from common.observability import get_logger, log_id
from events import Change
from execution.call import (
    CallEnd,
    CallFailed,
    EndTime,
    Sleep,
    TaskNamed,
    call_error,
    failed,
    follow,
    run_call,
)
from execution.files import ReturnedFile
from execution.models import AgentCall, CallOutcome
from execution.protocols import AgentCallRepository, CallEnded
from execution.question import AnswerMessage
from files import Files, FileStoreUnavailable
from models.session import SessionFile

logger = get_logger(__name__)

UNENDED_PAGE = 100


@dataclass(slots=True)
class _Running:
    """A call of this process: created, resumed or recovered, and neither its exchange
    with the agent nor the following of its task ended. ``task`` is None until
    ``start``, and ``begun`` is set when it runs: a task canceled before that never
    does. ``task_kept`` is whether the record has the agent's task id, or can no
    longer take it.

    Two answers to one question resume the same call id, so an entry belongs to
    the attempt that made its ``call`` object, and no other touches it.
    """

    call: AgentCall
    progress: step_call.CallProgress = field(init=False)
    task: asyncio.Task[None] | None = None
    begun: bool = False
    stopped: bool = False
    task_kept: bool = field(init=False)

    def __post_init__(self) -> None:
        self.progress = _progress(self.call)
        self.task_kept = self.call.task_id is not None


# What ``_run`` does before it follows the task: the exchange of one message.
_Exchange = Callable[[step_call.CallProgress, TaskNamed], Awaitable[CallEnd]]


def _progress(call: AgentCall) -> step_call.CallProgress:
    return step_call.CallProgress(task_id=call.task_id, context_id=call.context_id)


class Execution:
    """Owns ``core_agent_calls`` and the tasks that run the calls.

    ``create``, ``keep_task``, ``pause``, ``resume``, ``end`` and ``delete`` are writes
    inside a commit ``session`` opens; ``start`` runs a created or resumed call and
    hands its outcome to ``CallEnded``: one exchange with the agent, and when that
    left the agent's task open, reads of the task until it ends or asks. ``recover``
    goes on with those reads for a call that the last process left running. A call
    ends at its Step's time limit, or ``wait_ceiling_hours`` after the last message;
    an exchange whose agent names no task ends after ``request_limit_seconds``.
    ``stop_call`` stops a call whose record a commit ended or deleted, and
    ``cancel_remote`` tells the agent of a call that waited, or whose task goes on
    after Hybro ended it. It never decides what follows a result.

    The calls of this process are in memory from ``create``, ``resume`` or
    ``recover`` until their exchange, and the following of its task, ended, which is
    before the end commit: a stop never interrupts an end commit.
    """

    def __init__(
        self,
        calls: AgentCallRepository,
        *,
        files: Files,
        secret_values: Callable[[], Iterable[str]],
        request_limit_seconds: float,
        wait_ceiling_hours: float,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._calls = calls
        self._files = files
        self._secret_values = secret_values
        self._request_limit = timedelta(seconds=request_limit_seconds)
        self._wait_ceiling = timedelta(hours=wait_ceiling_hours)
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
        self._running[call.call_id] = _Running(call)

    async def keep_task(
        self, change: Change, call_id: str, progress: step_call.CallProgress
    ) -> None:
        """Store the agent's task ids while the call runs."""
        await self._calls.keep_task(change, call_id, progress)

    async def pause(self, change: Change, call_id: str, outcome: CallOutcome) -> None:
        """Let the call wait for the answer to its agent's question."""
        await self._calls.pause(change, call_id, outcome)

    async def resume(self, change: Change, call_id: str) -> AgentCall:
        """Run a waiting call again; ``start`` follows the commit, else
        ``forget``."""
        call = await self._calls.resume(change, call_id)
        self._running[call_id] = _Running(call)
        return call

    def forget(self, call: AgentCall) -> None:
        """Drop a created or resumed call whose commit did not succeed."""
        if self._holds(call):
            del self._running[call.call_id]

    def _holds(self, call: AgentCall) -> bool:
        running = self._running.get(call.call_id)
        return running is not None and running.call is call

    async def end(
        self, change: Change, call_id: str, outcome: CallOutcome
    ) -> AgentCall:
        """End a running or a waiting call."""
        return await self._calls.end(change, call_id, outcome)

    async def delete(self, change: Change, session_id: str) -> list[AgentCall]:
        """Delete the Session's calls; the ones that were waiting."""
        return await self._calls.delete(change, session_id)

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

    def start(
        self,
        call: AgentCall,
        send: str | AnswerMessage,
        *,
        time_limit: int | None,
        files: Sequence[SessionFile] = (),
    ) -> None:
        """Send a created call's prompt with the Step's ``files``, or a resumed
        one's answer, and run the call, for at most the Step's ``time_limit``."""
        if self._ended is None:
            raise RuntimeError("Execution.start before bind")
        if not self._holds(call):
            # A cancel, a close or a delete stopped it after the commit
            # that created or resumed it.
            self._not_started(call, "stopped")
            return
        if self._shutting_down:
            # The call stays ``running`` for the next start pass.
            self.forget(call)
            self._not_started(call, "shutting_down")
            return
        end_time = self._end_time(call, time_limit)
        exchange = partial(self._exchange, call, send, files, end_time)
        self._launch(self._running[call.call_id], exchange, end_time, self._ended)

    def recover(self, call: AgentCall, *, time_limit: int | None) -> None:
        """Follow, in the background, the task of a call that the last process left
        running. Nothing is sent: the agent may have the last message."""
        if self._ended is None:
            raise RuntimeError("Execution.recover before bind")
        running = self._running[call.call_id] = _Running(call)
        end_time = self._end_time(call, time_limit)
        self._launch(running, self._interrupted, end_time, self._ended)

    def _launch(
        self,
        running: _Running,
        exchange: _Exchange,
        end_time: EndTime,
        ended: CallEnded,
    ) -> None:
        running.task = self._spawn(self._run(running, exchange, end_time, ended))

    def _end_time(self, call: AgentCall, time_limit: int | None) -> EndTime:
        """The owner's ceiling, or the Step's own limit when that is earlier. Both
        count from the last message, and the limit also what was used before it."""
        ceiling = EndTime(call.sent_at + self._wait_ceiling, "agent_task_unfinished")
        if time_limit is None:
            return ceiling
        left = timedelta(seconds=time_limit - call.used_seconds)
        limit = EndTime(call.sent_at + left, "time_limit_exceeded")
        return min(limit, ceiling)

    def _spawn(self, work: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def stop_call(self, call_id: str) -> None:
        """Stop a running call whose record is already ended or deleted. Its task
        closes the exchange with the agent, or reads no more, and then tells the
        agent once."""
        running = self._running.pop(call_id, None)
        if running is None:
            return
        running.stopped = True
        if running.task is not None:
            running.task.cancel()
        if not running.begun:
            # It has sent nothing; the agent of a resumed call waits.
            self.cancel_remote(running.call)

    def cancel_remote(self, call: AgentCall) -> None:
        """Tell the agent of a call that no task runs that its task is canceled,
        in the background; nothing when the agent gave no task id."""
        if call.task_id is not None and not self._shutting_down:
            self._spawn(self._tell_agent(call, _progress(call)))

    async def _tell_agent(
        self, call: AgentCall, progress: step_call.CallProgress
    ) -> None:
        """Send one ``tasks/cancel``, with the card fetched now when the call has
        none yet. A failure is logged, and nothing is retried."""
        if progress.task_id is None:
            return
        if progress.card is None:
            try:
                progress.card = await step_call.fetch_card(call.agent_url)
            except Exception as exc:
                logger.emit(
                    E.STEP_AGENT_NOT_TOLD,
                    session_id=log_id(call.session_id),
                    step_id=log_id(call.step_id),
                    call_id=log_id(call.call_id),
                    error_class=type(exc).__name__,
                )
                return
        await step_call.cancel_task(progress, agent_url=call.agent_url)

    @staticmethod
    async def _task_named(running: _Running, ended: CallEnded) -> None:
        """Store the task the agent named, once; a write that failed is tried
        again at the next frame."""
        if not running.task_kept:
            running.task_kept = await ended.task_named(running.call, running.progress)

    async def _run(
        self,
        running: _Running,
        exchange: _Exchange,
        end_time: EndTime,
        ended: CallEnded,
    ) -> None:
        call = running.call
        running.begun = True
        started = time.monotonic()
        task_named = partial(self._task_named, running, ended)
        try:
            end = await exchange(running.progress, task_named)
            if end.left_open and running.progress.task_id is not None:
                self._log_followed(call, end)
                end = await follow(
                    call,
                    end,
                    progress=running.progress,
                    end_time=end_time,
                    secret_values=self._secret_values,
                    task_named=task_named,
                    sleep=self._sleep,
                )
        except asyncio.CancelledError:
            if not running.stopped or self._shutting_down:
                # Shutdown: the record stays as it is, and no agent is told.
                raise
            # The stop is handled here; the task goes on to tell the agent.
            asyncio.current_task().uncancel()
            self._log_ended(call, "canceled", None, started)
            await self._tell_agent(call, running.progress)
            return
        except Exception as exc:
            # Without an end the Step would stay ``working``.
            outcome = failed("agent_call_error", running.progress, task_open=True)
            end = CallEnd(outcome, exc)
        finally:
            self.forget(call)
        outcome = end.outcome
        if outcome.state == "waiting":
            if end_time.code == "time_limit_exceeded" and end_time.left() <= 0:
                # No answer could be sent, so nobody is asked.
                outcome = failed(end_time.code, running.progress, task_open=True)
            else:
                used = (datetime.now(UTC) - call.sent_at).total_seconds()
                outcome = replace(outcome, used_seconds=call.used_seconds + used)
        if end.files:
            outcome = await self._keep(outcome, end.files)
        fields = {}
        if end.exc is not None:
            fields["error_class"] = type(end.exc).__name__
        code = outcome.error.code if outcome.error else None
        # Where a bug is, or an answer that could not be read.
        exc = end.exc if code == "agent_call_error" else None
        self._log_ended(call, outcome.state, code, started, exc=exc, **fields)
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

    async def _exchange(
        self,
        call: AgentCall,
        send: str | AnswerMessage,
        files: Sequence[SessionFile],
        end_time: EndTime,
        progress: step_call.CallProgress,
        task_named: TaskNamed,
    ) -> CallEnd:
        """Send one message and run its exchange until ``end_time``. While the agent
        has named no task, Hybro could neither read nor cancel one, so the owner's
        request limit ends it before that."""
        limit = end_time
        if call.task_id is None:
            request_end = datetime.now(UTC) + self._request_limit
            limit = min(EndTime(request_end, "time_limit_exceeded"), end_time)

        async def named() -> None:
            # Before the write, which may be slow or fail.
            nonlocal limit
            limit = end_time
            if timeout.expired():
                # Its cancellation got lost, so the stream has no limit any more: Hybro
                # leaves it and follows the task.
                raise CallFailed("agent_task_unfinished")
            timeout.reschedule(asyncio.get_running_loop().time() + limit.left())
            await task_named()

        try:
            if limit.left() <= 0:
                # The agent used the whole limit before it asked.
                raise TimeoutError
            async with asyncio.timeout(limit.left()) as timeout:
                return await run_call(
                    call,
                    send,
                    files=files,
                    store=self._files,
                    progress=progress,
                    secret_values=self._secret_values,
                    task_named=named,
                    timeout=timeout,
                    sleep=self._sleep,
                )
        except TimeoutError:
            # ``run_call`` lets no ``TimeoutError`` through: this is the limit.
            return CallEnd(failed(limit.code, progress, task_open=True))

    @staticmethod
    async def _interrupted(
        progress: step_call.CallProgress, _task_named: TaskNamed
    ) -> CallEnd:
        """The exchange that the last process stopped during."""
        return CallEnd(failed("interrupted", progress), left_open=True)

    async def _keep(
        self, outcome: CallOutcome, returned: list[ReturnedFile]
    ) -> CallOutcome:
        """Store the bytes of the reply's files, for the end commit to record. It
        runs after the time limit and out of a stop's reach, so neither leaves
        half a reply; a write that fails fails the call and keeps none."""
        stored: list[SessionFile] = []
        for file in returned:
            try:
                stored.append(
                    await self._files.store(file.name, file.mime_type, file.content)
                )
            except FileStoreUnavailable:
                await self._files.drop([file.file_id for file in stored])
                return replace(
                    outcome,
                    state="failed",
                    reply=None,
                    error=call_error("file_store_unavailable"),
                )
        return replace(outcome, files=tuple(stored))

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
        call: AgentCall,
        state: str,
        code: str | None,
        started: float,
        *,
        exc: BaseException | None = None,
        **fields: str,
    ) -> None:
        logger.emit(
            E.STEP_CALL_ENDED,
            exc=exc,
            session_id=log_id(call.session_id),
            step_id=log_id(call.step_id),
            call_id=log_id(call.call_id),
            state=state,
            code=code,
            duration_ms=int((time.monotonic() - started) * 1000),
            **fields,
        )

    @staticmethod
    def _log_followed(call: AgentCall, left: CallEnd) -> None:
        """The end that the following may replace: nothing else keeps it."""
        logger.emit(
            E.STEP_CALL_FOLLOWED,
            session_id=log_id(call.session_id),
            step_id=log_id(call.step_id),
            call_id=log_id(call.call_id),
            code=left.outcome.error.code if left.outcome.error else None,
            error_class=type(left.exc).__name__ if left.exc is not None else None,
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
