"""Recovery of open chat turns: the table, its triggers and the cap.

A turn found open with no task in this process is recovered by one body,
``recover_turn``, which reads the stored turn and takes the first row of
the table that matches (plan 2.4). Three triggers select a turn: the
done-callback of a runner that ended with its turn open, the periodic pass
over every open turn, and a cancel of a turn not held here. ``Recoveries``
holds what they share: the closing flag, the cancel slots, the attempt
counts and the pass.

This module imports only ``chat`` and ``common``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from pydantic import ValidationError

from chat.orchestrator.core_reads import MessageStatusReader, RoomEpochReader
from chat.orchestrator.driver import (
    end_unstarted,
    resume_turn,
    room_status,
    settle_answer,
)
from chat.orchestrator.host import (
    MARKABLE_STATUSES,
    ChatTurnHost,
    TurnDeps,
    TurnLeftOpen,
)
from chat.orchestrator.memory import memory_user_text
from chat.orchestrator.repository import MongoChatTurnStore
from chat.orchestrator.steps import apply_open_steps
from chat.orchestrator.stream import TurnNotes
from chat.orchestrator.task import (
    CancelCause,
    LiveTurns,
    TurnTask,
    TurnWriteConflict,
)
from chat.orchestrator.turns import OPEN_TURN_STATUSES, ChatTurn
from common.observability import events as E
from common.observability import log_id, traced_create_task
from common.utils.logger import get_logger

logger = get_logger(__name__)

# The processing statuses that end a send, in the order they are asked.
TERMINAL_MESSAGE_STATUSES = ("completed", "canceled", "failed")
# Old 5.7's cap: six failed attempts and at least 10 minutes since the first.
CAP_ATTEMPTS = 6
CAP_SECONDS = 600.0
PAGE_SIZE = 100
# The pass sleeps the core worker's interval, at most this long.
MAX_PASS_SECONDS = 300.0
# This start's turns younger than twice the interval, at most this long,
# are held back: ``accept`` may not hold a turn it has just inserted yet.
MAX_HOLD_BACK_SECONDS = 120.0

Trigger = Literal["done_callback", "pass", "cancel"]
Body = Literal["recover", "cap"]


@dataclass(frozen=True)
class RecoveryDeps:
    """What the recovery table reads besides the turn's own deps."""

    statuses: MessageStatusReader
    # The room's user message stored under a client_request_id, as
    # ``ConversationFacade.get_user_message_by_idempotency_key`` returns it.
    find_message: Callable[[str, str], Awaitable[dict[str, Any] | None]]
    # The rooms' active epochs: a deletion deactivates it first, so a room
    # with none is being deleted, by this process or an earlier one.
    epochs: RoomEpochReader | None = None


# -- the table ---------------------------------------------------------------------


async def recover_turn(
    task: TurnTask,
    notes: TurnNotes,
    deps: TurnDeps,
    recovery: RecoveryDeps,
    *,
    trigger: Trigger,
) -> None:
    """Recover one open turn by the first row of the table that matches.

    A cancel asked of ``task`` before it started is the cancel intent. A
    closure that cannot be written leaves the turn open; the caller counts
    the attempt.
    """

    host = ChatTurnHost(task, notes, deps)
    logger.emit(
        E.CHAT_TURN_RECOVERED,
        turn_id=log_id(task.turn.turn_id),
        status=task.turn.status,
        trigger=trigger,
    )
    try:
        await _recover(host, recovery)
    except TurnLeftOpen:
        return


