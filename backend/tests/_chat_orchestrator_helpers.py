"""Shared test helpers for the bundled orchestrator's package.

No pytest-timeout is installed and the backend job stops at 15 minutes, so
every test of the client, the task and the frame writer runs under a
5-second limit of the loop's real time (``five_second_limit``). The fixture
wraps the test coroutine itself: pytest-asyncio runs a fixture's setup and
the test in separate tasks, so a fixture's own ``async with
asyncio.timeout(5)`` would not bound the test.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import logging
from datetime import UTC, datetime

import pytest

from chat.orchestrator.turns import ChatTurn

NOW = datetime(2030, 1, 1, 12, tzinfo=UTC)
TEST_TIME_LIMIT_SECONDS = 5


@pytest.fixture(autouse=True)
def five_second_limit(request, monkeypatch):
    test = request.node.obj
    if not inspect.iscoroutinefunction(test):
        return

    @functools.wraps(test)
    async def limited(*args, **kwargs):
        async with asyncio.timeout(TEST_TIME_LIMIT_SECONDS):
            return await test(*args, **kwargs)

    monkeypatch.setattr(request.node, "obj", limited)


class _Sleeper:
    __slots__ = ("future", "wake_at")

    def __init__(self, wake_at: float, future: asyncio.Future[None]) -> None:
        self.wake_at = wake_at
        self.future = future


class ManualClock:
    """A monotonic clock that moves only when the test moves it.

    ``sleep`` parks until the test advances past the sleeper's wake time; a
    cancelled sleeper is dropped. A test waits for ``parked(n)`` before it
    advances, so a sleeper never computes its wake time after the advance.
    """

    def __init__(self, now: float = 0.0) -> None:
        self.now = now
        self._sleepers: list[_Sleeper] = []
        self._changed = asyncio.Event()

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        future = asyncio.get_running_loop().create_future()
        sleeper = _Sleeper(self.now + max(0.0, seconds), future)
        self._sleepers.append(sleeper)
        self._changed.set()
        try:
            await future
        finally:
            if sleeper in self._sleepers:
                self._sleepers.remove(sleeper)

    @property
    def parked_count(self) -> int:
        return len(self._sleepers)

    async def parked(self, count: int) -> None:
        """Wait until ``count`` sleepers are parked and not yet woken."""
        while len(self._sleepers) < count:
            self._changed.clear()
            await self._changed.wait()

    def advance_to_next(self) -> float:
        """Move to the earliest wake time and wake every sleeper due by then."""
        wake_at = min(sleeper.wake_at for sleeper in self._sleepers)
        self.now = max(self.now, wake_at)
        for sleeper in [s for s in self._sleepers if s.wake_at <= self.now]:
            self._sleepers.remove(sleeper)
            if not sleeper.future.done():
                sleeper.future.set_result(None)
        return self.now


async def advance_until_done(
    clock: ManualClock, task: asyncio.Future, *, sleepers: int
) -> None:
    """Advance ``clock`` each time ``sleepers`` are parked, until ``task`` ends."""
    while not task.done():
        parked = asyncio.ensure_future(clock.parked(sleepers))
        try:
            await asyncio.wait({task, parked}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            parked.cancel()
            await asyncio.wait({parked})
        if not task.done() and clock.parked_count >= sleepers:
            clock.advance_to_next()


async def until(condition, *, passes: int = 1000) -> None:
    """Let the loop run until ``condition()`` holds."""
    for _ in range(passes):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition never held")


class InstantWaits:
    """A caller's waits whose ``sleep`` records and moves the clock at once."""

    def __init__(self, clock: ManualClock) -> None:
        self.clock = clock
        self.slept: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.clock.now += seconds

    async def wait(self, awaitable):
        return await awaitable


def make_turn(**overrides) -> ChatTurn:
    values = {
        "turn_id": "turn_" + "0" * 31 + "1",
        "room_id": "room-1",
        "room_epoch": 1,
        "user_message_id": "user-1",
        "client_request_id": "request-1",
        "mode": "supervisor",
        "profile": "ultimate",
        "status": "running",
        "state_version": 0,
        "created_at": NOW,
        "updated_at": NOW,
    }
    values.update(overrides)
    return ChatTurn.model_validate(values)


def events(caplog, name: str) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.getMessage() == name]


def pending_tasks() -> set[asyncio.Task]:
    current = asyncio.current_task()
    return {
        task for task in asyncio.all_tasks() if task is not current and not task.done()
    }
