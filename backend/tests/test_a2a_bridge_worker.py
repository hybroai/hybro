from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import Any

from a2a_bridge.harnessrouter_client import HarnessRouterError, SessionBusyError
from a2a_bridge.registration import A2ABridgeRegistrar
from a2a_bridge.repository import A2ABridgeRepository
from a2a_bridge.service import BridgeService
from a2a_bridge.worker import A2ABridgeWorker
from tests.fakes.a2a_bridge import (
    FakeAgentRepository,
    FakeHarnessRouterClient,
    FakeMongoDAL,
)

AGENT_ID = "agent-1"
HARNESS_ID = "harness-1"


def _task(task_id: str, *, state: str = "submitted", **overrides: Any) -> dict:
    task = {
        "task_id": task_id,
        "seq": 1,
        "context_id": "ctx-1",
        "agent_id": AGENT_ID,
        "harness_id": HARNESS_ID,
        "message_text": "hello",
        "state": state,
        "c1_response_id": None,
        "cancel_requested": False,
        "attempts": 0,
        "not_before": None,
        "created_at": datetime(2026, 1, 15, 12, 0, 0, tzinfo=UTC),
        "updated_at": datetime(2026, 1, 15, 12, 0, 0, tzinfo=UTC),
    }
    task.update(overrides)
    return task


def _worker(
    *,
    client: FakeHarnessRouterClient | None = None,
    agents: FakeAgentRepository | None = None,
    registrar: Any = None,
    reconcile_interval: float = 300.0,
) -> tuple[A2ABridgeWorker, A2ABridgeRepository, FakeHarnessRouterClient]:
    repository = A2ABridgeRepository(FakeMongoDAL())
    harness_client = client or FakeHarnessRouterClient()
    agent_repository = agents or FakeAgentRepository()
    service = BridgeService(repository, agent_repository, harness_client)
    worker = A2ABridgeWorker(
        repository=repository,
        service=service,
        client=harness_client,
        registrar=registrar
        or A2ABridgeRegistrar(agent_repository, bridge_base_url="http://bridge"),
        reconcile_interval_seconds=reconcile_interval,
    )
    return worker, repository, harness_client


async def _seed_context(
    repository: A2ABridgeRepository, last_response_id: str | None = None
) -> None:
    await repository.create_context("ctx-1", agent_id=AGENT_ID, harness_id=HARNESS_ID)
    if last_response_id:
        await repository.set_context_response("ctx-1", last_response_id)


async def test_dispatch_submitted_creates_response_and_links_context() -> None:
    worker, repository, client = _worker()
    await _seed_context(repository, "resp-prev")
    await repository.create_task(_task("task-1"))

    await worker.tick()

    task = await repository.get_task("task-1")
    assert task["state"] == "working"
    assert task["c1_response_id"] == "resp-1"
    assert task["not_before"] is None
    context = await repository.get_context("ctx-1")
    assert context["last_response_id"] == "resp-1"
    assert client.created == [
        {
            "harness_id": HARNESS_ID,
            "input": "hello",
            "previous_response_id": "resp-prev",
            "background": True,
        }
    ]


async def test_dispatch_busy_response_reschedules_with_backoff() -> None:
    client = FakeHarnessRouterClient()
    client.create_error = SessionBusyError("busy", status_code=409)
    worker, repository, _ = _worker(client=client)
    await _seed_context(repository)
    await repository.create_task(_task("task-1"))

    await worker.tick()

    task = await repository.get_task("task-1")
    assert task["state"] == "submitted"
    assert task["attempts"] == 1
    assert task["not_before"] > datetime.now(UTC)
    assert await repository.claim_next_submitted() is None


async def test_dispatch_busy_backoff_is_capped() -> None:
    client = FakeHarnessRouterClient()
    client.create_error = SessionBusyError("busy", status_code=409)
    worker, repository, _ = _worker(client=client)
    await _seed_context(repository)
    await repository.create_task(_task("task-1", attempts=12))

    await worker.tick()

    task = await repository.get_task("task-1")
    assert task["attempts"] == 13
    delay = task["not_before"] - task["updated_at"]
    assert delay <= timedelta(seconds=10)


async def test_dispatch_harnessrouter_failure_fails_task() -> None:
    client = FakeHarnessRouterClient()
    client.create_error = HarnessRouterError("nope", status_code=500)
    worker, repository, _ = _worker(client=client)
    await _seed_context(repository)
    await repository.create_task(_task("task-1"))

    await worker.tick()

    task = await repository.get_task("task-1")
    assert task["state"] == "failed"
    assert task["error"] == "nope"


async def test_dispatch_response_without_id_fails_task() -> None:
    client = FakeHarnessRouterClient()
    client.responses["resp-1"] = {"status": "queued"}
    worker, repository, _ = _worker(client=client)
    await _seed_context(repository)
    await repository.create_task(_task("task-1"))

    await worker.tick()

    task = await repository.get_task("task-1")
    assert task["state"] == "failed"
    assert task["error"] == "HarnessRouter returned no response id"
    assert (await repository.get_context("ctx-1"))["last_response_id"] is None


async def test_dispatch_cancelled_while_post_in_flight_cancels_response() -> None:
    client = FakeHarnessRouterClient()
    worker, repository, _ = _worker(client=client)
    await _seed_context(repository)
    await repository.create_task(_task("task-1"))

    async def request_cancel(harness_id: str, text: str) -> None:
        await repository.update_task("task-1", {"cancel_requested": True})

    client.on_create = request_cancel

    await worker.tick()

    task = await repository.get_task("task-1")
    assert task["state"] == "canceled"
    assert task["c1_response_id"] == "resp-1"
    assert client.canceled == ["resp-1"]
    assert (await repository.get_context("ctx-1"))["last_response_id"] is None