async def _recover(host: ChatTurnHost, recovery: RecoveryDeps) -> None:  # noqa: C901
    deps = host.deps
    cause = host.task.pending_cause
    room = await deps.get_room(host.turn.room_id)
    if await _room_deleting(host, recovery, room_exists=room is not None):
        # Its owner deletes the turn (plan 2.8).
        return
    if room is None:
        await end_frameless(host, recovery, cause="room_gone", room_exists=False)
        return
    if host.turn.status == "accepted" and host.turn.user_message_id is None:
        if not await _adopt_message(host, recovery, room.agent_set):
            return
    turn = host.turn
    if turn.status == "accepted" or (
        turn.status in {"running", "waiting"} and not await _run_started(host)
    ):
        await _end_unstarted(host, recovery, cause)
        return
    run = turn.loop_state
    if run is None:
        raise RuntimeError("an open turn past accepted has no loop state")
    if turn.status == "canceling":
        host.task.begin_cancel()
        await host.repair()
        await host.cancel_finish()
        return
    left_open = turn.left_open_at is not None or turn.turn_id in deps.ran_here
    if (
        turn.status == "running"
        and run.status == "finalizing"
        and run.pending_termination is None
        and not left_open
        and host.finalizing_recoverable()
    ):
        # A cancel intent does not apply: the cancel answers finalizing.
        host.task.begin_cancel()
        result = await host.recover_finalizing()
        if result.outcome == "final_answer":
            await settle_answer(host)
        return
    if turn.status == "settling":
        host.task.begin_cancel()
        settlement = turn.settlement
        if settlement is not None and settlement.final_message_id is not None:
            await settle_answer(host)
            return
        await host.settle_frames(run)
        if run.terminal_reason != "session_closed":
            await host.close_open_steps()
        return
    if run.pending_termination is not None:
        decided = run.pending_termination
        host.task.begin_cancel()
        await host.repair()
        await host._terminate(
            host.turn.loop_state or run,
            status=decided.status,
            reason=decided.reason,
            cancellation_cause=decided.cancellation_cause,
        )
        return
    if turn.status == "waiting" and not left_open and cause is None:
        await resume_turn(host)
        return
    # running, or left open by its own task (B3 O8, O10), or a waiting turn
    # with a cancel intent.
    try:
        await _close(host, cause)
    except Exception:
        if cause is not None:
            # A turn this row was canceling is closed by the next recovery,
            # never resumed, should its cause not reach it (plan 2.3).
            await host.mark_left_open()
        raise


async def _close(host: ChatTurnHost, cause: CancelCause | None) -> None:
    """The table's last row: the cancel finish with a cancel intent, else
    ``failed`` ``interrupted``."""

    host.task.begin_cancel()
    await host.repair()
    run = host.turn.loop_state
    if run is None:
        raise RuntimeError("an open turn past accepted has no loop state")
    if cause is not None and run.status in MARKABLE_STATUSES:
        if host.turn.status == "waiting":
            await apply_open_steps(host)
        if await host.write_canceling(cause):
            await host.cancel_finish()
            return
    await host._terminate(
        host.turn.loop_state or run, status="failed", reason="interrupted"
    )


async def _room_deleting(
    host: ChatTurnHost, recovery: RecoveryDeps, *, room_exists: bool
) -> bool:
    """The in-memory mark, a ``deleting`` link, or a room with no active
    epoch (a deletion an earlier process started deactivates it first)."""

    room_id = host.turn.room_id
    if room_id in host.deps.deleting:
        return True
    link = await host.deps.links.get(room_id)
    if link is not None and link.state == "deleting":
        return True
    if not room_exists or recovery.epochs is None:
        return False
    return await recovery.epochs.read_active(room_id) is None


async def _adopt_message(
    host: ChatTurnHost, recovery: RecoveryDeps, agent_set: dict[str, str]
) -> bool:
    """An ``accepted`` turn with no message id: find its message by the
    room and ``client_request_id``. None: delete the turn (False). Found:
    set its id and memory text, as ``accept``'s ``_write_message`` does."""

    turn = host.turn
    found = await recovery.find_message(turn.room_id, turn.client_request_id)
    message_id = found.get("message_id") if found is not None else None
    if not isinstance(message_id, str) or not message_id:
        if not await host.deps.store.delete(turn.turn_id, turn.state_version):
            raise TurnWriteConflict
        return False
    record = await host.deps.get_user_message(message_id)
    if record is None:
        raise RuntimeError("the turn's stored message cannot be read")
    await host.task.write(
        {
            "user_message_id": message_id,
            "memory_user_text": memory_user_text(record, agent_set),
            "updated_at": host.clock.now(),
        }
    )
    return True


