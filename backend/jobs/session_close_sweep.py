"""
Session Close Sweep Job

A close marks its Session closed with ``close_pending_at`` and then cancels
every step; a crash or a failed cancel leaves ``close_pending_at`` set. A
delete marks its Session ``deleting_at`` and keeps it while a Run is active
or the container's deletion is refused. A Step that waits for the owner keeps
``pending_at`` on its hold while work is due. This leader-held job finishes
those closes, then those deletes, then those holds, each cycle through the
session module's ``finish_closes``, ``finish_deletes`` and ``finish_due``, so
the client does not have to retry.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

from common.observability import events as E
from common.observability import get_logger, traced_create_task
from common.observability.job_runs import job_runs
from jobs.constants import SESSION_CLOSE_SWEEP
from jobs.leader_gate import LeaderGate

logger = get_logger(__name__)

DEFAULT_INTERVAL_SECONDS = 60


class SessionCloseSweep:
    """Background job that finishes closes, deletes and owner waits left pending."""

    def __init__(
        self,
        finish_closes: Callable[[], Awaitable[int]],
        *,
        finish_deletes: Callable[[], Awaitable[int]],
        finish_owner_waits: Callable[[], Awaitable[int]],
        interval_seconds: int = DEFAULT_INTERVAL_SECONDS,
    ) -> None:
        self.interval_seconds = interval_seconds
        self._passes = (finish_closes, finish_deletes, finish_owner_waits)
        self._running = False
        self._task: asyncio.Task | None = None
        self._leader: LeaderGate | None = None

    def set_leader_election(self, leader: LeaderGate | None) -> None:
        self._leader = leader

    async def start(self) -> None:
        if self._running:
            logger.emit(E.JOB_ALREADY_STARTED, job=SESSION_CLOSE_SWEEP)
            return
        self._running = True
        self._task = traced_create_task(self._run_loop(), name="session-close-sweep")
        job_runs.started(SESSION_CLOSE_SWEEP, self.interval_seconds)
        logger.emit(
            E.JOB_STARTED,
            job=SESSION_CLOSE_SWEEP,
            interval_seconds=self.interval_seconds,
        )

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        job_runs.stopped(SESSION_CLOSE_SWEEP)
        logger.emit(E.JOB_STOPPED, job=SESSION_CLOSE_SWEEP)

    async def _run_loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(self.interval_seconds)
                await self._run_one_iteration()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                job_runs.failed(SESSION_CLOSE_SWEEP, type(exc).__name__)
                logger.emit(E.JOB_ITERATION_FAILED, exc=exc, job=SESSION_CLOSE_SWEEP)
                await asyncio.sleep(60)

    async def _finish(self) -> None:
        # A failed pass still lets the next ones run; the last error is raised,
        # with the earlier one as its cause. A cancel (the job stopping) skips
        # the rest.
        failure: Exception | None = None
        for finish in self._passes:
            try:
                await finish()
            except Exception as exc:
                if failure is not None:
                    exc.__cause__ = failure
                failure = exc
        if failure is not None:
            raise failure

    async def _run_one_iteration(self) -> None:
        if self._leader:
            ttl = int(self.interval_seconds * 2)
            if not await self._leader.try_acquire(SESSION_CLOSE_SWEEP, ttl):
                logger.emit(
                    E.JOB_SKIPPED_NOT_LEADER,
                    level=job_runs.skipped(SESSION_CLOSE_SWEEP),
                    job=SESSION_CLOSE_SWEEP,
                )
                return
            started = time.perf_counter()
            try:
                await self._finish()
            finally:
                await self._leader.release(SESSION_CLOSE_SWEEP)
        else:
            started = time.perf_counter()
            await self._finish()
        duration_ms = round((time.perf_counter() - started) * 1000, 1)
        logger.emit(
            E.JOB_RUN_COMPLETED,
            level=job_runs.completed(SESSION_CLOSE_SWEEP, duration_ms),
            job=SESSION_CLOSE_SWEEP,
            duration_ms=duration_ms,
        )
