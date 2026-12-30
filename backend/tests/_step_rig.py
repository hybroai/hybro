"""The app with the step path over the fake Mongo and a scripted agent.

``StepRig`` builds the production app (``main.create_app``) and binds what the
``/sessions`` routes read: the client registry, the owner account, the owner's
check rules (stored in the same fake Mongo and set through ``/rules``), and the
step path ``container.create_step_path`` composes. The agent is the scripted
``A2A10AgentStub`` served as ``bounded_http._network_transport``, so the
bounded transport, its caps and the destination check stay in the path; the
autouse fake DNS answers ``agent.test``.

``HeldAgent`` holds its stream open in the middle, which the stub cannot: httpx's
``ASGITransport`` buffers a whole body. ``CommitHold`` orders a race by holding
one commit.

``StreamReader`` calls the ASGI app directly for ``GET .../events``: httpx's
``ASGITransport`` returns only when the app finishes, and a stream does not.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from unittest.mock import MagicMock

import httpx

import main
from a2a_adapter import bounded_http
from a2a_adapter.address_policy import AddressRefusedError
from api_gateway.dependencies import APIGatewayDeps
from client import ClientService
from common.dto.agent import AgentInfo
from room_files import LocalFileContentStore
from tests.conftest import LOCAL_TEST_USER
from tests.fakes.a2a_v1 import make_agent_card
from tests.fakes.a2a_v1_agent import (
    A2A10AgentStub,
    completed_task_payload,
    input_required_task_payload,
    text_status_update,
)
from tests.fakes.account import build_service, store_with_owner
from tests.fakes.client import store_with_requirement
from tests.fakes.mongo_collection import FakeMongo

API = "/api/v1"
HOST = "hybro.test"
AGENT_ID = "agent-1"
AGENT_URL = "http://agent.test"


def card(**kwargs: Any):
    kwargs.setdefault("url", AGENT_URL)
    kwargs.setdefault("name", "Echo")
    return make_agent_card(**kwargs)


def streaming_stub(**kwargs: Any) -> A2A10AgentStub:
    """An agent that streams one completed task with ``text``."""
    text = kwargs.pop("text", "done")
    kwargs.setdefault("frames", [{"task": completed_task_payload(text=text)}])
    kwargs.setdefault("card", card(capabilities={"streaming": True}))
    return A2A10AgentStub(**kwargs)


def blocking_stub(**kwargs: Any) -> A2A10AgentStub:
    """An agent that answers one blocking send with a completed task."""
    text = kwargs.pop("text", "done")
    kwargs.setdefault("send_result", {"task": completed_task_payload(text=text)})
    kwargs.setdefault("card", card(capabilities={"streaming": False}))
    return A2A10AgentStub(**kwargs)


async def until(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    """Wait until ``condition`` holds."""
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.001)


class HeldAgent:
    """A streaming agent that holds each send's stream open in the middle.

    A send's stream sends one working frame with the task id ``task-<n>`` (none
    with ``sends_task=False``, those of ``opening`` with one), then waits for
    ``release`` and completes with ``done``, or raises ``failure`` when it is set. With ``asks``, the first that many sends ask "Which city?" at once
    instead, and the answer's stream is the one that is held. A message of a task
    keeps its task id. ``held`` counts the streams that reached the wait, and
    ``messages`` has each message the agent got. ``log`` has a line for each stream
    that was closed and each ``CancelTask``, in order.
    ``cancel_gate``, when cleared, holds the answer to a ``CancelTask``, and
    ``cancel_failure`` is raised in its place.
    """

    def __init__(
        self,
        *,
        sends_task: bool = True,
        asks: int = 0,
        opening: list[dict[str, Any]] | None = None,
    ) -> None:
        self.stub = streaming_stub(
            task_payload={
                "id": "task-1",
                "contextId": "ctx-1",
                "status": {"state": "TASK_STATE_CANCELED"},
            }
        )
        self.sends_task = sends_task
        self.opening = opening
        self.asks = asks
        self.messages: list[dict[str, Any]] = []
        self.release = asyncio.Event()
        self.failure: Exception | None = None
        self.held = 0
        self.log: list[str] = []
        self.cancel_gate = asyncio.Event()
        self.cancel_gate.set()
        self.cancel_failure: Exception | None = None

    def transport(self) -> httpx.AsyncBaseTransport:
        return _HeldAgentTransport(self)


class _HeldStream(httpx.AsyncByteStream):
    def __init__(self, agent: HeldAgent, task_id: str, *, asks: bool) -> None:
        self._agent = agent
        self._task_id = task_id
        self._asks = asks

    @staticmethod
    def _frame(frame: dict[str, Any]) -> bytes:
        payload = {"jsonrpc": "2.0", "id": 1, "result": frame}
        return f"data: {json.dumps(payload)}\n\n".encode()

    async def __aiter__(self) -> AsyncIterator[bytes]:
        if self._asks:
            yield self._frame(
                {"task": input_required_task_payload(task_id=self._task_id)}
            )
            return
        if self._agent.opening is not None:
            for frame in self._agent.opening:
                yield self._frame(frame)
        elif self._agent.sends_task:
            yield self._frame(
                {"statusUpdate": text_status_update(task_id=self._task_id)}
            )
        self._agent.held += 1
        await self._agent.release.wait()
        if self._agent.failure is not None:
            raise self._agent.failure
        yield self._frame({"task": completed_task_payload(task_id=self._task_id)})

    async def aclose(self) -> None:
        self._agent.log.append("stream_closed")


class _HeldAgentTransport(httpx.AsyncBaseTransport):
    def __init__(self, agent: HeldAgent) -> None:
        self._agent = agent
        self._stub = agent.stub.transport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        agent = self._agent
        if request.method == "POST":
            body = json.loads(await request.aread())
            if body["method"] == "SendStreamingMessage":
                agent.stub.send_count += 1
                message = body["params"]["message"]
                agent.messages.append(message)
                task_id = message.get("taskId") or f"task-{agent.stub.send_count}"
                asks = agent.asks > 0
                agent.asks -= asks
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    stream=_HeldStream(agent, task_id, asks=asks),
                )
            if body["method"] == "CancelTask":
                agent.log.append(f"CancelTask {body['params']['id']}")
                await agent.cancel_gate.wait()
                if agent.cancel_failure is not None:
                    raise agent.cancel_failure
        return await self._stub.handle_async_request(request)


class RefusedAtConnect(httpx.AsyncBaseTransport):
    """The stub's transport, whose address is refused when a message is sent, as the
    check at connect time refuses it. The first ``after`` sends go through."""

    def __init__(self, stub: A2A10AgentStub, *, after: int = 0) -> None:
        self._inner = stub.transport()
        self._stub = stub
        self._after = after

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and self._stub.send_count >= self._after:
            raise AddressRefusedError("refused")
        return await self._inner.handle_async_request(request)


class HeldSleep:
    """The rig's ``sleep`` for a task that is followed: it records each wait and
    holds it until one ``release``."""

    def __init__(self) -> None:
        self.waits: list[float] = []
        self._released = asyncio.Semaphore(0)

    async def __call__(self, seconds: float) -> None:
        self.waits.append(seconds)
        await self._released.acquire()

    def release(self) -> None:
        self._released.release()


class StepClock:
    """The clock of the commits and of the Agent calls: it stands still until ``move``.

    The event loop's own clock goes on in real time, and ``move`` moves it too. So a
    limit that ``move`` passes ends its call at once, and so does every other timer
    that is running: do not call ``move`` during a timed wait of the test. A limit
    needs seconds of room, because its timer also counts real time."""

    def __init__(self, monkeypatch) -> None:
        # The store keeps whole milliseconds.
        self._now = datetime.now(UTC).replace(microsecond=0)
        self._moved = 0.0
        clock = self

        class Now(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock._now

        for module in ("events.log", "execution.call", "execution.service"):
            monkeypatch.setattr(f"{module}.datetime", Now)
        loop = asyncio.get_running_loop()
        real = loop.time
        monkeypatch.setattr(loop, "time", lambda: real() + self._moved)

    def move(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)
        self._moved += seconds


class CommitHold:
    """Holds the next commit of ``mongo`` until ``release`` is set.

    ``at="start"`` holds it before its transaction starts, ``at="committed"``
    after it committed and before it returns. ``wait`` returns when the commit is
    there. Later commits are not held, so they finish first. ``skip`` lets that
    many commits pass first.
    """

    def __init__(
        self, mongo: FakeMongo, *, at: Literal["start", "committed"], skip: int = 0
    ) -> None:
        self._reached = asyncio.Event()
        self.release = asyncio.Event()
        self._at = at
        start_session = mongo.start_session

        def held_session() -> Any:
            nonlocal skip
            if skip:
                skip -= 1
                return start_session()
            mongo.start_session = start_session
            return self._session(start_session())

        mongo.start_session = held_session

    @asynccontextmanager
    async def _session(self, inner: Any) -> AsyncIterator[CommitHold]:
        async with inner as self._inner:
            yield self

    async def wait(self) -> None:
        await asyncio.wait_for(self._reached.wait(), 5)

    async def _hold(self, at: str) -> None:
        if at == self._at:
            self._reached.set()
            await self.release.wait()

    async def with_transaction(self, callback: Callable[[Any], Awaitable[Any]]) -> Any:
        await self._hold("start")
        result = await self._inner.with_transaction(callback)
        await self._hold("committed")
        return result


class FakeRegistry:
    """The agent registry the resolver reads and the ended calls are counted in."""

    def __init__(self) -> None:
        self.agents: dict[str, AgentInfo] = {}
        self.counted: list[tuple[str, bool]] = []
        self.count_failure: Exception | None = None

    async def increment_agent_call_count(self, agent_id: str, *, success: bool) -> None:
        if self.count_failure is not None:
            raise self.count_failure
        self.counted.append((agent_id, success))

    def add(
        self,
        agent_id: str = AGENT_ID,
        *,
        name: str = "Echo",
        url: str = AGENT_URL,
        status: str = "active",
        skills: list[dict[str, Any]] | None = None,
    ) -> AgentInfo:
        info = AgentInfo(
            agent_id=agent_id,
            name=name,
            url=url,
            status=status,
            raw_card={"name": name, "skills": skills or []},
        )
        self.agents[agent_id] = info
        return info

    async def list_visible_agents(self, **kwargs: Any) -> list[AgentInfo]:
        wanted = (kwargs.get("query") or {}).get("agent_id")
        return [a for a in self.agents.values() if wanted in (None, a.agent_id)]


class FakeGroups:
    def __init__(self) -> None:
        self.groups: dict[str, Any] = {}

    async def get_agent_group_by_id(self, group_id: str) -> Any:
        return self.groups.get(group_id)

    async def get_agent_groups_by_owner(self, owner_id: str) -> list[Any]:
        return [g for g in self.groups.values() if g.owner_id == owner_id]


def _temporary_file_store(rig: StepRig) -> LocalFileContentStore:
    """A real store in a folder that goes with the rig."""
    root = tempfile.mkdtemp(prefix="hybro-step-rig-")
    weakref.finalize(rig, shutil.rmtree, root, ignore_errors=True)
    return LocalFileContentStore(root)


class StepRig:
    def __init__(
        self,
        monkeypatch,
        *,
        stub: A2A10AgentStub | None = None,
        transport: Callable[[], httpx.AsyncBaseTransport] | None = None,
        token_required: bool = False,
        mongo: FakeMongo | None = None,
        secret_values: tuple[str, ...] = (),
        sleep: Callable[[float], Awaitable[None]] | None = None,
        request_limit: float = 300.0,
        wait_ceiling_hours: float = 168.0,
        ask_deadline_hours: float | None = None,
    ) -> None:
        from api_gateway.owner_session import get_current_user, get_optional_user
        from container import create_policy_rules

        self.stub = stub if stub is not None else streaming_stub()
        self.mongo = mongo or FakeMongo()
        self.app = main.create_app()
        self.app.dependency_overrides[get_current_user] = lambda: LOCAL_TEST_USER
        self.app.dependency_overrides[get_optional_user] = lambda: LOCAL_TEST_USER
        self.clients = ClientService(store_with_requirement(required=token_required))
        self.app.state.client_registry = self.clients
        self.app.state.owner_account = build_service(store=store_with_owner())
        self.rules = create_policy_rules(mongo=self.mongo)
        self.app.state.policy_rules = self.rules
        self.registry = FakeRegistry()
        self.registry.add()
        self.groups = FakeGroups()
        self.sleeps: list[float] = []
        self.file_store = _temporary_file_store(self)

        async def no_sleep(seconds: float) -> None:
            self.sleeps.append(seconds)

        self._options = {
            "secret_values": lambda: secret_values,
            "sleep": sleep or no_sleep,
            "request_limit_seconds": request_limit,
            "wait_ceiling_hours": wait_ceiling_hours,
            "ask_deadline_hours": ask_deadline_hours,
        }
        self.build()
        monkeypatch.setattr(
            bounded_http,
            "_network_transport",
            transport or (lambda: self.stub.transport()),
        )

    def build(self) -> None:
        """Make a new step path over the same store, as a new process does."""
        from container import create_step_path

        self.step_path = create_step_path(
            mongo=self.mongo,
            clients=self.clients,
            rules=self.rules,
            counter=self.registry,
            file_store=self.file_store,
            **self._options,
        )
        self.app.state.session_files = self.step_path.files
        self.app.state.api_gateway_deps = _deps(
            sessions=self.step_path.sessions,
            registry=self.registry,
            groups=self.groups,
        )

    async def restart(self) -> None:
        """Stop the step path and start a new one over the same store."""
        await self.stop()
        self.build()
        await self.start()

    async def start(self) -> StepRig:
        from container import ensure_step_path_indexes, start_step_path

        await ensure_step_path_indexes(self.mongo)
        await start_step_path(self.step_path, mongo=self.mongo)
        return self

    async def stop(self) -> None:
        from container import stop_step_path

        await stop_step_path(self.step_path)

    def client(self, *, token: str | None = None) -> httpx.AsyncClient:
        headers = {}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, raise_app_exceptions=False),
            base_url=f"http://{HOST}{API}",
            headers=headers,
        )

    async def send(
        self, client: httpx.AsyncClient, request_id: str = "req-1", **body: Any
    ) -> httpx.Response:
        body.setdefault("agent_id", AGENT_ID)
        body.setdefault("text", "hello")
        if "session_id" not in body:
            body.setdefault("client_label", "tester")
        body = {key: value for key, value in body.items() if value is not None}
        return await client.post(
            "/sessions/messages", json={"client_request_id": request_id, **body}
        )

    async def rule(self, client: httpx.AsyncClient, answer: str, **body: Any) -> str:
        """Add a check rule as the owner, at the end of the list; its id."""
        response = await client.post("/rules", json={"answer": answer, **body})
        assert response.status_code == 201, response.text
        return response.json()["rule_id"]

    async def set_call(self, session_id: str, **fields: Any) -> None:
        """Change the stored call of the Session, as time or an older process
        would have left it."""

        async def write(change) -> None:
            await change.collection("core_agent_calls").find_one_and_update(
                {"session_id": session_id}, {"$set": fields}
            )

        await self.step_path.events.commit(session_id, write)

    async def record(
        self, client: httpx.AsyncClient, session_id: str
    ) -> dict[str, Any]:
        """The owner's record of the Session."""
        response = await client.get(f"/sessions/{session_id}/record")
        assert response.status_code == 200, response.text
        return response.json()

    async def owner_steps(
        self, client: httpx.AsyncClient, session_id: str
    ) -> dict[str, Any]:
        """The owner's view of the Session's Steps."""
        response = await client.get(f"/sessions/{session_id}/steps")
        assert response.status_code == 200, response.text
        return response.json()

    async def answer(
        self,
        client: httpx.AsyncClient,
        session_id: str,
        answer: str = "approve",
        question_id: str | None = None,
    ) -> httpx.Response:
        """Answer as the owner: the Session's waiting Question unless named."""
        if question_id is None:
            waiting = (await self.record(client, session_id))["waiting_question"]
            assert waiting is not None
            question_id = waiting["question_id"]
        return await client.post(
            f"/sessions/{session_id}/record/questions/{question_id}/answer",
            json={"answer": answer},
        )

    async def reply(
        self, client: httpx.AsyncClient, session_id: str, question_id: str, **body: Any
    ) -> httpx.Response:
        """Answer an agent's question as the client."""
        return await client.post(
            f"/sessions/{session_id}/questions/{question_id}/answer", json=body
        )

    async def asked(
        self, client: httpx.AsyncClient, request_id: str = "req-1", **body: Any
    ) -> tuple[str, dict[str, Any]]:
        """Send a Step whose agent asks; its Session and the question."""
        response = await self.send(client, request_id, **body)
        assert response.status_code == 200, response.text
        session_id = response.json()["session_id"]
        step = await self.ended(client, session_id, request_id)
        assert step["state"] == "waiting_on_client", step
        await self.settle()
        return session_id, step["question"]

    async def open(self, client: httpx.AsyncClient, request_id: str = "open") -> str:
        """Open a Session without a Step; its id."""
        response = await client.post(
            "/sessions", json={"client_request_id": request_id, "client_label": "t"}
        )
        assert response.status_code == 200, response.text
        return response.json()["session_id"]

    async def frames(
        self, session_id: str, *, token: str | None = None
    ) -> list[dict[str, Any]]:
        """Every ``step_state`` frame of the Session so far, as its stream
        sends them."""
        logged = await self.mongo.collection("core_events").find(
            {"session_id": session_id, "record": "step"}
        )
        reader = await open_stream(self, session_id, token=token)
        frames = []
        for _ in logged:
            event = await reader.event()
            assert event is not None and event["event"] == "step_state", event
            frames.append(event["data"])
        await reader.close()
        return frames

    async def step(
        self, client: httpx.AsyncClient, session_id: str, step_id: str
    ) -> dict[str, Any]:
        response = await client.get(f"/sessions/{session_id}/steps/{step_id}")
        assert response.status_code == 200, response.text
        return response.json()

    async def ended(
        self,
        client: httpx.AsyncClient,
        session_id: str,
        step_id: str,
        *,
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        """The Step once it no longer reads ``working``."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            step = await self.step(client, session_id, step_id)
            if step["state"] != "working" or loop.time() > deadline:
                return step
            await asyncio.sleep(0.01)

    async def settle(self) -> None:
        """Wait until no Agent call of this rig is still running, and no bytes are
        still being deleted. The timeout is for a call that hangs: a call with large
        files takes seconds, and more on a busy machine."""
        async with asyncio.timeout(30):
            await self.step_path.execution.wait_idle()
            await self.step_path.files.wait_idle()


def _deps(*, sessions: Any, registry: FakeRegistry, groups: FakeGroups):
    return APIGatewayDeps(
        agent_catalog=MagicMock(),
        agent_service=registry,
        agent_matcher=MagicMock(),
        agent_group_store=groups,
        file_storage=MagicMock(),
        room_ownership_reader=MagicMock(),
        inspection_center=MagicMock(),
        chat_rooms=MagicMock(),
        room_store=MagicMock(),
        agent_selection_service=MagicMock(),
        sse_store=MagicMock(),
        sse_transport=MagicMock(),
        sessions=sessions,
    )


class StreamReader:
    """One ``GET .../events`` call on the ASGI app; ``close()`` disconnects."""

    def __init__(self, app: Any, path: str, headers: dict[str, str]) -> None:
        self._app = app
        self._path = path
        self._headers = headers
        self._disconnect = asyncio.Event()
        self._body: asyncio.Queue[bytes] = asyncio.Queue()
        self._buffer = ""
        self._started = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self.status: int | None = None
        self.headers: dict[str, str] = {}

    async def open(self) -> StreamReader:
        path, _, query = self._path.partition("?")
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": API + path,
            "raw_path": (API + path).encode(),
            "query_string": query.encode(),
            "root_path": "",
            "headers": [
                (b"host", HOST.encode()),
                *((k.lower().encode(), v.encode()) for k, v in self._headers.items()),
            ],
            "client": ("127.0.0.1", 1234),
            "server": (HOST, 80),
        }
        sent_request = False

        async def receive() -> dict[str, Any]:
            nonlocal sent_request
            if not sent_request:
                sent_request = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await self._disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                self.status = message["status"]
                self.headers = {
                    k.decode().lower(): v.decode() for k, v in message["headers"]
                }
                self._started.set()
            elif message["type"] == "http.response.body":
                body = message.get("body", b"")
                if body:
                    await self._body.put(body)
                if not message.get("more_body", False):
                    await self._body.put(b"")

        self._task = asyncio.create_task(self._app(scope, receive, send))
        await asyncio.wait_for(self._started.wait(), 5)
        return self

    async def json(self) -> Any:
        """The whole body of a response that ended, parsed."""
        chunks = []
        while True:
            chunk = await asyncio.wait_for(self._body.get(), 5)
            if not chunk:
                return json.loads(b"".join(chunks))
            chunks.append(chunk)

    async def block(self, timeout: float = 5.0) -> str | None:
        """The next SSE block; None at the end of the body."""
        while "\n\n" not in self._buffer:
            chunk = await asyncio.wait_for(self._body.get(), timeout)
            if not chunk:
                return None
            self._buffer += chunk.decode()
        block, self._buffer = self._buffer.split("\n\n", 1)
        return block

    async def event(self, timeout: float = 5.0) -> dict[str, Any] | None:
        """The next event block parsed, past keep-alives; None at the end."""
        while True:
            block = await self.block(timeout)
            if block is None:
                return None
            if block.startswith(":") or block.startswith("retry:"):
                continue
            return parse_block(block)

    async def close(self) -> None:
        self._disconnect.set()
        if self._task is not None:
            await asyncio.wait_for(self._task, 5)


def parse_block(block: str) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for line in block.split("\n"):
        key, _, value = line.partition(": ")
        fields[key] = value
    if "data" in fields:
        fields["data"] = json.loads(fields["data"])
    if "id" in fields:
        fields["id"] = int(fields["id"])
    return fields


async def open_stream(
    rig: StepRig,
    session_id: str,
    *,
    query: str = "",
    headers: dict[str, str] | None = None,
    token: str | None = None,
) -> StreamReader:
    all_headers = dict(headers or {})
    if token is not None:
        all_headers["authorization"] = f"Bearer {token}"
    path = f"/sessions/{session_id}/events" + (f"?{query}" if query else "")
    return await StreamReader(rig.app, path, all_headers).open()
