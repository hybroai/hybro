import asyncio
import inspect
from types import SimpleNamespace

import pytest

import container
from common.config.loader import Settings
from container import _run_cleanup_steps, _runtime_cleanup_tasks


def test_bounded_cleanup_uses_owned_task_wait_not_wait_for():
    source = inspect.getsource(_run_cleanup_steps)
    assert "asyncio.create_task" in source
    assert "asyncio.wait(" in source
    assert "wait_for" not in source


@pytest.mark.asyncio
async def test_cleanup_steps_preserve_first_failure_and_continue_all_stages():
    calls = []
    first = RuntimeError("delivery close failed")

    async def delivery():
        calls.append("delivery")
        raise first

    async def cancellation():
        calls.append("cancellation")
        raise ValueError("cancellation close failed")

    async def redis():
        calls.append("redis")

    async def mongo():
        calls.append("mongo")

    error = await _run_cleanup_steps(
        [
            ("delivery", delivery),
            ("cancellation", cancellation),
            ("redis", redis),
            ("mongo", mongo),
        ]
    )

    assert error is first
    assert calls == ["delivery", "cancellation", "redis", "mongo"]


@pytest.mark.asyncio
async def test_cleanup_steps_continue_after_cancellation_error():
    calls = []

    async def cancelled():
        calls.append("cancelled")
        raise asyncio.CancelledError

    async def later():
        calls.append("later")

    error = await _run_cleanup_steps([("cancelled", cancelled), ("later", later)])

    assert isinstance(error, asyncio.CancelledError)
    assert calls == ["cancelled", "later"]


@pytest.mark.asyncio
async def test_cleanup_steps_detach_cancel_resistant_timeout_and_continue_order(
    caplog,
):
    calls = []
    entered = asyncio.Event()
    release = asyncio.Event()

    async def relay():
        calls.append("relay")
        entered.set()
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue
        raise RuntimeError("late relay close failed")

    async def eventing():
        calls.append("eventing")

    async def delivery():
        calls.append("delivery")

    try:
        error = await _run_cleanup_steps(
            [("relay", relay), ("eventing", eventing), ("delivery", delivery)],
            timeout_seconds=0.01,
        )
        await entered.wait()

        assert isinstance(error, TimeoutError)
        assert calls == ["relay", "eventing", "delivery"]
        assert set(_runtime_cleanup_tasks.values()) == {"relay"}
    finally:
        release.set()
        owned = tuple(_runtime_cleanup_tasks)
        if owned:
            await asyncio.gather(*owned, return_exceptions=True)
        await asyncio.sleep(0)

    assert _runtime_cleanup_tasks == {}
    [failed] = [
        record
        for record in caplog.records
        if record.getMessage() == "runtime_cleanup_task_failed"
    ]
    assert failed.cleanup_step == "relay"
    assert failed.error_type == "RuntimeError"


@pytest.mark.asyncio
async def test_a_failed_start_ends_although_one_cleanup_step_hangs(monkeypatch, caplog):
    # Without a limit, one step that hangs keeps a failed start from ending.
    assert container.STARTUP_CLEANUP_STEP_SECONDS == 5.0
    monkeypatch.setattr(container, "STARTUP_CLEANUP_STEP_SECONDS", 0.02)
    closing = asyncio.Event()

    class Mongo:
        async def connect(self):
            raise RuntimeError("database unavailable")

        async def close(self):
            closing.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(container, "create_mongo_dal", Mongo)
    runtime = container.ApplicationRuntime(settings=Settings())
    app = SimpleNamespace(state=SimpleNamespace())

    with pytest.raises(RuntimeError, match="database unavailable"):
        async with asyncio.timeout(3) as deadline:
            await container.startup_runtime(app, runtime)

    assert closing.is_set()
    # The step's own limit ended it, not this test's: a cancelled start raises
    # the same error.
    assert not deadline.expired()
    assert [
        record.cleanup_step
        for record in caplog.records
        if record.getMessage() == "runtime_cleanup_step_timed_out"
    ] == ["mongo"]
