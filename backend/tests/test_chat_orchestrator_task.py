"""The one writer of a chat turn: its mailbox, its waits, its writes."""

from __future__ import annotations

import asyncio
import gc
import warnings
from datetime import UTC, datetime

import httpx
import pytest

from chat.orchestrator.client import ClientApi
from chat.orchestrator.repository import MongoChatTurnStore
from chat.orchestrator.task import (
    LiveTurns,
    TurnCanceled,
    TurnTask,
    TurnWriteConflict,
)
from tests._chat_orchestrator_helpers import (
    ManualClock,
    events,
    five_second_limit,  # noqa: F401
    make_turn,
    pending_tasks,
    until,
)
from tests.fakes.mongo_collection import FakeMongo


async def _task(*, sleep=None, apply=None, turn=None):
    store = MongoChatTurnStore(FakeMongo())
    await store.ensure_indexes()
    record = await store.insert(turn or make_turn())
    applied: list[object] = []

    def record_message(message: object) -> None:
        applied.append(message)
        if apply is not None:
            apply(message)

    task = TurnTask(
        record,
        store,
        record_message,
        **({} if sleep is None else {"sleep": sleep}),
    )
    return task, store, applied


async def _stop(task: TurnTask) -> None:
    """End the task's life-long mailbox read, as ``run`` does when it ends."""

    async def nothing() -> None:
        return None

    await task.run(nothing)


# -- the mailbox ------------------------------------------------------------------


async def test_enqueued_messages_are_applied_in_order():
    task, _, applied = await _task()
    task.enqueue("a")
    task.enqueue("b")

    await task.wait(asyncio.sleep(0))
    assert applied == ["a", "b"]
    await _stop(task)


async def test_a_message_enqueued_during_a_sleep_is_applied_before_it_ends():
    clock = ManualClock()
    task, _, applied = await _task(sleep=clock.sleep)
    sleeping = asyncio.create_task(task.sleep(10))
    await clock.parked(1)

    task.enqueue("during")
    await until(lambda: applied == ["during"])
    assert not sleeping.done()
    clock.advance_to_next()
    await sleeping
    await _stop(task)


async def test_cancel_ends_a_sleep_and_a_wait_at_once():
    clock = ManualClock()
    task, _, _ = await _task(sleep=clock.sleep)
    sleeping = asyncio.create_task(task.sleep(10))
    await clock.parked(1)
    task.cancel()
    with pytest.raises(TurnCanceled):
        await sleeping
    assert clock.parked_count == 0

    second, _, _ = await _task()
    never = asyncio.get_running_loop().create_future()
    waiting = asyncio.create_task(second.wait(never))
    await asyncio.sleep(0)
    second.cancel()
    with pytest.raises(TurnCanceled):
        await waiting
    assert never.cancelled()
    await _stop(task)
    await _stop(second)


async def test_after_begin_cancel_a_sleep_runs_to_its_end_and_applies_messages():
    clock = ManualClock()
    task, _, applied = await _task(sleep=clock.sleep)
    task.cancel()
    with pytest.raises(TurnCanceled):
        await task.sleep(1)
    task.begin_cancel()

    sleeping = asyncio.create_task(task.sleep(5))
    await clock.parked(1)
    task.enqueue("late")
    await until(lambda: applied == ["late"])
    clock.advance_to_next()
    await sleeping
    assert task.cancel_signal.cancelled is True
    await _stop(task)


async def test_after_begin_cancel_a_sleep_does_not_spin(monkeypatch):
    clock = ManualClock()
    task, _, _ = await _task(sleep=clock.sleep)
    task.cancel()
    task.drain()
    task.begin_cancel()
    passes = 0
    original = asyncio.wait

    async def counting(fs, *args, **kwargs):
        nonlocal passes
        passes += 1
        return await original(fs, *args, **kwargs)

    monkeypatch.setattr(asyncio, "wait", counting)
    sleeping = asyncio.create_task(task.sleep(1))
    await clock.parked(1)
    for _ in range(50):
        await asyncio.sleep(0)
    clock.advance_to_next()
    await sleeping
    monkeypatch.undo()

    assert passes <= 2
    await _stop(task)


