"""The one writer of an open chat turn, and the process's live set.

A ``TurnTask`` owns one open turn in this process. Everyone else only
enqueues messages; the task applies them, in order, while it waits, and is
the only code that writes the turn, but for its ``cancel_requested``: that
field's one writer is the store's ``request_cancel``, and the task's
``replace`` never writes it.
"""

from __future__ import annotations

import asyncio
import inspect
from collections import Counter
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from typing import Any, TypeVar

from chat.orchestrator.repository import MongoChatTurnStore
from chat.orchestrator.turns import OPEN_TURN_STATUSES, CancelCause, ChatTurn
from common.observability import events as E
from common.observability import log_id
from common.utils.logger import get_logger
from common.utils.time import utcnow

logger = get_logger(__name__)

T = TypeVar("T")

# The reason a canceled turn ends with.
CANCEL_REASON = "cancellation requested"


class TurnCanceled(Exception):
    """The turn's cancel ended a wait; the driver then calls ``begin_cancel``."""


class TurnWriteConflict(Exception):
    """The turn's write lost its version check: another writer exists."""


class _CancelNote:
    __slots__ = ()

    def __repr__(self) -> str:
        return "<cancel note>"


_CANCEL_NOTE = _CancelNote()


class TurnCancelSignal:
    """The cancel as the model loop sees it: ``cancelled`` and ``wait()``."""

    def __init__(self) -> None:
        self._event = asyncio.Event()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    async def wait(self) -> None:
        await self._event.wait()

    def set(self) -> None:
        self._event.set()


def _close(awaitable: Awaitable[Any]) -> None:
    """Close an unstarted coroutine, so it never runs and never warns."""

    if inspect.iscoroutine(awaitable):
        awaitable.close()


class CardState:
    """A card's in-memory answer state (B5 plan 4.8): the answers in flight,
    an event set when none is, the task's closing flag and the port's
    canceling flag. One backend process runs the turn, so memory is enough.
    Each round of a question is its own card, with its own state."""

    __slots__ = (
        "canceling",
        "closing",
        "inflight",
        "pin",
        "pin_texts",
        "pin_unknown",
        "zero",
    )

    def __init__(self) -> None:
        self.inflight = 0
        self.zero = asyncio.Event()
        self.zero.set()
        # Set by the task when it closes the card; never cleared.
        self.closing = False
        # Set by the port while it asks for the card's cancel.
        self.canceling = False
        # The mapped answer of an attempt whose delivery is unclear, and
        # whether an earlier attempt's fate is unknown (a recovered card).
        self.pin: object | None = None
        self.pin_texts: dict[str, str] | None = None
        self.pin_unknown = False