async def _run_started(host: ChatTurnHost) -> bool:
    rows = await host.deps.frames.turn_rows(host.turn)
    return any(
        isinstance(row.get("payload_public"), dict)
        and row["payload_public"].get("type") == "run_started"
        for row in rows
    )


async def _terminal_status(host: ChatTurnHost, recovery: RecoveryDeps) -> str | None:
    """The terminal processing status the room log holds for the turn's
    message, if any (``UnstartedSendSweep`` may have written one)."""

    turn = host.turn
    if turn.user_message_id is None:
        return None
    for status in TERMINAL_MESSAGE_STATUSES:
        if await recovery.statuses.has_status(
            turn.room_id, turn.user_message_id, (status,)
        ):
            return status
    return None


async def _end_unstarted(
    host: ChatTurnHost, recovery: RecoveryDeps, cause: CancelCause | None
) -> None:
    """A turn with no ``run_started``: the status already in the log, or a
    failed start (a canceled one with a cancel intent)."""

    host.task.begin_cancel()
    logged = await _terminal_status(host, recovery)
    if logged is not None:
        await host.task.write(
            {"status": logged, "reason": None, "updated_at": host.clock.now()}
        )
        logger.emit(E.CHAT_TURN_ENDED, turn_id=log_id(host.turn.turn_id), status=logged)
        return
    await end_unstarted(host, "canceled" if cause is not None else "failed")
    logger.emit(
        E.CHAT_TURN_ENDED,
        turn_id=log_id(host.turn.turn_id),
        status=host.turn.status,
        reason=host.turn.reason,
    )


# -- the frameless end -------------------------------------------------------------


async def end_frameless(
    host: ChatTurnHost, recovery: RecoveryDeps, *, cause: str, room_exists: bool
) -> None:
    """End the turn ``failed`` ``interrupted`` with no run frame (2.2, O4).

    Where the room exists and its log has no terminal processing status
    for the message, one ``failed`` status is tried first, best effort, so
    the message does not stay ``processing`` after a reload.
    """

    turn = host.turn
    if room_exists and turn.user_message_id is not None:
        try:
            if await _terminal_status(host, recovery) is None:
                await room_status(host, "failed")
        except Exception as exc:
            logger.emit(
                E.CHAT_TURN_FAILED,
                turn_id=log_id(turn.turn_id),
                error_class=type(exc).__name__,
                stage="frameless_status",
            )
    await host.task.write(
        {"status": "failed", "reason": "interrupted", "updated_at": host.clock.now()}
    )
    logger.emit(E.CHAT_TURN_ENDED_FRAMELESS, turn_id=log_id(turn.turn_id), cause=cause)


async def end_at_cap(
    task: TurnTask, notes: TurnNotes, deps: TurnDeps, recovery: RecoveryDeps
) -> None:
    """The attempt after the cap: cancel the open Steps, best effort, then
    the frameless end, so the room accepts its next send (O4)."""

    host = ChatTurnHost(task, notes, deps)
    task.begin_cancel()
    try:
        room_exists = await deps.get_room(task.turn.room_id) is not None
    except Exception as exc:
        logger.emit(
            E.CHAT_TURN_FAILED,
            turn_id=log_id(task.turn.turn_id),
            error_class=type(exc).__name__,
            stage="frameless_room",
        )
        room_exists = False
    await host.close_open_steps()
    await end_frameless(host, recovery, cause="cap", room_exists=room_exists)


# -- the triggers ------------------------------------------------------------------


class Hold:
    """One hold of a turn in the live set, released once."""

    def __init__(self, live: LiveTurns, turn_id: str) -> None:
        self._held = live.hold(turn_id)
        self._held.__enter__()
        self._open = True

    def release(self) -> None:
        if self._open:
            self._open = False
            self._held.__exit__(None, None, None)


@dataclass
class _Attempts:
    count: int
    first_at: datetime


Launch = Callable[[ChatTurn, Hold, Body, Trigger], None]