async def test_drain_applies_a_taken_message_before_the_queued_ones():
    task, _, applied = await _task()
    await task.wait(asyncio.sleep(0))
    task.enqueue("a")
    for _ in range(5):
        await asyncio.sleep(0)
    task.enqueue("b")
    task.enqueue("c")

    task.drain()
    assert applied == ["a", "b", "c"]
    task.drain()
    assert applied == ["a", "b", "c"]
    await _stop(task)


# -- the wait rules ---------------------------------------------------------------


async def test_a_wait_entered_with_a_cancel_pending_never_starts_its_coroutine():
    task, _, _ = await _task()
    started = False

    async def request() -> None:
        nonlocal started
        started = True

    task.cancel()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with pytest.raises(TurnCanceled):
            await task.wait(request())
        gc.collect()
    assert started is False
    assert not [w for w in caught if "never awaited" in str(w.message)]
    await _stop(task)


async def test_cancel_during_a_wait_cancels_and_awaits_the_inner_first():
    task, _, _ = await _task()
    entered = asyncio.Event()
    inner_ended = False

    async def attempt() -> None:
        nonlocal inner_ended
        entered.set()
        try:
            await asyncio.get_running_loop().create_future()
        finally:
            await asyncio.sleep(0)
            inner_ended = True

    waiting = asyncio.create_task(task.wait(attempt()))
    await entered.wait()
    task.cancel()
    with pytest.raises(TurnCanceled):
        await waiting
    assert inner_ended is True
    await _stop(task)
    assert pending_tasks() == set()


async def test_a_canceled_wait_on_a_shield_leaves_the_shielded_task_running():
    task, _, _ = await _task()
    release = asyncio.Event()
    probe = asyncio.create_task(release.wait())

    waiting = asyncio.create_task(task.wait(asyncio.shield(probe)))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(TurnCanceled):
        await waiting
    assert not probe.done()
    release.set()
    await probe
    await _stop(task)


async def test_a_result_and_a_cancel_in_one_pass_return_the_result():
    task, _, _ = await _task()

    async def answered() -> int:
        task.cancel()
        return 7

    assert await task.wait(answered()) == 7
    with pytest.raises(TurnCanceled):
        await task.wait(asyncio.sleep(0))
    await _stop(task)


async def test_apply_raising_cancels_the_inner_and_is_not_applied_again():
    def apply(message: object) -> None:
        if message == "boom":
            raise ValueError("bad message")

    task, _, applied = await _task(apply=apply)
    inner_cancelled = asyncio.Event()

    async def attempt() -> None:
        try:
            await asyncio.get_running_loop().create_future()
        except asyncio.CancelledError:
            inner_cancelled.set()
            raise

    waiting = asyncio.create_task(task.wait(attempt()))
    await asyncio.sleep(0)
    task.enqueue("boom")
    with pytest.raises(ValueError, match="bad message"):
        await waiting
    assert inner_cancelled.is_set()
    assert len(pending_tasks()) == 1  # the life-long mailbox read

    task.enqueue("next")
    await task.wait(asyncio.sleep(0))
    assert applied == ["boom", "next"]
    await _stop(task)
    assert pending_tasks() == set()


async def test_an_inner_error_on_cancel_does_not_replace_turn_canceled():
    task, _, _ = await _task()
    entered = asyncio.Event()

    async def attempt() -> None:
        entered.set()
        try:
            await asyncio.get_running_loop().create_future()
        except asyncio.CancelledError:
            raise RuntimeError("transport closed") from None

    waiting = asyncio.create_task(task.wait(attempt()))
    await entered.wait()
    task.cancel()
    with pytest.raises(TurnCanceled):
        await waiting
    await _stop(task)