class TurnTask:
    def __init__(
        self,
        turn: ChatTurn,
        store: MongoChatTurnStore,
        apply: Callable[[object], None],
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._turn = turn
        self._store = store
        self._apply = apply
        self._sleep = sleep
        self._queue: asyncio.Queue[object] = asyncio.Queue()
        self._get: asyncio.Task[object] | None = None
        self._waiting = False
        self._cancel_pending = False
        self._cancel_handled = False
        self._cancel_cause: CancelCause | None = None
        self.cancel_signal = TurnCancelSignal()
        self._cards: dict[tuple[str, int], CardState] = {}

    @property
    def turn(self) -> ChatTurn:
        return self._turn

    # -- the mailbox -----------------------------------------------------------------

    def enqueue(self, message: object) -> None:
        self._queue.put_nowait(message)

    def cancel(self, cause: CancelCause = "user_requested") -> None:
        """Ask the turn to cancel; the first cause is kept."""

        if self._cancel_cause is None:
            self._cancel_cause = cause
        self.enqueue(_CANCEL_NOTE)
        self.cancel_signal.set()

    @property
    def cancel_cause(self) -> CancelCause | None:
        """The cause of a cancel asked of this task, handled or not."""

        return self._cancel_cause

    @property
    def pending_cause(self) -> CancelCause | None:
        """The cause of a cancel not yet handled, queued or applied."""

        return None if self._cancel_handled else self._cancel_cause

    @property
    def cancel_handled(self) -> bool:
        return self._cancel_handled

    def card(self, interaction_id: str, round_: int) -> CardState:
        """The answer state of the card for ``interaction_id`` at ``round_``,
        made on first use."""

        key = (interaction_id, round_)
        state = self._cards.get(key)
        if state is None:
            state = self._cards[key] = CardState()
        return state

    async def close_card(self, interaction_id: str, round_: int) -> None:
        """Set the card's closing flag and wait until no answer is in
        flight. The wait is not through ``wait``, so a cancel meanwhile
        stays in the mailbox (plan 4.8, "Closing flag")."""

        state = self.card(interaction_id, round_)
        state.closing = True
        if state.inflight:
            await state.zero.wait()

    def begin_cancel(self) -> None:
        """Mark the cancel handled: later waits run to their end."""

        self._cancel_handled = True

    def drain(self) -> None:
        """Apply every queued message in order, without awaiting."""

        get = self._get
        if get is not None and get.done():
            self._take(get)
        while True:
            try:
                message = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            self._apply_message(message)

    def _mailbox_get(self) -> asyncio.Task[object]:
        if self._get is None:
            self._get = asyncio.ensure_future(self._queue.get())
        return self._get

    def _take(self, get: asyncio.Task[object]) -> None:
        """Take a finished read's message, start the next read, then apply,
        so a raising ``apply`` never leaves a consumed read behind."""

        message = get.result()
        self._get = asyncio.ensure_future(self._queue.get())
        self._apply_message(message)

    def _apply_message(self, message: object) -> None:
        if message is _CANCEL_NOTE:
            self._cancel_pending = True
            return
        self._apply(message)

    def _cancel_raises(self) -> bool:
        return self._cancel_pending and not self._cancel_handled

    # -- waits -----------------------------------------------------------------------

    async def sleep(self, seconds: float) -> None:
        await self.wait(self._sleep(seconds))

    async def wait(self, awaitable: Awaitable[T]) -> T:
        """Await ``awaitable`` while applying the mailbox.

        Raises ``TurnCanceled`` when a cancel is pending, before anything
        starts or as soon as the cancel note is applied. A result that is
        ready when the note is applied is still returned.
        """

        if self._waiting:
            _close(awaitable)
            raise RuntimeError("a turn task runs one wait at a time")
        self._waiting = True
        try:
            try:
                self.drain()
            except BaseException:
                _close(awaitable)
                raise
            if self._cancel_raises():
                _close(awaitable)
                raise TurnCanceled
            return await self._race(asyncio.ensure_future(awaitable))
        finally:
            self._waiting = False

    async def _race(self, inner: asyncio.Future[T]) -> T:
        finished = False
        try:
            while True:
                get = self._mailbox_get()
                await asyncio.wait({inner, get}, return_when=asyncio.FIRST_COMPLETED)
                if get.done():
                    self._take(get)
                if inner.done():
                    finished = True
                    if inner.cancelled():
                        raise asyncio.CancelledError
                    return inner.result()
                if self._cancel_raises():
                    raise TurnCanceled
        finally:
            if not finished:
                inner.cancel()
                await asyncio.wait({inner})
                if not inner.cancelled():
                    # Retrieved and dropped: the original exit stands.
                    inner.exception()

    # -- writes ----------------------------------------------------------------------

    async def write(self, change: dict[str, Any]) -> ChatTurn:
        """Write the turn with ``change``; adopt the copy only on success."""

        expected = self._turn.state_version
        new = ChatTurn.model_validate(
            {**self._turn.model_dump(), **change, "state_version": expected + 1}
        )
        if not await self._store.replace(new, expected):
            raise TurnWriteConflict
        self._turn = new
        return new

    # -- the run ---------------------------------------------------------------------

    async def run(self, body: Callable[[], Awaitable[None]]) -> None:
        """Run the turn's body, then end the task's mailbox read.

        A message enqueued after the body's last wait is not applied: the
        task has ended, and its owner reads the stored turn instead.
        """

        try:
            await body()
        except TurnWriteConflict:
            await self._fail_after_conflict()
        finally:
            get, self._get = self._get, None
            if get is not None:
                get.cancel()
                await asyncio.wait({get})

    async def _fail_after_conflict(self) -> None:
        """Another writer changed the turn: fail it if it is still open.

        A turn with a loop state is left open (O8), marked ``left_open_at``
        best effort: a conflict in the middle of a turn can leave an
        attempt, public text or open tool entries, which recovery closes in
        the room's order.
        """

        turn_id = self._turn.turn_id
        logger.emit(E.CHAT_TURN_WRITE_CONFLICT, turn_id=log_id(turn_id))
        stored = await self._store.get(turn_id)
        if stored is None or stored.status not in OPEN_TURN_STATUSES:
            return
        if stored.loop_state is not None:
            await mark_left_open(self._store, stored)
            return
        failed = ChatTurn.model_validate(
            {
                **stored.model_dump(),
                "status": "failed",
                "reason": "internal_error",
                "state_version": stored.state_version + 1,
                "updated_at": utcnow(),
            }
        )
        if not await self._store.replace(failed, stored.state_version):
            # Recovery owns the turn now.
            logger.emit(E.CHAT_TURN_WRITE_CONFLICT, turn_id=log_id(turn_id))
            return
        self._turn = failed


async def mark_left_open(store: MongoChatTurnStore, turn: ChatTurn) -> None:
    """Set ``left_open_at`` on ``turn`` if it is unchanged, best effort.

    Recovery then closes the turn instead of resuming it. A failed or lost
    write is logged; the in-memory ``ran_here`` set still holds the turn.
    """

    if turn.left_open_at is not None:
        return
    try:
        marked = ChatTurn.model_validate(
            {
                **turn.model_dump(),
                "left_open_at": utcnow(),
                "state_version": turn.state_version + 1,
            }
        )
        written = await store.replace(marked, turn.state_version)
    except Exception as exc:
        logger.emit(
            E.CHAT_TURN_FAILED,
            turn_id=log_id(turn.turn_id),
            error_class=type(exc).__name__,
            stage="left_open",
        )
        return
    if not written:
        logger.emit(E.CHAT_TURN_WRITE_CONFLICT, turn_id=log_id(turn.turn_id))


class LiveTurns:
    """The turns this process runs: a count of holds per turn id."""

    def __init__(self) -> None:
        self._holds: Counter[str] = Counter()

    @contextmanager
    def hold(self, turn_id: str) -> Generator[None]:
        self._holds[turn_id] += 1
        try:
            yield
        finally:
            self._holds[turn_id] -= 1
            if self._holds[turn_id] <= 0:
                del self._holds[turn_id]

    def __contains__(self, turn_id: object) -> bool:
        return turn_id in self._holds


__all__ = [
    "CANCEL_REASON",
    "CancelCause",
    "CardState",
    "LiveTurns",
    "TurnCancelSignal",
    "TurnCanceled",
    "TurnTask",
    "TurnWriteConflict",
    "mark_left_open",
]
