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


class _AnyCommand:
    """Equal to every command id: the call holds the kick's own command."""

    def __eq__(self, other: object) -> bool:
        return True

    __hash__ = None  # type: ignore[assignment]


class Ledger:
    """The call holds the reply's command, unsent, until ``sent_by`` sent it;
    then it reads ``state`` and ``continuation_state``."""

    def __init__(
        self,
        sent_by: Continuation,
        state: str = "working",
        continuation_state: str | None = "accepted",
    ):
        self.sent_by = sent_by
        self.call = SimpleNamespace(state=state, continuation_state=continuation_state)
        self.pending = SimpleNamespace(
            state="resuming",
            continuation_state="pending",
            continuation_command=SimpleNamespace(command_id=_AnyCommand()),
        )

    async def load_by_record_id(self, call_record_id: str):
        if call_record_id in self.sent_by.sent:
            return self.call
        return self.pending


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
    kick = ReplyKick(
        continuation=continuation, call_ledger=Ledger(continuation), follow_ups=None
    )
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
    ledger = Ledger(continuation)
    # Each command is the call's pending one when its kick runs.
    ledger.call = ledger.pending
    kick = ReplyKick(continuation=continuation, call_ledger=ledger, follow_ups=None)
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
    kick = ReplyKick(
        continuation=continuation, call_ledger=Ledger(continuation), follow_ups=None
    )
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
    kick = ReplyKick(
        continuation=continuation, call_ledger=Ledger(continuation), follow_ups=None
    )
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
        continuation=continuation,
        call_ledger=Ledger(continuation),
        follow_ups=follow_ups,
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
        call_ledger=Ledger(
            continuation, state="input_required", continuation_state=None
        ),
        follow_ups=follow_ups,
    )

    kick.start("call-1", command_id="c", question_id="q-1", wake=Wakes())
    await _settle(kick)

    assert follow_ups.started == []


@pytest.mark.asyncio
async def test_close_cancels_the_kicks_and_starts_no_more():
    continuation = Continuation()
    kick = ReplyKick(
        continuation=continuation, call_ledger=Ledger(continuation), follow_ups=None
    )
    wake = Wakes()
    kick.start("call-1", command_id="c", question_id="q", wake=wake)
    await asyncio.sleep(0)

    kick.close()
    await _settle(kick)

    assert continuation.sent == []
    assert wake.calls == []
    assert not kick.start("call-2", command_id="c", question_id="q", wake=wake)


@pytest.mark.asyncio
async def test_a_kick_whose_command_was_already_sent_does_nothing(caplog):
    continuation = Continuation()
    continuation.release.set()
    ledger = Ledger(continuation)
    ledger.pending = SimpleNamespace(
        state="working",
        continuation_state="delivery_uncertain",
        continuation_command=SimpleNamespace(command_id="c"),
    )
    wake = Wakes()
    kick = ReplyKick(continuation=continuation, call_ledger=ledger, follow_ups=None)

    with caplog.at_level(logging.INFO):
        kick.start("call-1", command_id="c", question_id="q", wake=wake)
        await _settle(kick)

    assert continuation.sent == []
    # The wake still runs: recovery's send may have landed.
    assert wake.calls == [("call-1", "q")]
    assert "reply_kick_skipped" in caplog.text