async def test_a_shutdown_cancel_of_the_waiting_task_cancels_the_inner():
    task, _, _ = await _task()
    entered = asyncio.Event()
    inner_cancelled = False

    async def attempt() -> None:
        nonlocal inner_cancelled
        entered.set()
        try:
            await asyncio.get_running_loop().create_future()
        except asyncio.CancelledError:
            inner_cancelled = True
            raise

    waiting = asyncio.create_task(task.wait(attempt()))
    await entered.wait()
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert inner_cancelled is True
    await _stop(task)


async def test_an_inner_cancelled_on_its_own_raises_cancelled_error():
    task, _, _ = await _task()

    async def cancelled_by_itself() -> None:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await task.wait(cancelled_by_itself())
    await _stop(task)


async def test_a_second_concurrent_wait_is_refused_before_draining():
    task, _, applied = await _task()
    never = asyncio.get_running_loop().create_future()
    first = asyncio.create_task(task.wait(never))
    await asyncio.sleep(0)
    task.enqueue("a")
    started = False

    async def second_request() -> None:
        nonlocal started
        started = True

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with pytest.raises(RuntimeError):
            await task.wait(second_request())
        gc.collect()
    assert started is False
    assert not [w for w in caught if "never awaited" in str(w.message)]

    await until(lambda: applied == ["a"])
    task.enqueue("b")
    await until(lambda: applied == ["a", "b"])
    never.set_result("done")
    assert await first == "done"
    assert applied == ["a", "b"]
    await _stop(task)


# -- writes -----------------------------------------------------------------------


async def test_write_validates_the_new_copy_and_adopts_it_after_success():
    task, store, _ = await _task()
    changed = await task.write(
        {
            "status": "waiting",
            "updated_at": datetime(2030, 1, 1, 12, 0, 0, 616_500, tzinfo=UTC),
        }
    )

    assert changed.state_version == 1
    assert changed.updated_at.microsecond == 616_000
    assert task.turn == changed
    assert await store.get(changed.turn_id) == task.turn
    await _stop(task)


async def test_a_write_whose_store_call_raises_leaves_the_copy_and_ends_run():
    task, store, _ = await _task()
    before = task.turn
    store._turns.fail_update_one = OSError("connection reset")

    async def body() -> None:
        await task.write({"status": "waiting"})

    with pytest.raises(OSError):
        await task.run(body)
    assert task.turn == before


async def test_a_lost_write_raises_turn_write_conflict():
    task, store, _ = await _task()
    other = task.turn.model_copy(update={"status": "waiting", "state_version": 1})
    assert await store.replace(other, 0)

    with pytest.raises(TurnWriteConflict):
        await task.write({"status": "settling"})
    assert task.turn.state_version == 0
    await _stop(task)


async def test_run_fails_an_open_turn_after_a_lost_write(caplog):
    task, store, _ = await _task()
    other = task.turn.model_copy(update={"status": "waiting", "state_version": 1})
    assert await store.replace(other, 0)

    async def body() -> None:
        await task.write({"status": "settling"})

    await task.run(body)

    stored = await store.get(task.turn.turn_id)
    assert stored.status == "failed"
    assert stored.reason == "internal_error"
    assert stored.state_version == 2
    [record] = events(caplog, "chat_turn_write_conflict")
    assert record.turn_id == task.turn.turn_id
    assert pending_tasks() == set()


async def test_run_leaves_a_turn_with_a_loop_state_open_after_a_lost_write(caplog):
    """O8: a lost write in the middle of a turn can leave an attempt, public
    text or open tool entries, which only recovery closes; the turn is
    marked ``left_open_at`` so recovery closes it instead of resuming it."""

    from tests._orchestrator_helpers import make_run

    task, store, _ = await _task()
    other = task.turn.model_copy(
        update={
            "status": "waiting",
            "state_version": 1,
            "loop_state": make_run(profile_id="fast"),
        }
    )
    assert await store.replace(other, 0)

    async def body() -> None:
        await task.write({"status": "settling"})

    await task.run(body)

    stored = await store.get(task.turn.turn_id)
    assert stored is not None
    assert (stored.status, stored.reason, stored.state_version) == ("waiting", None, 2)
    assert stored.left_open_at is not None
    [record] = events(caplog, "chat_turn_write_conflict")
    assert record.turn_id == task.turn.turn_id
    assert pending_tasks() == set()


