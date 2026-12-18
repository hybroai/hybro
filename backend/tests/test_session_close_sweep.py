"""The session close sweep finishes interrupted closes as a leader-held job."""

from __future__ import annotations

import asyncio

import pytest

from common.observability.job_runs import job_runs
from jobs.constants import ALL_JOB_NAMES, SESSION_CLOSE_SWEEP
from jobs.session_close_sweep import SessionCloseSweep


class _Leader:
    def __init__(self, *, acquired: bool) -> None:
        self.acquired = acquired
        self.acquires: list[tuple[str, int]] = []
        self.released: list[str] = []

    async def try_acquire(self, name: str, ttl_seconds: int) -> bool:
        self.acquires.append((name, ttl_seconds))
        return self.acquired

    async def release(self, name: str) -> None:
        self.released.append(name)


async def _nothing() -> int:
    return 0


@pytest.fixture(autouse=True)
def _reset_job_runs():
    job_runs.reset()
    yield
    job_runs.reset()


def test_the_sweep_lock_is_released_with_the_other_jobs():
    assert SESSION_CLOSE_SWEEP in ALL_JOB_NAMES


@pytest.mark.asyncio
async def test_the_leader_finishes_closes_and_releases_the_lock():
    calls: list[str] = []

    async def finish_closes() -> int:
        calls.append("finish")
        return 2

    sweep = SessionCloseSweep(
        finish_closes,
        finish_deletes=_nothing,
        finish_owner_waits=_nothing,
        interval_seconds=60,
    )
    leader = _Leader(acquired=True)
    sweep.set_leader_election(leader)

    await sweep._run_one_iteration()

    assert calls == ["finish"]
    assert leader.acquires == [(SESSION_CLOSE_SWEEP, 120)]
    assert leader.released == [SESSION_CLOSE_SWEEP]


@pytest.mark.asyncio
async def test_a_follower_does_not_finish_closes():
    calls: list[str] = []

    async def finish_closes() -> int:
        calls.append("finish")
        return 0

    sweep = SessionCloseSweep(
        finish_closes,
        finish_deletes=_nothing,
        finish_owner_waits=_nothing,
        interval_seconds=60,
    )
    sweep.set_leader_election(_Leader(acquired=False))

    await sweep._run_one_iteration()

    assert calls == []


@pytest.mark.asyncio
async def test_the_lock_is_released_when_finishing_fails():
    async def finish_closes() -> int:
        raise RuntimeError("down")

    sweep = SessionCloseSweep(
        finish_closes,
        finish_deletes=_nothing,
        finish_owner_waits=_nothing,
        interval_seconds=60,
    )
    leader = _Leader(acquired=True)
    sweep.set_leader_election(leader)

    with pytest.raises(RuntimeError):
        await sweep._run_one_iteration()

    assert leader.released == [SESSION_CLOSE_SWEEP]


@pytest.mark.asyncio
async def test_the_leader_finishes_closes_then_deletes():
    calls: list[str] = []

    async def finish_closes() -> int:
        calls.append("closes")
        return 0

    async def finish_deletes() -> int:
        calls.append("deletes")
        return 1

    sweep = SessionCloseSweep(
        finish_closes,
        finish_deletes=finish_deletes,
        finish_owner_waits=_nothing,
        interval_seconds=60,
    )
    leader = _Leader(acquired=True)
    sweep.set_leader_election(leader)

    await sweep._run_one_iteration()

    assert calls == ["closes", "deletes"]
    assert leader.released == [SESSION_CLOSE_SWEEP]


@pytest.mark.asyncio
async def test_a_failing_close_pass_still_runs_the_deletes():
    calls: list[str] = []

    async def finish_closes() -> int:
        raise RuntimeError("down")

    async def finish_deletes() -> int:
        calls.append("deletes")
        return 0

    sweep = SessionCloseSweep(
        finish_closes,
        finish_deletes=finish_deletes,
        finish_owner_waits=_nothing,
        interval_seconds=60,
    )

    with pytest.raises(RuntimeError):
        await sweep._run_one_iteration()

    assert calls == ["deletes"]


@pytest.mark.asyncio
async def test_a_cancel_during_the_close_pass_skips_the_deletes():
    calls: list[str] = []

    async def finish_closes() -> int:
        raise asyncio.CancelledError

    async def finish_deletes() -> int:
        calls.append("deletes")
        return 0

    sweep = SessionCloseSweep(
        finish_closes,
        finish_deletes=finish_deletes,
        finish_owner_waits=_nothing,
        interval_seconds=60,
    )

    with pytest.raises(asyncio.CancelledError):
        await sweep._run_one_iteration()

    assert calls == []


@pytest.mark.asyncio
async def test_a_failing_delete_pass_keeps_the_close_failure_as_its_cause():
    closes = RuntimeError("closes down")

    async def finish_closes() -> int:
        raise closes

    async def finish_deletes() -> int:
        raise ValueError("deletes down")

    sweep = SessionCloseSweep(
        finish_closes,
        finish_deletes=finish_deletes,
        finish_owner_waits=_nothing,
        interval_seconds=60,
    )

    with pytest.raises(ValueError) as error:
        await sweep._run_one_iteration()

    assert error.value.__cause__ is closes


@pytest.mark.asyncio
async def test_a_failed_pass_lets_the_owner_wait_pass_run():
    calls: list[str] = []
    closes, deletes = RuntimeError("closes down"), ValueError("deletes down")

    async def finish_closes() -> int:
        raise closes

    async def finish_deletes() -> int:
        raise deletes

    async def finish_owner_waits() -> int:
        calls.append("owner waits")
        return 0

    sweep = SessionCloseSweep(
        finish_closes,
        finish_deletes=finish_deletes,
        finish_owner_waits=finish_owner_waits,
        interval_seconds=60,
    )

    with pytest.raises(ValueError) as error:
        await sweep._run_one_iteration()

    assert calls == ["owner waits"]
    assert error.value is deletes
    assert error.value.__cause__ is closes


@pytest.mark.asyncio
async def test_a_failed_owner_wait_pass_fails_the_iteration():
    async def finish_owner_waits() -> int:
        raise RuntimeError("owner waits down")

    sweep = SessionCloseSweep(
        _nothing, finish_deletes=_nothing, finish_owner_waits=finish_owner_waits
    )

    with pytest.raises(RuntimeError, match="owner waits down"):
        await sweep._run_one_iteration()
