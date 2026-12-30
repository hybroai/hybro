"""The real lifespan of ``container.py`` on fakes, and a log of what it does.

``LifespanRig`` starts and stops the runtime as ``main.lifespan`` does. The code
under test is the real one; only what leaves the process is fake: MongoDB is
``LifespanMongo``, no agent answers, and no port is scanned.

``log`` holds what happened, in order: ``begin <step>`` and ``end <step>`` for the
methods in ``STEPS``, and ``mongo <collection>.<method>`` for each operation of the
database. ``before`` and ``after`` hold hooks by step name, for a test that makes a
step fail or wait; a step that fails in ``after`` has done its work, so it is in the
log as ended. ``given`` holds the keyword arguments of a step's last call, and
``returned`` what an awaited one answered.

The steps are watched on the classes that own them, never by a name in
``container.py``, so the wiring may move between functions and modules.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from copy import deepcopy
from functools import wraps
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
from pymongo.errors import CollectionInvalid

import container
from agent.bundled import BundledAgentService
from agent.health import AgentHealthService
from approval import Approval
from chat.orchestrator.deletion import ChatRoomStateOwner
from chat.orchestrator.facade import ChatOrchestrator
from chat.service import chat_service
from common.config.loader import Settings
from common.observability import logging as observability
from common.observability.logging import StructuredFormatter
from common.observability.sinks import RingBufferSink, SinkHandler
from conversation.repository.indexes import (
    TIMELINE_MIGRATION_MARKER_ID,
    TIMELINE_MIGRATION_VERSION,
)
from conversation.repository.room_epochs import reset_room_epoch_store
from dal.mongo import MongoDALImpl
from delivery.facade import DeliveryFacade
from diagnostics.store_sink import StoreSink
from events import MongoEventLog
from execution import Execution
from files import Files
from jobs.cleanup_orphaned_uploads import OrphanedUploadCleaner, orphaned_upload_cleaner
from llm_gateway.provider_runtime import ProviderRuntime
from llm_gateway.setup_api import BrowserSetup
from local_agents import HostPortScanner, LocalAgentService
from session import SessionService
from tests.fakes.mongo_collection import FakeMongo

Hook = Callable[[], Awaitable[None] | None]


class LifespanMongo(FakeMongo):
    """``MongoDALImpl``'s life over the in-memory store.

    Like the real one it refuses work before ``connect`` and after ``close``;
    ``refused`` lists that work, since a background task may swallow the error.
    Each operation yields to the event loop once, as a network call does, so a
    background task that starts too early really runs too early.
    """

    def __init__(self, log: list[str], rows: dict[str, list[dict]], **options: Any):
        super().__init__(rows, **options)
        self.log = log
        self.connected = False
        self.reachable = True
        self.refused: list[str] = []
        self.capped: set[str] = set()
        # The task whose operations ``operations`` lists; the background tasks'
        # own are only in ``log``.
        self.starter: asyncio.Task[Any] | None = None
        self.operations: list[str] = []
        self.fail_at: int | None = None

    async def connect(self) -> None:
        self.connected = True
        await self.operation("connect")

    async def ping(self) -> bool:
        await self.operation("ping")
        return self.reachable

    async def close(self) -> None:
        self.connected = False

    async def supports_transactions(self) -> bool:
        await self.operation("supports_transactions")
        return await super().supports_transactions()

    async def operation(self, name: str) -> None:
        self.log.append(f"mongo {name}")
        if not self.connected:
            self.refused.append(name)
            raise ConnectionError("MongoDB client is not connected")
        await asyncio.sleep(0)
        if asyncio.current_task() is self.starter:
            self.operations.append(name)
            if len(self.operations) == self.fail_at:
                raise ConnectionError(f"lost at {name}")

    def collection(self, name: str) -> Any:
        if not self.connected:
            self.refused.append(name)
            raise ConnectionError("MongoDB client is not connected")
        return _Collection(self, super().collection(name))

    def names(self) -> list[str]:
        return [
            name
            for name, stored in self.collections.items()
            if stored.rows or len(stored.indexes) > 1 or name in self.capped
        ]

    def stored(self, name: str) -> Any:
        """The collection itself, for a test that writes before the start."""
        return super().collection(name)

    def rows(self, name: str) -> list[dict[str, Any]]:
        """A copy of the stored rows, which an update changes in place; also after
        ``close``."""
        stored = self.collections.get(name)
        return deepcopy(stored.rows) if stored is not None else []


class _Collection:
    """One collection, or its raw form: every method is an ``operation``."""

    def __init__(self, mongo: LifespanMongo, inner: Any) -> None:
        self._mongo, self._inner = mongo, inner
        self.name = inner.name

    @property
    def raw_collection(self) -> _RawCollection:
        return _RawCollection(self._mongo, self._inner.raw_collection)

    async def aggregate(self, pipeline: list[dict]) -> list[dict]:
        """No start check finds a duplicate or a bad row."""
        await self._mongo.operation(f"{self.name}.aggregate")
        return []

    def __getattr__(self, method: str) -> Any:
        inner = getattr(self._inner, method)

        async def call(*args: Any, **kwargs: Any) -> Any:
            index = f" {kwargs['name']}" if method == "create_index" else ""
            await self._mongo.operation(f"{self.name}.{method}{index}")
            return await inner(*args, **kwargs)

        return call


class _RawCollection(_Collection):
    @property
    def database(self) -> Any:
        mongo = self._mongo

        async def list_collection_names() -> list[str]:
            await mongo.operation("list_collection_names")
            return mongo.names()

        async def create_collection(name: str, **_options: Any) -> None:
            await mongo.operation(f"{name}.create_collection")
            if name in mongo.names():
                raise CollectionInvalid(f"collection {name} already exists")
            mongo.capped.add(name)

        return SimpleNamespace(
            list_collection_names=list_collection_names,
            create_collection=create_collection,
        )

    async def options(self) -> dict[str, Any]:
        await self._mongo.operation(f"{self.name}.options")
        return {"capped": self.name in self._mongo.capped}

    async def insert_many(
        self, documents: list[dict], *, ordered: bool = True, session: Any = None
    ) -> Any:
        await self._mongo.operation(f"{self.name}.insert_many")
        return await self._inner.insert_many(documents, session=session)

    async def replace_one(self, query: dict, document: dict) -> Any:
        """No transaction: the room epochs are the one user."""
        replaced = await self.find_one(query) is not None
        if replaced:
            await self._inner.delete_many(query)
            await self._inner.insert_one(document)
        return SimpleNamespace(modified_count=int(replaced))

    def find(self, *args: Any, **kwargs: Any) -> Any:
        cursor = self._inner.find(*args, **kwargs)

        async def to_list(length: int | None) -> list[dict]:
            await self._mongo.operation(f"{self.name}.find")
            return await cursor.to_list(length)

        return SimpleNamespace(to_list=to_list)


# Step name -> the method that is the step.
STEPS: dict[str, tuple[type, str]] = {
    "diagnostics store start": (StoreSink, "start"),
    "diagnostics store stop": (StoreSink, "stop"),
    "delivery build": (DeliveryFacade, "__init__"),
    "delivery drain": (DeliveryFacade, "drain"),
    "delivery stop": (DeliveryFacade, "stop"),
    "provider runtime build": (ProviderRuntime, "__init__"),
    "provider runtime start": (ProviderRuntime, "start"),
    "provider runtime stop": (ProviderRuntime, "stop"),
    "sign-ins close": (BrowserSetup, "aclose"),
    "agent health start": (AgentHealthService, "start"),
    "agent health stop": (AgentHealthService, "stop"),
    "local agents start": (LocalAgentService, "start"),
    "local agents stop": (LocalAgentService, "stop"),
    "bundled agents start": (BundledAgentService, "start"),
    "bundled agents stop": (BundledAgentService, "stop"),
    "upload cleaner start": (OrphanedUploadCleaner, "start"),
    "upload cleaner stop": (OrphanedUploadCleaner, "stop"),
    "agent calls build": (Execution, "__init__"),
    # ``create_step_path`` binds its parts last.
    "step path build": (Approval, "bind"),
    "start pass": (SessionService, "start_pass"),
    "questions start": (Approval, "start"),
    "questions stop": (Approval, "stop"),
    "agent calls stop": (Execution, "stop"),
    "files stop": (Files, "stop"),
    "event log close": (MongoEventLog, "close"),
    "chat orchestrator build": (ChatOrchestrator, "__init__"),
    "chat orchestrator start": (ChatOrchestrator, "start"),
    "chat orchestrator close": (ChatOrchestrator, "aclose"),
    "room state wait": (ChatRoomStateOwner, "delete_room_state"),
    "mongo close": (LifespanMongo, "close"),
}


# Ends a start, a stop or a wait that hangs. No test measures time.
HANG_SECONDS = 30

# A start refuses a database with room messages that has no such record.
MIGRATED = {
    "_id": TIMELINE_MIGRATION_MARKER_ID,
    "version": TIMELINE_MIGRATION_VERSION,
    "status": "complete",
    "collections": {
        name: {"scanned": 1, "correct": 1}
        for name in ("room_user_messages", "room_agent_messages")
    },
}

MANIFEST = "agents:\n  echo_agent: {service: echo-agent, port: 7004, requires: none}\n"


class LifespanRig:
    def __init__(self, monkeypatch: Any, tmp_path: Path) -> None:
        self.log: list[str] = []
        self.before: dict[str, Hook] = {}
        self.after: dict[str, Hook] = {}
        self.mongo: LifespanMongo | None = None
        self.http_clients: list[httpx.AsyncClient] = []
        self.given: dict[str, dict[str, Any]] = {}
        self.returned: dict[str, Any] = {}
        self.sinks = SinkHandler(
            StructuredFormatter(output_format="json", environment="test"),
            RingBufferSink(),
        )
        self.settings: dict[str, Any] = {
            "hybro_file_dir": str(tmp_path / "files"),
            "local_agent_discovery_enabled": True,
            "bundled_agents_manifest": str(tmp_path / "agents.yaml"),
            "machine_handoff_file": str(tmp_path / "run" / "machine.json"),
            "machine_handoff_by_backend": True,
            "shutdown_drain_seconds": 0.001,
        }
        self.handoff = tmp_path / "run" / "machine.json"
        (tmp_path / "agents.yaml").write_text(MANIFEST)
        self._tasks: set[asyncio.Task[Any]] = set()
        self.new_process()
        self._replace_the_outside(monkeypatch)
        for name, (owner, method) in STEPS.items():
            monkeypatch.setattr(owner, method, self._watched(name, owner, method))

    def _replace_the_outside(self, monkeypatch: Any) -> None:
        def forwarded(method: str) -> Any:
            return lambda _real, *args: getattr(self.mongo, method)(*args)

        # On the class, so that no import of it reaches a real server.
        for method in vars(MongoDALImpl):
            if not method.startswith("_"):
                monkeypatch.setattr(MongoDALImpl, method, forwarded(method))
        monkeypatch.setattr(observability, "_sink_handler", self.sinks)
        logging.getLogger().addHandler(self.sinks)

        async def no_open_ports(_scanner: Any) -> list[int]:
            return []

        monkeypatch.setattr(HostPortScanner, "scan_open_ports", no_open_ports)
        opened = httpx.AsyncClient.__init__

        # ``a2a_adapter`` reads the signature to choose its guarded transport.
        @wraps(opened)
        def open_client(client: httpx.AsyncClient, *args: Any, **kwargs: Any) -> None:
            opened(client, *args, **kwargs)
            self.http_clients.append(client)

        monkeypatch.setattr(httpx.AsyncClient, "__init__", open_client)

    def _watched(self, name: str, owner: type, method: str) -> Any:
        original = getattr(owner, method)

        if inspect.iscoroutinefunction(original):

            @wraps(original)
            async def step(*args: Any, **kwargs: Any) -> Any:
                self.log.append(f"begin {name}")
                self.given[name] = kwargs
                await self._run(self.before.get(name))
                result = await original(*args, **kwargs)
                self.returned[name] = result
                self.log.append(f"end {name}")
                await self._run(self.after.get(name))
                return result

            return step

        @wraps(original)
        def sync_step(*args: Any, **kwargs: Any) -> Any:
            self.log.append(f"begin {name}")
            self.given[name] = kwargs
            if hook := self.before.get(name):
                hook()
            result = original(*args, **kwargs)
            self.log.append(f"end {name}")
            if hook := self.after.get(name):
                hook()
            return result

        return sync_step

    @staticmethod
    async def _run(hook: Hook | None) -> None:
        if hook is not None and (waiting := hook()) is not None:
            await waiting

    # -- the process ---------------------------------------------------------------

    def new_process(self, *, transactions: bool = True, **rows: list[dict]) -> None:
        """A new app over a database that holds ``rows``, and an empty log."""
        self.log.clear()
        self.mongo = LifespanMongo(self.log, rows, transactions=transactions)
        self.state = SimpleNamespace(llm_turn_gateway=None, orchestrator_origin=None)
        self.app = SimpleNamespace(state=self.state)

    async def start(self) -> None:
        self._tasks = asyncio.all_tasks()
        self.mongo.starter = asyncio.current_task()
        self.runtime = container.ApplicationRuntime(settings=Settings(**self.settings))
        async with asyncio.timeout(HANG_SECONDS):
            await container.startup_runtime(self.app, self.runtime)
        self.log.append("end start")

    async def stop(self) -> None:
        async with asyncio.timeout(HANG_SECONDS):
            await container.shutdown_runtime(self.app, self.runtime)

    async def until(self, condition: Callable[[], bool]) -> None:
        """Let the background tasks run until ``condition`` holds."""
        async with asyncio.timeout(HANG_SECONDS):
            while not condition():
                await asyncio.sleep(0)

    def forget(self) -> None:
        """Clear what a lifespan leaves in process-wide objects."""
        logging.getLogger().removeHandler(self.sinks)
        chat_service.reset_bindings()
        reset_room_epoch_store()
        orphaned_upload_cleaner.__init__()

    # -- what is left ----------------------------------------------------------------

    def left_open(self) -> list[str]:
        """What the lifespan opened and did not close, as the process sees it."""
        left = [
            f"task {task.get_name()}"
            for task in asyncio.all_tasks() - self._tasks
            if not task.done()
        ]
        left += [
            "an HTTP client" for client in self.http_clients if not client.is_closed
        ]
        if self.mongo.connected:
            left.append("the MongoDB connection")
        if self.sinks._sinks:  # noqa: SLF001
            left.append("the diagnostics store on the log")
        if self.handoff.exists():
            left.append("the machine handoff file")
        return left


@asynccontextmanager
async def lifespan_rig(monkeypatch: Any, tmp_path: Path) -> AsyncIterator[LifespanRig]:
    """A rig for one test."""
    rig = LifespanRig(monkeypatch, tmp_path)
    try:
        yield rig
    finally:
        rig.forget()


__all__ = ["MIGRATED", "STEPS", "LifespanMongo", "LifespanRig", "lifespan_rig"]
