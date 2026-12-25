"""A Step on an agent that does not stream, on the A2A library's own server: Hybro
knows the task while the agent works, so it can cancel it, take it up after a
restart, and let it run for as long as it needs."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from a2a.helpers import new_task, new_text_status_update_event
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import TaskState
from starlette.applications import Starlette

from tests._step_rig import card, until

WORKING = ("working", None)
COMPLETED = ("completed", None)
CANCELED = ("failed", "canceled:client_canceled")


class _Worker(AgentExecutor):
    """Names its task, and works until ``release``. A message that says ``ask`` gets
    a question first, and one that says ``crash`` an exception after the release."""

    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.working = 0
        self.log: list[str] = []

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        async def say(state: TaskState, text: str) -> None:
            await event_queue.enqueue_event(
                new_text_status_update_event(
                    task_id=context.task_id,
                    context_id=context.context_id,
                    state=state,
                    text=text,
                )
            )

        text = context.get_user_input()
        if context.current_task is None:
            await event_queue.enqueue_event(
                new_task(
                    context.task_id,
                    context.context_id,
                    TaskState.TASK_STATE_SUBMITTED,
                    history=[context.message],
                )
            )
        if text == "ask":
            await say(TaskState.TASK_STATE_INPUT_REQUIRED, "Which city?")
            return
        await say(TaskState.TASK_STATE_WORKING, "on it")
        self.working += 1
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.log.append("stopped")
            raise
        if text == "crash":
            raise RuntimeError("secret detail")
        await say(TaskState.TASK_STATE_COMPLETED, f"done: {text}")

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        self.log.append("cancel")
        await event_queue.enqueue_event(
            new_text_status_update_event(
                task_id=context.task_id,
                context_id=context.context_id,
                state=TaskState.TASK_STATE_CANCELED,
                text="canceled",
            )
        )


async def _nap(_seconds: float) -> None:
    """The wait before a read, short."""
    await asyncio.sleep(0.01)


@pytest.fixture
async def make_real(make_rig):
    workers: list[_Worker] = []

    async def make(**options):
        workers.append(worker := _Worker())
        agent_card = card(capabilities={"streaming": False})
        handler = DefaultRequestHandler(
            agent_executor=worker,
            task_store=InMemoryTaskStore(),
            agent_card=agent_card,
        )
        app = Starlette(
            routes=create_agent_card_routes(agent_card)
            + create_jsonrpc_routes(handler, rpc_url="/")
        )
        rig = await make_rig(
            transport=lambda: httpx.ASGITransport(app=app), sleep=_nap, **options
        )
        return rig, worker

    yield make
    for worker in workers:
        worker.release.set()


def _reads(step: dict) -> tuple[str, str | None]:
    return step["state"], step["reason"]


async def _at_work(rig, worker: _Worker, client, text: str = "hello") -> str:
    """Send a Step and wait until its agent works on it."""
    response = await rig.send(client, text=text)
    assert response.status_code == 200, response.text
    await until(lambda: worker.working == 1)
    session_id = response.json()["session_id"]

    async with asyncio.timeout(5):
        while True:
            (call,) = await rig.mongo.collection("core_agent_calls").find({})
            if call["task_id"] is not None:
                return session_id
            await asyncio.sleep(0.001)


async def _ended(rig, client, session_id: str) -> dict:
    await rig.settle()
    return await rig.step(client, session_id, "req-1")


@pytest.mark.parametrize("stop", ["cancel", "close", "delete"])
async def test_a_stop_reaches_the_agent_at_work(make_real, stop):
    rig, worker = await make_real()
    async with rig.client() as client:
        session_id = await _at_work(rig, worker, client)
        path = f"/sessions/{session_id}"
        if stop == "delete":
            response = await client.delete(path)
        elif stop == "close":
            response = await client.post(f"{path}/close")
        else:
            response = await client.post(f"{path}/steps/req-1/cancel")
        assert response.status_code == 200, response.text
        if stop == "cancel":
            assert _reads(await _ended(rig, client, session_id)) == CANCELED
        await rig.settle()
        await until(lambda: len(worker.log) == 2)
    assert sorted(worker.log) == ["cancel", "stopped"]


async def test_a_restart_keeps_the_step(make_real):
    rig, worker = await make_real()
    async with rig.client() as client:
        session_id = await _at_work(rig, worker, client)
        await rig.restart()
        assert _reads(await rig.step(client, session_id, "req-1")) == WORKING
        worker.release.set()
        step = await _ended(rig, client, session_id)
        assert (_reads(step), step["reply"]) == (COMPLETED, "done: hello")
    assert (worker.working, worker.log) == (1, [])


async def test_it_works_past_the_owners_request_limit(make_real):
    rig, worker = await make_real(request_limit=0.1)
    async with rig.client() as client:
        session_id = await _at_work(rig, worker, client)
        await asyncio.sleep(0.3)
        assert _reads(await rig.step(client, session_id, "req-1")) == WORKING
        worker.release.set()
        step = await _ended(rig, client, session_id)
        assert (_reads(step), step["reply"]) == (COMPLETED, "done: hello")


async def test_a_question_and_its_answer(make_real):
    """Also when the agent works on the answer past the owner's request limit."""
    rig, worker = await make_real(request_limit=0.1)
    async with rig.client() as client:
        session_id, question = await rig.asked(client, text="ask")
        assert question["text"] == "Which city?"
        response = await rig.reply(
            client, session_id, question["question_id"], text="Oslo"
        )
        assert response.status_code == 200, response.text
        await until(lambda: worker.working == 1)
        await asyncio.sleep(0.3)
        assert _reads(await rig.step(client, session_id, "req-1")) == WORKING
        worker.release.set()
        step = await _ended(rig, client, session_id)
        assert (_reads(step), step["reply"]) == (COMPLETED, "done: Oslo")


async def test_a_crash_of_the_agent_ends_the_step(make_real):
    rig, worker = await make_real()
    async with rig.client() as client:
        session_id = await _at_work(rig, worker, client, text="crash")
        worker.release.set()
        step = await _ended(rig, client, session_id)
        assert _reads(step) == ("failed", "agent_failed")
        assert "secret detail" not in str(step)
