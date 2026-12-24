from __future__ import annotations

import asyncio
import time
from datetime import timedelta
from typing import Any

from a2a_bridge.harnessrouter_client import (
    HarnessRouterClient,
    HarnessRouterError,
    SessionBusyError,
)
from a2a_bridge.models import (
    STATE_CANCELED,
    STATE_FAILED,
    STATE_SUBMITTED,
    STATE_WORKING,
)
from a2a_bridge.registration import A2ABridgeRegistrar
from a2a_bridge.repository import A2ABridgeRepository
from a2a_bridge.service import BridgeService
from common.observability import events as E
from common.observability import get_logger
from common.utils.time import utcnow

logger = get_logger(__name__)

_MAX_BACKOFF_SECONDS = 10
# A task that HarnessRouter keeps reporting as busy is failed after this many
# attempts rather than rescheduled forever.
_MAX_BUSY_ATTEMPTS = 30
# After a failed reconcile, retry sooner than the full interval, but never
# sooner than this, so a dead HarnessRouter is not polled every tick.
_MIN_RECONCILE_RETRY_SECONDS = 30.0


class A2ABridgeWorker:
    """Drains bridged A2A tasks through HarnessRouter and reconciles harnesses."""

    def __init__(
        self,
        *,
        repository: A2ABridgeRepository,
        service: BridgeService,
        client: HarnessRouterClient,
        registrar: A2ABridgeRegistrar,
        poll_interval_seconds: float = 1.0,
        reconcile_interval_seconds: float = 300.0,
    ) -> None:
        self._repository = repository
        self._service = service
        self._client = client
        self._registrar = registrar
        self._poll_interval_seconds = poll_interval_seconds
        self._reconcile_interval_seconds = reconcile_interval_seconds
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        # Monotonic time the next reconcile may run; None means "right now".
        self._reconcile_due: float | None = None
        self._reconcile_failures = 0

    async def start(self) -> None:
        await self._recover_tasks()
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._stop_event.set()
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def _recover_tasks(self) -> None:
        now = utcnow()
        for task in await self._repository.list_working_tasks():
            if task.get("c1_response_id"):
                continue
            task_id = task.get("task_id")
            if not isinstance(task_id, str):
                continue
            await self._repository.update_task(
                task_id,
                {"state": STATE_SUBMITTED, "updated_at": now},
            )

    async def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.emit(E.A2A_BRIDGE_WORKER_TICK_FAILED, exc=exc)
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self._poll_interval_seconds
                )
            except TimeoutError:
                continue

    async def tick(self) -> None:
        await self._maybe_reconcile()
        await self._refresh_working()
        await self._dispatch_submitted()

    async def _maybe_reconcile(self) -> None:
        now = time.monotonic()
        if self._reconcile_due is not None and now < self._reconcile_due:
            return
        try:
            harnesses = await self._client.list_harnesses()
            await self._registrar.reconcile(harnesses)
        except HarnessRouterError as exc:
            # A failed reconcile retries sooner than the full interval but
            # still backs off, so a dead HarnessRouter is neither ignored for
            # the whole interval nor logged on every tick.
            self._reconcile_failures += 1
            delay = min(
                self._reconcile_interval_seconds,
                _MIN_RECONCILE_RETRY_SECONDS * 2 ** (self._reconcile_failures - 1),
            )
            self._reconcile_due = now + delay
            logger.emit(E.A2A_BRIDGE_RECONCILE_FAILED, exc=exc)
            return
        self._reconcile_failures = 0
        self._reconcile_due = now + self._reconcile_interval_seconds

    async def _refresh_working(self) -> None:
        now = utcnow()
        for task in await self._repository.list_working_tasks():
            task_id = task.get("task_id")
            if not isinstance(task_id, str):
                continue
            if not task.get("c1_response_id"):
                await self._settle_unaccepted(task, now)
                continue
            try:
                await self._service.refresh_task(task)
            except HarnessRouterError:
                continue

    async def _settle_unaccepted(self, task: dict[str, Any], now: Any) -> None:
        """Resolve a `working` task that never got a response id.

        A dispatch that crashed after claiming the task leaves it `working`
        with no response to poll, which wedges its whole context. Cancel it
        when cancellation was requested and otherwise return it to the queue,
        bounded by the busy-attempt cap.
        """
        task_id = str(task.get("task_id"))
        if task.get("cancel_requested"):
            await self._repository.update_task(
                task_id,
                {"state": STATE_CANCELED, "error": "Canceled", "updated_at": now},
            )
            return
        attempts = int(task.get("attempts") or 0) + 1
        if attempts > _MAX_BUSY_ATTEMPTS:
            await self._repository.update_task(
                task_id,
                {
                    "state": STATE_FAILED,
                    "attempts": attempts,
                    "error": "Task could not be dispatched",
                    "updated_at": now,
                },
            )
            return
        await self._repository.update_task(
            task_id,
            {
                "state": STATE_SUBMITTED,
                "attempts": attempts,
                "not_before": None,
                "updated_at": now,
            },
        )

    async def _dispatch_submitted(self) -> None:
        while True:
            task = await self._repository.claim_next_submitted(utcnow())
            if task is None:
                return
            await self._dispatch(task)

    async def _dispatch(self, task: dict[str, Any]) -> None:
        task_id = str(task.get("task_id"))
        now = utcnow()
        if task.get("cancel_requested"):
            await self._repository.update_task(
                task_id,
                {"state": STATE_CANCELED, "error": "Canceled", "updated_at": now},
            )
            return
        context_id = task.get("context_id")
        context = (
            await self._repository.get_context(str(context_id))
            if context_id is not None
            else None
        )
        previous = context.get("last_response_id") if context else None
        try:
            response = await self._client.create_response(
                str(task.get("harness_id")),
                str(task.get("message_text")),
                previous_response_id=previous,
            )
        except SessionBusyError:
            await self._retry_busy(task, now)
            return
        except HarnessRouterError as exc:
            await self._repository.update_task(
                task_id,
                {"state": STATE_FAILED, "error": str(exc), "updated_at": now},
            )
            return
        except Exception as exc:
            # Never leave the task working without a response to poll: its
            # context would block every later task.
            logger.emit(E.A2A_BRIDGE_WORKER_TICK_FAILED, exc=exc)
            await self._repository.update_task(
                task_id,
                {
                    "state": STATE_FAILED,
                    "error": "HarnessRouter dispatch failed",
                    "updated_at": now,
                },
            )
            return
        response_id = response.get("id")
        if not isinstance(response_id, str) or not response_id:
            await self._repository.update_task(
                task_id,
                {
                    "state": STATE_FAILED,
                    "error": "HarnessRouter returned no response id",
                    "updated_at": now,
                },
            )
            return
        latest = await self._repository.get_task(task_id)
        if latest is not None and (
            latest.get("cancel_requested") or latest.get("state") == STATE_CANCELED
        ):
            await self._repository.update_task(
                task_id,
                {
                    "c1_response_id": response_id,
                    "state": STATE_CANCELED,
                    "error": "Canceled",
                    "not_before": None,
                    "updated_at": now,
                },
            )
            try:
                await self._client.cancel_response(response_id)
            except HarnessRouterError:
                pass
            return
        await self._repository.update_task(
            task_id,
            {
                "state": STATE_WORKING,
                "c1_response_id": response_id,
                "not_before": None,
                "updated_at": now,
            },
        )
        if context_id is not None:
            await self._repository.set_context_response(
                str(context_id), response_id, now
            )

    async def _retry_busy(self, task: dict[str, Any], now: Any) -> None:
        task_id = str(task.get("task_id"))
        attempts = int(task.get("attempts") or 0) + 1
        if attempts > _MAX_BUSY_ATTEMPTS:
            await self._repository.update_task(
                task_id,
                {
                    "state": STATE_FAILED,
                    "attempts": attempts,
                    "not_before": None,
                    "error": "HarnessRouter session stayed busy",
                    "updated_at": now,
                },
            )
            return
        delay = min(_MAX_BACKOFF_SECONDS, 2 ** (attempts - 1))
        await self._repository.update_task(
            task_id,
            {
                "state": STATE_SUBMITTED,
                "attempts": attempts,
                "not_before": now + timedelta(seconds=delay),
                "updated_at": now,
            },
        )