async def test_run_writes_nothing_when_the_turn_already_ended(caplog):
    task, store, _ = await _task()
    ended = task.turn.model_copy(update={"status": "completed", "state_version": 1})
    assert await store.replace(ended, 0)

    async def body() -> None:
        await task.write({"status": "settling"})

    await task.run(body)

    assert await store.get(task.turn.turn_id) == ended
    assert len(events(caplog, "chat_turn_write_conflict")) == 1


async def test_run_logs_again_and_stops_when_the_failing_write_loses(caplog):
    task, store, _ = await _task()
    other = task.turn.model_copy(update={"status": "waiting", "state_version": 1})
    assert await store.replace(other, 0)
    original = store.replace

    async def lose_after_read(turn, expected_version):
        if turn.status == "failed":
            return False
        return await original(turn, expected_version)

    store.replace = lose_after_read

    async def body() -> None:
        await task.write({"status": "settling"})

    await task.run(body)

    assert (await store.get(task.turn.turn_id)).status == "waiting"
    assert len(events(caplog, "chat_turn_write_conflict")) == 2


async def test_run_lets_another_exception_propagate():
    task, _, _ = await _task()

    async def body() -> None:
        raise KeyError("driver bug")

    with pytest.raises(KeyError):
        await task.run(body)
    assert pending_tasks() == set()


# -- the task with the HTTP client (old 9.1, PR 4c) --------------------------------


async def test_a_send_retry_applies_messages_during_the_backoff_and_the_attempt():
    clock = ManualClock()
    task, _, applied = await _task(sleep=clock.sleep)
    release = asyncio.Event()
    attempts: list[list[object]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        attempts.append(list(applied))
        if len(attempts) == 1:
            raise httpx.ConnectError("refused", request=request)
        await release.wait()
        attempts.append(list(applied))
        return httpx.Response(
            200, json={"step_id": "turn_x:0", "state": "working", "x": 1}
        )

    api = ClientApi(
        origin="http://127.0.0.1:9",
        api_prefix="/api/v1",
        token="tok",
        transport=httpx.MockTransport(handler),
        clock=clock,
        sleep=clock.sleep,
    )
    body = {"agent_id": "agent-1", "text": "hi", "client_request_id": "turn_x:0"}
    sending = asyncio.create_task(
        api.send_step(body, waits=task, deadline=clock.now + 100)
    )

    await until(lambda: len(attempts) == 1)
    await clock.parked(1)  # the 0.5-s backoff, through the task's sleep
    task.enqueue("during-backoff")
    await until(lambda: applied == ["during-backoff"])
    assert len(attempts) == 1
    clock.advance_to_next()

    await until(lambda: len(attempts) == 2)
    assert attempts[1] == ["during-backoff"]
    task.enqueue("during-attempt")
    await until(lambda: applied == ["during-backoff", "during-attempt"])
    release.set()

    assert (await sending).step_id == "turn_x:0"
    assert attempts[2] == ["during-backoff", "during-attempt"]
    await api.aclose()
    await _stop(task)


# -- the live set -----------------------------------------------------------------


def test_live_turns_hold_clears_the_id_on_an_exception():
    live = LiveTurns()
    with pytest.raises(ValueError), live.hold("turn-1"):
        assert "turn-1" in live
        raise ValueError("accept failed")
    assert "turn-1" not in live


def test_live_turns_overlapping_holds_keep_the_id_until_the_last_ends():
    live = LiveTurns()
    accept = live.hold("turn-1")
    driver = live.hold("turn-1")
    accept.__enter__()
    driver.__enter__()
    accept.__exit__(None, None, None)
    assert "turn-1" in live
    driver.__exit__(None, None, None)
    assert "turn-1" not in live