class Recoveries:
    """The recovery triggers' shared state, and the periodic pass."""

    def __init__(
        self,
        *,
        store: MongoChatTurnStore,
        live: LiveTurns,
        driver_id: str,
        interval_seconds: float,
        ran_here: set[str],
        now: Callable[[], datetime],
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._store = store
        self._live = live
        self._driver_id = driver_id
        self._interval = interval_seconds
        self._ran_here = ran_here
        self._now = now
        self._sleep = sleep
        self._launch: Launch | None = None
        self.closing = False
        # One cancel slot per held turn without a task: the cause, or None.
        self.slots: dict[str, CancelCause | None] = {}
        self._attempts: dict[str, _Attempts] = {}
        self._called_back: set[str] = set()
        self._pass: asyncio.Task[None] | None = None
        self._checks: set[asyncio.Task[None]] = set()

    def bind(self, launch: Launch) -> None:
        self._launch = launch

    # -- startup and shutdown --------------------------------------------------------

    def start(self) -> None:
        """Start the pass; its first run is now, then every interval."""

        if self._pass is None and not self.closing:
            self._pass = traced_create_task(self._passes(), name="chat-recovery-pass")

    async def stop(self) -> None:
        """Refuse every later trigger, then stop the pass and the checks."""

        self.closing = True
        tasks = {*self._checks}
        if self._pass is not None:
            tasks.add(self._pass)
        for running in tasks:
            running.cancel()
        if tasks:
            await asyncio.wait(tasks)

    # -- selection -------------------------------------------------------------------

    def take(self, turn_id: str, cause: CancelCause | None = None) -> Hold | None:
        """Hold a turn and its slot, synchronously, or None when closing or
        already held."""

        if self.closing or turn_id in self._live:
            return None
        hold = Hold(self._live, turn_id)
        self.slots[turn_id] = cause
        return hold

    async def claim_and_launch(
        self, turn: ChatTurn, hold: Hold, trigger: Trigger
    ) -> bool:
        """Claim the turn for this start, then start its runner. A lost
        claim, a failed one, or ``aclose`` meanwhile releases the hold."""

        turn_id = turn.turn_id
        try:
            claimed = await self._store.claim(turn, self._driver_id, self._now())
        except BaseException:
            self._release(turn_id, hold)
            raise
        if claimed is None or self.closing or self._launch is None:
            self._release(turn_id, hold)
            return False
        body: Body = "cap" if self._at_cap(turn_id) else "recover"
        self._launch(claimed, hold, body, trigger)
        return True

    def _release(self, turn_id: str, hold: Hold) -> None:
        self.slots.pop(turn_id, None)
        hold.release()

    # -- a runner's end --------------------------------------------------------------

    def runner_ended(
        self,
        turn_id: str,
        finished: asyncio.Task[None],
        hold: Hold,
        task: TurnTask,
        trigger: str,
    ) -> None:
        """After a runner: read the stored turn and, if it is still open,
        count the attempt and recover it once from here (the hold is handed
        over); a cancelled runner or ``aclose`` releases the hold."""

        if finished.cancelled() or self.closing:
            hold.release()
            return
        error = finished.exception()
        # The turn stays held with no task until the check below hands it
        # over or releases it: its slot takes a cancel meanwhile (plan 2.3).
        # The task's cause even when its runner took it (``begin_cancel``)
        # and then failed: the turn is still open, and the cancel goes on.
        carried = task.cancel_cause
        self.slots[turn_id] = carried
        check = traced_create_task(
            self._after(
                turn_id,
                hold,
                error,
                trigger,
                carried=carried is not None,
                fresh=carried is not None and not task.started_with_cause,
            ),
            name=f"chat-turn-check:{turn_id}",
        )
        self._checks.add(check)
        check.add_done_callback(self._checks.discard)

    async def _after(
        self,
        turn_id: str,
        hold: Hold,
        error: BaseException | None,
        trigger: str,
        *,
        carried: bool,
        fresh: bool,
    ) -> None:
        handed = False
        try:
            stored = await self._store.get(turn_id)
            if stored is None or stored.status not in OPEN_TURN_STATUSES:
                self.forget(turn_id)
                return
            attempt = self._count(turn_id)
            if trigger != "accept":
                logger.emit(
                    E.CHAT_TURN_RECOVERY_FAILED,
                    turn_id=log_id(turn_id),
                    error_class=(
                        type(error).__name__ if error is not None else "TurnLeftOpen"
                    ),
                    attempt=attempt,
                )
            if self.closing:
                return
            # Once per turn from here, unless a cancel is new: asked of the
            # runner after its launch, or reaching the slot during this
            # check. A cause the runner was launched with does not count, or
            # a recovery that cannot apply it relaunches at once.
            arrived = fresh or (not carried and self.slots.get(turn_id) is not None)
            if turn_id in self._called_back and not arrived:
                return
            self._called_back.add(turn_id)
            handed = True
            await self.claim_and_launch(stored, hold, "done_callback")
        except Exception as exc:
            logger.emit(
                E.CHAT_TURN_FAILED,
                turn_id=log_id(turn_id),
                error_class=type(exc).__name__,
                stage="recovery_check",
            )
        finally:
            if not handed:
                self._release(turn_id, hold)

    def _count(self, turn_id: str) -> int:
        attempts = self._attempts.get(turn_id)
        if attempts is None:
            attempts = self._attempts[turn_id] = _Attempts(0, self._now())
        attempts.count += 1
        return attempts.count

    def _at_cap(self, turn_id: str) -> bool:
        attempts = self._attempts.get(turn_id)
        return (
            attempts is not None
            and attempts.count >= CAP_ATTEMPTS
            and (self._now() - attempts.first_at).total_seconds() >= CAP_SECONDS
        )

    def forget(self, turn_id: str) -> None:
        """Drop a turn that ended from every in-memory set."""

        self._attempts.pop(turn_id, None)
        self._called_back.discard(turn_id)
        self._ran_here.discard(turn_id)
        self.slots.pop(turn_id, None)

    # -- the pass --------------------------------------------------------------------

    async def _passes(self) -> None:
        while True:
            try:
                await self.pass_once()
            except Exception as exc:
                logger.emit(E.CHAT_RECOVERY_PASS_FAILED, error_class=type(exc).__name__)
            await self._sleep(min(self._interval, MAX_PASS_SECONDS))

    async def pass_once(self) -> None:
        """Read every open turn, paged to the end, and recover each one not
        held here and not held back. MongoDB only until a turn is selected."""

        after: str | None = None
        while not self.closing:
            page = await self._store.open_page(after, PAGE_SIZE)
            for document in page:
                if self.closing:
                    return
                await self._consider(document)
            if len(page) < PAGE_SIZE:
                return
            after = str(page[-1].get("turn_id"))

    async def _consider(self, document: dict[str, Any]) -> None:
        turn_id = document.get("turn_id")
        if not isinstance(turn_id, str) or turn_id in self._live:
            return
        try:
            turn = ChatTurn.model_validate(document)
        except ValidationError:
            await self._invalid(turn_id)
            return
        if self._held_back(turn):
            return
        hold = self.take(turn_id)
        if hold is None:
            return
        await self.claim_and_launch(turn, hold, "pass")

    async def _invalid(self, turn_id: str) -> None:
        """A stored turn that does not validate: a failed attempt; at the
        cap, the raw frameless end."""

        attempt = self._count(turn_id)
        logger.emit(
            E.CHAT_TURN_RECOVERY_FAILED,
            turn_id=log_id(turn_id),
            error_class="ValidationError",
            attempt=attempt,
        )
        if not self._at_cap(turn_id):
            return
        if await self._store.end_frameless_raw(turn_id, self._now()):
            logger.emit(
                E.CHAT_TURN_ENDED_FRAMELESS, turn_id=log_id(turn_id), cause="invalid"
            )
        self.forget(turn_id)

    def _held_back(self, turn: ChatTurn) -> bool:
        if turn.driver_id != self._driver_id or turn.turn_id in self._attempts:
            return False
        age = self._now() - turn.updated_at
        limit = min(2 * self._interval, MAX_HOLD_BACK_SECONDS)
        return age < timedelta(seconds=limit)


__all__ = [
    "CAP_ATTEMPTS",
    "CAP_SECONDS",
    "Hold",
    "MAX_PASS_SECONDS",
    "Recoveries",
    "RecoveryDeps",
    "TERMINAL_MESSAGE_STATUSES",
    "end_at_cap",
    "end_frameless",
    "recover_turn",
]