async def test_refresh_working_completes_task_with_artifact_text() -> None:
    client = FakeHarnessRouterClient()
    client.responses["resp-1"] = {
        "id": "resp-1",
        "status": "completed",
        "output": [{"content": [{"type": "output_text", "text": "answer"}]}],
    }
    worker, repository, _ = _worker(client=client)
    await _seed_context(repository)
    await repository.create_task(
        _task("task-1", state="working", c1_response_id="resp-1")
    )

    await worker.tick()

    task = await repository.get_task("task-1")
    assert task["state"] == "completed"
    assert task["result_text"] == "answer"


async def test_refresh_working_cancels_cancelled_in_flight_task() -> None:
    worker, repository, client = _worker()
    await _seed_context(repository)
    await repository.create_task(_task("task-1", state="working", c1_response_id=None))
    await repository.update_task("task-1", {"cancel_requested": True})

    await worker.tick()

    task = await repository.get_task("task-1")
    assert task["state"] == "canceled"
    assert task["error"] == "Canceled"
    assert client.canceled == []


async def test_start_recovers_unsubmitted_working_tasks() -> None:
    worker, repository, _ = _worker()
    await repository.create_task(_task("task-1", state="working"))
    await repository.create_task(
        _task("task-2", state="working", c1_response_id="resp-2")
    )

    await worker.start()
    await worker.stop()

    assert (await repository.get_task("task-1"))["state"] == "submitted"
    assert (await repository.get_task("task-2"))["state"] == "working"


async def test_reconcile_runs_once_per_interval() -> None:
    class CountingRegistrar:
        def __init__(self) -> None:
            self.calls = 0

        async def reconcile(self, harnesses: list[dict]) -> dict[str, int]:
            self.calls += 1
            return {"registered": 0, "updated": 0, "inactive": 0}

    registrar = CountingRegistrar()
    worker, _, client = _worker(registrar=registrar, reconcile_interval=300.0)

    await worker.tick()
    await worker.tick()

    assert client.list_calls == 1
    assert registrar.calls == 1


async def test_reconcile_error_does_not_stop_dispatch() -> None:
    client = FakeHarnessRouterClient()
    client.list_error = HarnessRouterError("down", status_code=503)
    worker, repository, _ = _worker(client=client)
    await _seed_context(repository)
    await repository.create_task(_task("task-1"))

    await worker.tick()

    assert (await repository.get_task("task-1"))["state"] == "working"


async def test_dispatch_busy_fails_after_the_attempt_cap() -> None:
    client = FakeHarnessRouterClient()
    client.create_error = SessionBusyError("busy", status_code=409)
    worker, repository, _ = _worker(client=client)
    await _seed_context(repository)
    await repository.create_task(_task("task-1", attempts=30))

    await worker.tick()

    task = await repository.get_task("task-1")
    assert task["state"] == "failed"
    assert task["error"] == "HarnessRouter session stayed busy"
    assert task["not_before"] is None


async def test_working_task_without_response_id_returns_to_the_queue() -> None:
    client = FakeHarnessRouterClient()
    client.create_error = SessionBusyError("busy", status_code=409)
    worker, repository, _ = _worker(client=client)
    await _seed_context(repository)
    await repository.create_task(_task("task-1", state="working"))

    await worker.tick()

    task = await repository.get_task("task-1")
    assert task["state"] == "submitted"
    assert task["c1_response_id"] is None
    # One attempt for the stuck claim, one for the busy dispatch that follows.
    assert task["attempts"] == 2


async def test_working_task_without_response_id_is_canceled_when_requested() -> None:
    worker, repository, _ = _worker()
    await _seed_context(repository)
    await repository.create_task(
        _task("task-1", state="working", cancel_requested=True)
    )

    await worker.tick()

    task = await repository.get_task("task-1")
    assert task["state"] == "canceled"
    assert task["error"] == "Canceled"


async def test_unaccepted_working_task_fails_after_the_attempt_cap() -> None:
    worker, repository, _ = _worker()
    await _seed_context(repository)
    await repository.create_task(_task("task-1", state="working", attempts=30))

    await worker.tick()

    task = await repository.get_task("task-1")
    assert task["state"] == "failed"
    assert task["error"] == "Task could not be dispatched"


async def test_reconcile_failure_retries_sooner_than_the_interval() -> None:
    client = FakeHarnessRouterClient()
    client.list_error = HarnessRouterError("down", status_code=503)
    worker, _, _ = _worker(client=client, reconcile_interval=300.0)

    await worker.tick()
    await worker.tick()

    # The first failure schedules a retry 30s out instead of the full 300s,
    # but the next 1s tick does not hammer the dead endpoint.
    assert client.list_calls == 1
    due_in = worker._reconcile_due - time.monotonic()
    assert 0 < due_in <= 30.0

    client.list_error = None
    worker._reconcile_due = 0.0
    await worker.tick()

    assert client.list_calls == 2
    assert worker._reconcile_failures == 0
    assert worker._reconcile_due - time.monotonic() > 290.0


async def test_dispatch_unexpected_error_fails_task_instead_of_leaving_it_working() -> (
    None
):
    class ExplodingClient(FakeHarnessRouterClient):
        async def create_response(self, harness_id, input_text, **kwargs):
            raise RuntimeError("boom")

    worker, repository, _ = _worker(client=ExplodingClient())
    await _seed_context(repository)
    await repository.create_task(_task("task-1"))

    await worker.tick()

    task = await repository.get_task("task-1")
    assert task["state"] == "failed"
    assert task["error"] == "HarnessRouter dispatch failed"
