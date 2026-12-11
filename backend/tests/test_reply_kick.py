"""The reply's kick runner: its bounds, its key and its tail (plan 4.5, test 14)."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from execution.orchestrator.a2a_runtime import follow_up
from execution.orchestrator.a2a_runtime.follow_up import ReplyKick


class Continuation:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.release = asyncio.Event()
        self.running = 0
        self.most = 0
        self.sent: list[str] = []
        self.error = error

    async def recover_call(self, *, call_record_id: str) -> str:
        self.running += 1
        self.most = max(self.most, self.running)
        try:
            await self.release.wait()
            self.sent.append(call_record_id)
            if self.error is not None:
                raise self.error
            return "working"
        finally:
            self.running -= 1


class Ledger:
    def __init__(
        self, state: str = "working", continuation_state: str | None = "accepted"
    ):
        self.call = SimpleNamespace(state=state, continuation_state=continuation_state)

    async def load_by_record_id(self, _call_record_id: str):
        return self.call


class FollowUps:
    def __init__(self) -> None:
        self.started: list[tuple[str, str]] = []

    def start(self, call_record_id, *, answered_interaction_id, wake) -> None:
        self.started.append((call_record_id, answered_interaction_id))


class Wakes:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def __call__(self, call_record_id, *, answered_interaction_id):
        self.calls.append((call_record_id, answered_interaction_id))


async def _settle(kick: ReplyKick) -> None:
    while kick._tasks:
        await asyncio.gather(*kick._tasks.values(), return_exceptions=True)


@pytest.mark.asyncio
async def test_sixteen_send_at_once_and_the_seventeenth_waits():
    continuation = Continuation()
    kick = ReplyKick(continuation=continuation, call_ledger=Ledger(), follow_ups=None)
    wake = Wakes()

    for index in range(17):
        assert kick.start(
            f"call-{index}", command_id="command", question_id="q", wake=wake
        )
    for _ in range(5):
        await asyncio.sleep(0)

    assert continuation.running == 16
    continuation.release.set()
    await _settle(kick)

    assert continuation.most == 16
    assert sorted(continuation.sent) == sorted(f"call-{i}" for i in range(17))
    assert len(wake.calls) == 17


@pytest.mark.asyncio
async def test_a_kick_for_a_queued_command_is_skipped(caplog):
    continuation = Continuation()
    kick = ReplyKick(continuation=continuation, call_ledger=Ledger(), follow_ups=None)
    wake = Wakes()

    assert kick.start("call-1", command_id="c-1", question_id="q", wake=wake)
    with caplog.at_level(logging.INFO):
        assert not kick.start("call-1", command_id="c-1", question_id="q", wake=wake)
    # Another reply's command on the same call gets its own kick.
    assert kick.start("call-1", command_id="c-2", question_id="q", wake=wake)

    assert "reply_kick_skipped" in caplog.text
    continuation.release.set()
    await _settle(kick)
    assert continuation.sent == ["call-1", "call-1"]


@pytest.mark.asyncio
async def test_past_the_queue_bound_a_kick_is_skipped(monkeypatch):
    monkeypatch.setattr(follow_up, "MAX_QUEUED_KICKS", 3)
    continuation = Continuation()
    kick = ReplyKick(continuation=continuation, call_ledger=Ledger(), follow_ups=None)
    wake = Wakes()

    started = [
        kick.start(f"call-{i}", command_id="c", question_id="q", wake=wake)
        for i in range(4)
    ]

    assert started == [True, True, True, False]
    continuation.release.set()
    await _settle(kick)
    assert len(continuation.sent) == 3


@pytest.mark.asyncio
async def test_a_failed_send_is_logged_and_the_wake_still_runs(caplog):
    continuation = Continuation(error=ValueError("taken row"))
    continuation.release.set()
    kick = ReplyKick(continuation=continuation, call_ledger=Ledger(), follow_ups=None)
    wake = Wakes()

    with caplog.at_level(logging.WARNING):
        kick.start("call-1", command_id="c", question_id="q-1", wake=wake)
        await _settle(kick)

    assert "reply_kick_failed" in caplog.text
    assert wake.calls == [("call-1", "q-1")]


@pytest.mark.asyncio
async def test_an_acknowledged_reply_gets_the_follow_up_with_the_wake():
    continuation = Continuation()
    continuation.release.set()
    follow_ups = FollowUps()
    kick = ReplyKick(
        continuation=continuation, call_ledger=Ledger(), follow_ups=follow_ups
    )

    kick.start("call-1", command_id="c", question_id="q-1", wake=Wakes())
    await _settle(kick)

    assert follow_ups.started == [("call-1", "q-1")]


@pytest.mark.asyncio
async def test_a_reply_not_acknowledged_gets_no_follow_up():
    continuation = Continuation()
    continuation.release.set()
    follow_ups = FollowUps()
    kick = ReplyKick(
        continuation=continuation,
        call_ledger=Ledger(state="input_required", continuation_state=None),
        follow_ups=follow_ups,
    )

    kick.start("call-1", command_id="c", question_id="q-1", wake=Wakes())
    await _settle(kick)

    assert follow_ups.started == []


@pytest.mark.asyncio
async def test_close_cancels_the_kicks_and_starts_no_more():
    continuation = Continuation()
    kick = ReplyKick(continuation=continuation, call_ledger=Ledger(), follow_ups=None)
    wake = Wakes()
    kick.start("call-1", command_id="c", question_id="q", wake=wake)
    await asyncio.sleep(0)

    kick.close()
    await _settle(kick)

    assert continuation.sent == []
    assert wake.calls == []
    assert not kick.start("call-2", command_id="c", question_id="q", wake=wake)
