"""A bounded follow-up after an Agent acknowledges an answer with ``working``.

Hybro sends an answer's continuation as one blocking ``SendMessage``. When
the Agent answers ``working``, the call waits for a status poll, and only the
recovery cycle (every 30 s by default) polls it. The follow-up probes the
call a few times soon after, so a quick completion reaches the Run within
seconds. It owns nothing durable: after its last probe, a restart, shutdown
or its cap, the cycle polls the call as before.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from common.observability import events as E
from common.observability.logging import log_id
from common.observability.tracing import traced_create_task
from common.utils.logger import get_logger

from ..persistence import TERMINAL_RUN_STATUSES

logger = get_logger(__name__)

# Sleeps before each probe: probes at 1, 3, 7 and 15 s after the start.
PROBE_DELAYS_SECONDS = (1, 2, 4, 8)
MAX_IN_FLIGHT = 32


# The answer's wake: ``wake(call_record_id, answered_interaction_id=...)``.
AnswerWake = Callable[..., Awaitable[None]]

# At most this many reply sends at once; past this many queued kicks a new
# one is skipped and continuation recovery sends its reply.
MAX_REPLY_SENDS = 16
MAX_QUEUED_KICKS = 256


class ContinuationFollowUps:
    """Probes an acknowledged continuation, then runs the answer's wake.

    At most one follow-up per call and ``MAX_IN_FLIGHT`` in all. Each probe
    is ``recover_call``, the same inspection the cycle runs under the call's
    claim. Once the call is no longer ``working`` with an accepted
    continuation, the answer's wake delivers what the probe found, and the
    follow-up ends. ``close`` cancels sleeping follow-ups; a probe in the
    middle of an inspection finishes, runs no wake, and its follow-up ends.
    """

    def __init__(
        self,
        *,
        continuation: Any,
        call_ledger: Any,
        run_store: Any,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    ) -> None:
        self._continuation = continuation
        self._ledger = call_ledger
        self._runs = run_store
        self._sleep = sleep
        self._tasks: set[asyncio.Task[None]] = set()
        self._sleeping: dict[str, asyncio.Task[None]] = {}
        self._calls: set[str] = set()
        self._stopped = False

    def start(
        self,
        call_record_id: str,
        *,
        answered_interaction_id: str,
        wake: AnswerWake,
    ) -> None:
        if (
            self._stopped
            or call_record_id in self._calls
            or len(self._tasks) >= MAX_IN_FLIGHT
        ):
            return
        self._calls.add(call_record_id)
        task = traced_create_task(
            self._follow(call_record_id, answered_interaction_id, wake),
            name=f"continuation-follow-up:{call_record_id}",
        )
        self._tasks.add(task)
        self._sleeping[call_record_id] = task

        def done(finished: asyncio.Task[None]) -> None:
            self._tasks.discard(finished)
            self._calls.discard(call_record_id)
            self._sleeping.pop(call_record_id, None)

        task.add_done_callback(done)

    def close(self) -> None:
        """Start no more follow-ups and cancel the sleeping ones (shutdown)."""
        self._stopped = True
        for task in list(self._sleeping.values()):
            task.cancel()

    async def _follow(
        self,
        call_record_id: str,
        answered_interaction_id: str,
        wake: AnswerWake,
    ) -> None:
        try:
            await self._probe_until_moved(call_record_id, answered_interaction_id, wake)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.emit(
                E.HITL_CONTINUATION_FOLLOW_UP_FAILED,
                exc=exc,
                call_record_id=log_id(call_record_id),
            )

    async def _probe_until_moved(
        self,
        call_record_id: str,
        answered_interaction_id: str,
        wake: AnswerWake,
    ) -> None:
        started = datetime.now(UTC)
        last_probe_at = started + timedelta(seconds=sum(PROBE_DELAYS_SECONDS))
        probe_at = started
        task = asyncio.current_task()
        assert task is not None
        for delay in PROBE_DELAYS_SECONDS:
            probe_at += timedelta(seconds=delay)
            call = await self._ledger.load_by_record_id(call_record_id)
            if call is None:
                return
            # A claim is refused before the call is due, so wait for it.
            wait_until = probe_at
            if call.next_attempt_at is not None:
                if call.next_attempt_at > last_probe_at:
                    return
                wait_until = max(wait_until, call.next_attempt_at)
            await self._sleep(
                max((wait_until - datetime.now(UTC)).total_seconds(), 0.0)
            )
            # From here the probe is not canceled: an inspection canceled
            # midway would leave the call claimed until its lease ends.
            self._sleeping.pop(call_record_id, None)
            await self._continuation.recover_call(call_record_id=call_record_id)
            call = await self._ledger.load_by_record_id(call_record_id)
            run = await self._runs.load(call.run_id) if call is not None else None
            if (
                call is None
                or run is None
                or run.status in {"canceling", *TERMINAL_RUN_STATUSES}
            ):
                return
            if (
                call.claim_expires_at is not None
                and call.claim_expires_at > datetime.now(UTC)
            ):
                pass  # Another owner is inspecting; probe again later.
            elif call.state != "working" or call.continuation_state != "accepted":
                if self._stopped:
                    # Shutdown: start no pass; the observations phase
                    # delivers the result after a restart.
                    return
                await wake(
                    call_record_id, answered_interaction_id=answered_interaction_id
                )
                return
            if self._stopped:
                return
            self._sleeping[call_record_id] = task  # type: ignore[assignment]


class ReplyKick:
    """Sends a committed client reply now, then delivers the Agent's response.

    One task per (call, reply command): a kick for a command that already has
    one queued or running is skipped, and so is one past ``MAX_QUEUED_KICKS``.
    A skipped kick leaves the send to continuation recovery, which claims the
    call as the kick does, so a reply is sent at most once. The send is
    ``recover_call`` under at most ``MAX_REPLY_SENDS`` at once; then the
    reply's wake delivers what the Agent answered, and an acknowledged reply
    gets the answer's follow-up probes with the same wake. ``close`` cancels
    every kick (shutdown); a kick canceled mid-send leaves the call to
    continuation recovery, which inspects and never re-sends.
    """

    def __init__(
        self,
        *,
        continuation: Any,
        call_ledger: Any,
        follow_ups: ContinuationFollowUps | None,
    ) -> None:
        self._continuation = continuation
        self._ledger = call_ledger
        self._follow_ups = follow_ups
        self._sends = asyncio.Semaphore(MAX_REPLY_SENDS)
        self._tasks: dict[tuple[str, str], asyncio.Task[None]] = {}
        self._stopped = False

    def start(
        self,
        call_record_id: str,
        *,
        command_id: str,
        question_id: str,
        wake: AnswerWake,
    ) -> bool:
        """Start the kick; ``False`` when it was skipped."""
        key = (call_record_id, command_id)
        reason = None
        if self._stopped:
            reason = "stopped"
        elif key in self._tasks:
            reason = "queued"
        elif len(self._tasks) >= MAX_QUEUED_KICKS:
            reason = "full"
        if reason is not None:
            logger.emit(
                E.REPLY_KICK_SKIPPED,
                call_record_id=log_id(call_record_id),
                reason=reason,
            )
            return False
        task = traced_create_task(
            self._kick(call_record_id, command_id, question_id, wake),
            name=f"reply-kick:{call_record_id}",
        )
        self._tasks[key] = task

        def done(finished: asyncio.Task[None]) -> None:
            if self._tasks.get(key) is finished:
                del self._tasks[key]

        task.add_done_callback(done)
        return True

    async def _unsent(self, call_record_id: str, command_id: str) -> bool:
        call = await self._ledger.load_by_record_id(call_record_id)
        command = getattr(call, "continuation_command", None)
        return (
            command is not None
            and command.command_id == command_id
            and call.continuation_state == "pending"
        )

    def close(self) -> None:
        """Start no more kicks and cancel the running ones (shutdown)."""
        self._stopped = True
        for task in list(self._tasks.values()):
            task.cancel()

    async def _kick(
        self,
        call_record_id: str,
        command_id: str,
        question_id: str,
        wake: AnswerWake,
    ) -> None:
        async with self._sends:
            try:
                if await self._unsent(call_record_id, command_id):
                    await self._continuation.recover_call(call_record_id=call_record_id)
                else:
                    # Continuation recovery sent it while this kick waited; a
                    # send already uncertain is recovery's to inspect.
                    logger.emit(
                        E.REPLY_KICK_SKIPPED,
                        call_record_id=log_id(call_record_id),
                        reason="sent",
                    )
            except Exception as exc:
                # Not CancelledError. The call is left to continuation
                # recovery, or is already terminal and its row is delivered
                # by the observations phase; the wake still runs.
                logger.emit(
                    E.REPLY_KICK_FAILED,
                    exc=exc,
                    call_record_id=log_id(call_record_id),
                )
        try:
            await wake(call_record_id, answered_interaction_id=question_id)
            call = await self._ledger.load_by_record_id(call_record_id)
            if (
                self._follow_ups is not None
                and call is not None
                and call.state == "working"
                and call.continuation_state == "accepted"
            ):
                self._follow_ups.start(
                    call_record_id,
                    answered_interaction_id=question_id,
                    wake=wake,
                )
        except Exception as exc:
            # The recovery cycle delivers what is left.
            logger.emit(
                E.REPLY_KICK_FAILED,
                exc=exc,
                call_record_id=log_id(call_record_id),
            )
