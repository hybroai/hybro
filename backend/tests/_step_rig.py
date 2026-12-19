"""The app with the step path over the fake Mongo and a scripted agent.

``StepRig`` builds the production app (``main.create_app``) and binds what the
``/sessions`` routes read: the client registry, the owner account, and the
step path ``container.create_step_path`` composes. The agent is the scripted
``A2A10AgentStub`` served as ``bounded_http._network_transport``, so the
bounded transport, its caps and the destination check stay in the path; the
autouse fake DNS answers ``agent.test``.

``StreamReader`` calls the ASGI app directly for ``GET .../events``: httpx's
``ASGITransport`` returns only when the app finishes, and a stream does not.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx

import main
from a2a_adapter import bounded_http
from api_gateway.dependencies import APIGatewayDeps
from client import ClientService
from common.dto.agent import AgentInfo
from tests.conftest import LOCAL_TEST_USER
from tests.fakes.a2a_v1 import make_agent_card
from tests.fakes.a2a_v1_agent import A2A10AgentStub, completed_task_payload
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


class FakeRegistry:
    """The agent registry the resolver reads."""

    def __init__(self) -> None:
        self.agents: dict[str, AgentInfo] = {}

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
    ) -> None:
        from api_gateway.owner_session import get_current_user, get_optional_user
        from container import create_step_path

        self.stub = stub if stub is not None else streaming_stub()
        self.mongo = mongo or FakeMongo()
        self.app = main.create_app()
        self.app.dependency_overrides[get_current_user] = lambda: LOCAL_TEST_USER
        self.app.dependency_overrides[get_optional_user] = lambda: LOCAL_TEST_USER
        self.clients = ClientService(
            store_with_requirement(required=token_required), auth_mode="mock"
        )
        self.app.state.client_registry = self.clients
        self.app.state.owner_account = build_service(store=store_with_owner())
        self.registry = FakeRegistry()
        self.registry.add()
        self.groups = FakeGroups()
        self.sleeps: list[float] = []

        async def no_sleep(seconds: float) -> None:
            self.sleeps.append(seconds)

        self.step_path = create_step_path(
            mongo=self.mongo,
            clients=self.clients,
            secret_values=lambda: secret_values,
            sleep=no_sleep,
        )
        self.app.state.api_gateway_deps = _deps(
            sessions=self.step_path.sessions,
            registry=self.registry,
            groups=self.groups,
        )
        monkeypatch.setattr(
            bounded_http,
            "_network_transport",
            transport or (lambda: self.stub.transport()),
        )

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
        """Wait until no Agent call of this rig is still running."""
        await self.step_path.execution.wait_idle()


def _deps(*, sessions: Any, registry: FakeRegistry, groups: FakeGroups):
    return APIGatewayDeps(
        agent_catalog=MagicMock(),
        agent_service=registry,
        agent_matcher=MagicMock(),
        capability_issue_service=MagicMock(),
        agent_group_store=groups,
        file_storage=MagicMock(),
        room_ownership_reader=MagicMock(),
        inspection_center=MagicMock(),
        chat_rooms=MagicMock(),
        room_store=MagicMock(),
        agent_selection_service=MagicMock(),
        sse_store=MagicMock(),
        sse_transport=MagicMock(),
        agent_exclusion_reader=MagicMock(
            get_excluded_agent_ids=AsyncMock(return_value=frozenset())
        ),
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
