"""The scenario rig: the real app in a subprocess against a throwaway
replica-set MongoDB, set up over HTTP, with fake agents served in the
test's event loop.

The subprocess gets a fresh ``HYBRO_HOME`` and its own database, no model
provider, no bundled agents and no Redis. The rig reads only that home's
``run/machine.json``, and only its token, never ``~/.hybro``. The app's
bundled orchestrator reaches its own port through the rig's fault proxy
(``proxy.py``); ``restart`` stops the app and starts it again on the same
home, database, port and agents.

The rig sets the server parameter ``transactionLifetimeLimitSeconds`` of its
MongoDB to a few seconds, for the whole server until it stops: one more reason
that server must be a throwaway.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import secrets
import signal
import socket
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import uvicorn

from tests.chat_scenarios.proxy import FaultProxy
from tests.chat_scenarios.scripted_model import hold_key
from tests.fakes.a2a_v1 import make_agent_card
from tests.fakes.a2a_v1_agent import (
    A2A10AgentStub,
    completed_task_payload,
    input_required_task_payload,
)

BACKEND = Path(__file__).resolve().parents[2]
API_PREFIX = "/api/v1"
READY_SECONDS = 60.0
STOP_SECONDS = 10.0
PROVIDER_KEYS = ("OPENAI_API_KEY", "DEEPSEEK_API_KEY", "ANTHROPIC_API_KEY")
LOG_TAIL_BYTES = 20_000
# The most of a scenario's own app log a failure dump holds.
LOG_DUMP_BYTES = 2_000_000
SCRIPT_MODULE = "tests.chat_scenarios.scripts"
TURN_END_SECONDS = 60.0
OPEN_TURN_STATUSES = ("accepted", "running", "waiting", "canceling", "settling")
# The chat recovery pass runs this often in the rig.
WORKER_INTERVAL_SECONDS = 2
HOLD_SECONDS = 30.0
# MongoDB keeps a transaction whose client died, and its locks, until the
# transaction outlives this limit (60 s by default). A scenario that kills the
# app inside a room event's append would leave the room's next events waiting
# for that long.
RIG_TRANSACTION_LIFETIME_SECONDS = 5


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Concurrency:
    """Requests open at once across the agents that share it."""

    def __init__(self) -> None:
        self.now = 0
        self.most = 0
        self.started: list[str] = []


class ScenarioAgent(A2A10AgentStub):
    """The stub with per-request replies, for the scenarios.

    Each streamed request answers ``reply`` (the request's text when
    ``echo``), after ``delay`` seconds and after ``gate`` is set when given.
    ``fail`` ends the task ``failed`` with that text instead. With a ``gate``
    the stream names its task in a working frame first. ``acknowledge``
    makes a non-streaming agent whose send answers a working task. ``GetTask``
    answers a working task until ``gate`` is set, and then its end, also when
    nobody waits for the stream any more; with ``loses_tasks`` it knows no task,
    as an agent that keeps them in memory and started again.
    ``open_now`` and ``open_most`` count requests waiting;
    ``shared`` counts them across agents. ``files`` (``(name, mime, bytes)``)
    adds one file artifact each to a completed task; ``received_files(i)``
    gives request ``i``'s file parts.

    ``asks`` makes the agent ask: each request, and each follow-up (a
    message naming its task: an answer or a reply), takes the next ask and
    leaves the task ``input-required`` with it; with none left the task
    completes with ``reply``. An ask is ``{"question": text}`` (a free-text
    question) and optional ``"metadata"`` (the status message's metadata,
    for Hybro's interaction spec) and optional ``"message_id"`` (the status
    message's id, else a fresh one); ``"sign_in": True`` leaves the task
    ``auth-required`` (with an ``auth_challenge`` spec in the metadata).
    Follow-ups' texts are in ``follow_ups``; ``follow_up_gate``, when given,
    holds what the agent says to one until it is set. ``cancels`` are the
    tasks it was told to cancel.
    """

    def __init__(
        self,
        *,
        reply: str = "done",
        echo: bool = False,
        delay: float = 0.0,
        gate: asyncio.Event | None = None,
        fail: str | None = None,
        acknowledge: bool = False,
        loses_tasks: bool = False,
        shared: Concurrency | None = None,
        files: list[tuple[str, str, bytes]] | None = None,
        asks: list[dict[str, Any]] | None = None,
        follow_up_gate: asyncio.Event | None = None,
        **stub_options: Any,
    ) -> None:
        super().__init__(**stub_options)
        self.asks = list(asks or [])
        self.follow_ups: list[str] = []
        self.follow_up_gate = follow_up_gate
        # Each task that ended or asked, for ``GetTask``, and the context and
        # text of every task.
        self._tasks: dict[str, dict[str, Any]] = {}
        self._opened: dict[str, tuple[str, str]] = {}
        self.reply = reply
        self.echo = echo
        self.delay = delay
        self.gate = gate
        self.fail = fail
        self.acknowledge = acknowledge
        self.loses_tasks = loses_tasks
        self.shared = shared
        self.files = list(files or [])
        self.open_now = 0
        self.open_most = 0
        self.received: list[str] = []
        # Each request's message parts, in the order ``received`` has them.
        self.received_parts: list[list[dict[str, Any]]] = []
        self.started: list[str] = []

    async def _rpc(self, request: Any) -> Any:
        body = await request.json()
        method = body.get("method")
        request_id = body.get("id")
        task_of = _task_id(body)
        if method in {"SendStreamingMessage", "SendMessage"} and task_of is not None:
            # A follow-up to a task that asked: an answer or a reply.
            self.requests.append(body)
            self.follow_ups.append(_message_text(body))
            if self.follow_up_gate is not None:
                await self.follow_up_gate.wait()
            context_id = _context_id(body) or f"ctx-{secrets.token_hex(8)}"
            task = self._next(task_of, context_id)
            payload = {"jsonrpc": "2.0", "id": request_id, "result": {"task": task}}
            if method == "SendMessage":
                return _json(payload)
            from starlette.responses import StreamingResponse

            return StreamingResponse(
                _one_frame(payload), media_type="text/event-stream"
            )
        if method == "GetTask":
            self.requests.append(body)
            task = self._read(str((body.get("params") or {}).get("id") or ""))
            if task is None:
                return self._error(request_id, -32001, "TASK_NOT_FOUND")
            return _json({"jsonrpc": "2.0", "id": request_id, "result": task})
        if method == "SendStreamingMessage":
            self.requests.append(body)
            text = _message_text(body)
            self.received.append(text)
            self.received_parts.append(_message_parts(body))
            # Each request is its own task, as a real agent's is.
            task_id = f"task-{secrets.token_hex(8)}"
            context_id = _context_id(body) or f"ctx-{secrets.token_hex(8)}"
            from starlette.responses import StreamingResponse

            return StreamingResponse(
                self._reply(request_id, text, task_id, context_id),
                media_type="text/event-stream",
            )
        if method == "SendMessage" and self.acknowledge:
            self.requests.append(body)
            text = _message_text(body)
            self.received.append(text)
            self.received_parts.append(_message_parts(body))
            self.started.append(text)
            task_id = f"task-{secrets.token_hex(8)}"
            context_id = _context_id(body) or f"ctx-{secrets.token_hex(8)}"
            self._opened[task_id] = (context_id, text)
            return _json(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {"task": _working(task_id, context_id)},
                }
            )
        return await super()._rpc(request)

    @property
    def cancels(self) -> list[str]:
        return [
            body["params"]["id"]
            for body in self.requests
            if body.get("method") == "CancelTask"
        ]

    def received_files(self, index: int) -> list[tuple[str, str, bytes]]:
        """Request ``index``'s file parts as ``(name, mime, bytes)``."""

        return [
            (
                str(part.get("filename") or ""),
                str(part.get("mediaType") or ""),
                base64.b64decode(part["raw"]),
            )
            for part in self.received_parts[index]
            if "raw" in part
        ]

    def _completed(self, task_id: str, context_id: str, text: str) -> dict[str, Any]:
        task = completed_task_payload(task_id=task_id, context_id=context_id, text=text)
        for position, (name, mime, content) in enumerate(self.files):
            task["artifacts"].append(
                {
                    "artifactId": f"file-{position}",
                    "name": name,
                    "parts": [
                        {
                            "raw": base64.b64encode(content).decode("ascii"),
                            "filename": name,
                            "mediaType": mime,
                        }
                    ],
                }
            )
        return task

    async def _reply(self, request_id: Any, text: str, task_id: str, context_id: str):
        self.started.append(text)
        self._opened[task_id] = (context_id, text)
        self.open_now += 1
        self.open_most = max(self.open_most, self.open_now)
        shared = self.shared
        if shared is not None:
            shared.started.append(text)
            shared.now += 1
            shared.most = max(shared.most, shared.now)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            if self.gate is not None:
                working = {"task": _working(task_id, context_id)}
                yield _frame(request_id, working)
                await self.gate.wait()
            task = self._end(task_id)
        finally:
            self.open_now -= 1
            if shared is not None:
                shared.now -= 1
        yield _frame(request_id, {"task": task})

    def _read(self, task_id: str) -> dict[str, Any] | None:
        """The task as ``GetTask`` answers it; None when the agent has none."""

        if self.loses_tasks or task_id not in self._opened:
            return None
        if self.gate is None or self.gate.is_set() or task_id in self._tasks:
            return self._end(task_id)
        return _working(task_id, self._opened[task_id][0])

    def _end(self, task_id: str) -> dict[str, Any]:
        """How the task's first exchange ended, whoever hears of it first."""

        if task_id in self._tasks:
            return self._tasks[task_id]
        context_id, text = self._opened[task_id]
        if self.fail is not None:
            task = _failed(task_id, context_id, self.fail)
        elif self.asks:
            task = self._next(task_id, context_id)
        else:
            reply = text if self.echo else self.reply
            task = self._completed(task_id, context_id, reply)
        self._tasks[task_id] = task
        return task

    def _next(self, task_id: str, context_id: str) -> dict[str, Any]:
        """The task after one more exchange: the next ask, else completed."""

        if self.asks:
            ask = self.asks.pop(0)
            task = input_required_task_payload(
                task_id=task_id,
                context_id=context_id,
                question=ask["question"],
                metadata=ask.get("metadata"),
            )
            # Each round's status message is its own message, unless the
            # ask names one: the same id and text ask the same question.
            task["status"]["message"]["messageId"] = (
                ask.get("message_id") or f"ask-{secrets.token_hex(6)}"
            )
            if ask.get("sign_in"):
                task["status"]["state"] = "TASK_STATE_AUTH_REQUIRED"
        else:
            task = self._completed(task_id, context_id, self.reply)
        self._tasks[task_id] = task
        return task


def _frame(request_id: Any, result: dict[str, Any]) -> str:
    payload = {"jsonrpc": "2.0", "id": request_id, "result": result}
    return f"data: {json.dumps(payload)}\n\n"


async def _one_frame(payload: dict[str, Any]):
    yield f"data: {json.dumps(payload)}\n\n"


def _task_id(body: dict[str, Any]) -> str | None:
    message = (body.get("params") or {}).get("message") or {}
    value = message.get("taskId")
    return value if isinstance(value, str) and value else None


def _context_id(body: dict[str, Any]) -> str | None:
    message = (body.get("params") or {}).get("message") or {}
    value = message.get("contextId")
    return value if isinstance(value, str) and value else None


def _failed(task_id: str, context_id: str, text: str) -> dict[str, Any]:
    return {
        "id": task_id,
        "contextId": context_id,
        "status": {
            "state": "TASK_STATE_FAILED",
            "message": {
                "messageId": f"status-{task_id}",
                "role": "ROLE_AGENT",
                "parts": [{"text": text, "mediaType": "text/plain"}],
            },
        },
    }


def _turn_summary(turn: dict[str, Any] | None) -> str:
    if turn is None:
        return "no turn"
    calls = [
        (call.get("call_id"), call.get("step_state"), call.get("result"))
        for call in turn.get("calls") or []
    ]
    loop = turn.get("loop_state") or {}
    return json.dumps(
        {
            "status": turn.get("status"),
            "reason": turn.get("reason"),
            "calls": calls,
            "loop_status": loop.get("status"),
            "budget": loop.get("budget"),
        },
        default=str,
    )


def _working(task_id: str, context_id: str) -> dict[str, Any]:
    return {
        "id": task_id,
        "contextId": context_id,
        "status": {"state": "TASK_STATE_WORKING"},
    }


def _message_parts(body: dict[str, Any]) -> list[dict[str, Any]]:
    message = (body.get("params") or {}).get("message") or {}
    return [part for part in message.get("parts") or [] if isinstance(part, dict)]


def _message_text(body: dict[str, Any]) -> str:
    message = (body.get("params") or {}).get("message") or {}
    return "".join(str(part.get("text") or "") for part in message.get("parts") or [])


def _json(content: dict[str, Any]) -> Any:
    from starlette.responses import JSONResponse

    return JSONResponse(content)


class _Agent:
    def __init__(self, stub: A2A10AgentStub, server: uvicorn.Server, task) -> None:
        self.stub = stub
        self.server = server
        self.task = task


class _RecordedEvents:
    """The room's fetched rows as the snapshot fold reads a store."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    async def read_range(
        self,
        conversation_id: str,
        *,
        after: int = 0,
        limit: int = 500,
        include_skipped: bool = False,
    ) -> list[dict[str, Any]]:
        rows = [row for row in self._rows if int(row.get("room_seq") or 0) > after]
        return rows[:limit]

    async def latest_seq(self, conversation_id: str) -> int:
        return max((int(row.get("room_seq") or 0) for row in self._rows), default=0)


class Rig:
    def __init__(
        self,
        *,
        mongo_url: str,
        home: Path,
        backend: dict[str, Any] | None = None,
    ) -> None:
        self.mongo_url = mongo_url
        self.home = home
        self.backend = backend or {}
        self.record_path = home / "model-requests.jsonl"
        self.port = free_port()
        self.origin = f"http://127.0.0.1:{self.port}"
        self.proxy = FaultProxy(self.port, free_port())
        self.api_prefix = API_PREFIX
        self.api_url = self.origin + API_PREFIX
        self.database = f"hybro_rig_{secrets.token_hex(8)}"
        self.log_path = home / "app.log"
        # Where the running scenario's lines start in the module's app log.
        self.log_mark = 0
        self.client_token = ""
        self._machine_token = ""
        self.owner: httpx.AsyncClient | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._log_file: Any = None
        self._agents: list[_Agent] = []

    # -- lifecycle -------------------------------------------------------------------

    async def start(self) -> None:
        await asyncio.to_thread(self._limit_transaction_lifetime)
        self._write_home()
        await self.proxy.start()
        self._log_file = self.log_path.open("wb")
        await self._launch()
        await self._set_up()

    async def restart(
        self,
        *,
        kill: bool,
        while_down: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Stop the app (SIGKILL when ``kill``, else SIGTERM and its graceful
        window) and start it again with the same home, database, port and
        agents; the owner stays signed in. ``while_down`` runs between the
        two, for a write the app finds when it starts."""

        await self._stop_process(kill=kill)
        if while_down is not None:
            await while_down()
        (self.home / "run" / "machine.json").unlink(missing_ok=True)
        await self._launch()

    async def _launch(self) -> None:
        self._process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "tests.chat_scenarios.serve",
            "--port",
            str(self.port),
            "--script-module",
            SCRIPT_MODULE,
            "--record",
            str(self.record_path),
            "--orchestrator-origin",
            self.proxy.origin,
            cwd=BACKEND,
            env=self._environment(),
            stdout=self._log_file,
            stderr=asyncio.subprocess.STDOUT,
        )
        await self._wait_ready()

    async def _stop_process(self, *, kill: bool) -> None:
        process = self._process
        if process is None or process.returncode is not None:
            return
        process.send_signal(signal.SIGKILL if kill else signal.SIGTERM)
        try:
            await asyncio.wait_for(process.wait(), STOP_SECONDS)
        except TimeoutError:
            process.kill()
            await process.wait()

    @property
    def process(self) -> asyncio.subprocess.Process | None:
        return self._process

    async def stop(self) -> None:
        for agent in self._agents:
            agent.server.should_exit = True
        for agent in self._agents:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(agent.task, STOP_SECONDS)
        self._agents.clear()
        if self.owner is not None:
            await self.owner.aclose()
            self.owner = None
        await self._stop_process(kill=False)
        await self.proxy.stop()
        if self._log_file is not None:
            self._log_file.close()
            self._log_file = None
        await asyncio.to_thread(self._drop_database)

    def log_tail(self) -> str:
        try:
            data = self.log_path.read_bytes()
        except OSError:
            return "(no app log)"
        return data[-LOG_TAIL_BYTES:].decode("utf-8", errors="replace")

    def mark_log(self) -> None:
        """Note where the next scenario's lines start in the app log, which
        the module's scenarios share."""

        try:
            self.log_mark = self.log_path.stat().st_size
        except OSError:
            self.log_mark = 0

    def failure_dump(self) -> str:
        """What a failed scenario leaves for its diagnosis: for the last turn
        and every turn with a failed call, each call's result code and
        message, and the proxy's requests that name the turn's Session; then
        the scenario's own app log, at most ``LOG_DUMP_BYTES`` of its end,
        since pytest removes older temporary folders and the log with them."""

        lines = [f"whole app log: {self.log_path}"]
        try:
            self._dump_turns(lines)
        except Exception as exc:
            lines.append(f"(dump stopped: {type(exc).__name__})")
        lines.append(f"proxy requests (last 100): {self.proxy.requests[-100:]}")
        try:
            own = self.log_path.read_bytes()[self.log_mark :]
            log = own[-LOG_DUMP_BYTES:].decode("utf-8", errors="replace")
        except OSError as exc:
            log = f"(no app log: {type(exc).__name__})"
        lines.extend(["-- the scenario's app log --", log])
        return "\n".join(lines)

    def _dump_turns(self, lines: list[str]) -> None:
        turns = self._find("chat_turns", {})
        turns.sort(key=lambda turn: str(turn.get("updated_at")))
        failed = [
            turn
            for turn in turns
            if any(
                isinstance(call.get("result"), dict)
                and call["result"].get("error_code")
                for call in turn.get("calls") or []
            )
        ]
        chosen = {turn["turn_id"]: turn for turn in [*failed[-4:], *turns[-1:]]}
        for turn in chosen.values():
            lines.append(f"turn {_turn_summary(turn)}")
            for call in turn.get("calls") or []:
                result = call.get("result") or {}
                lines.append(
                    f"  call {call.get('call_id')} step {call.get('step_id')} "
                    f"state={call.get('step_state')} "
                    f"error_code={result.get('error_code')} "
                    f"error_message={str(result.get('error_message'))[:500]!r}"
                )
            session_id = turn.get("session_id")
            if session_id:
                seen = [
                    f"{method} {path}"
                    for method, path in self.proxy.requests
                    if session_id in path
                ]
                lines.append(f"  proxy requests naming its Session: {seen[-100:]}")

    # -- the scripted model's holds ------------------------------------------------

    async def held(self, marker: str, *, seconds: float = HOLD_SECONDS) -> None:
        """Wait until the model holds the send marked ``marker``."""

        held = self.record_path.parent / "holds" / f"{hold_key(marker)}.held"
        deadline = time.monotonic() + seconds
        while not held.exists():
            if time.monotonic() > deadline:
                raise AssertionError(
                    f"the model never held {marker}\n{self.log_tail()}"
                )
            await asyncio.sleep(0.05)

    def release(self, marker: str) -> None:
        holds = self.record_path.parent / "holds"
        holds.mkdir(exist_ok=True)
        (holds / f"{hold_key(marker)}.go").touch()

    # -- faults ----------------------------------------------------------------------

    def arm(self, point: str, action: str = "kill", *, content: str = "") -> None:
        """Make the app exit (``kill``) or raise (``raise``) at ``point``
        (``tests/chat_scenarios/faults.py``); ``content`` is what a point
        reads from its file, such as ``event_commit``'s room."""

        directory = self.home / "faults"
        directory.mkdir(exist_ok=True)
        (directory / f"{point}.{action}").write_text(content)

    def armed(self, point: str, action: str) -> bool:
        """Whether the app has not reached the armed ``point`` yet."""

        return (self.home / "faults" / f"{point}.{action}").exists()

    def disarm(self, point: str) -> None:
        for action in ("kill", "raise"):
            (self.home / "faults" / f"{point}.{action}").unlink(missing_ok=True)

    async def exited(self, *, seconds: float = TURN_END_SECONDS) -> None:
        """Wait until the app's process ended by itself (a ``kill`` fault)."""

        process = self._process
        assert process is not None
        try:
            await asyncio.wait_for(process.wait(), seconds)
        except TimeoutError:
            raise AssertionError(
                f"the app did not exit within {seconds:.0f} s\n{self.log_tail()}"
            ) from None

    async def update_turn(
        self, room_id: str, client_request_id: str, change: dict[str, Any]
    ) -> None:
        """Change a stored turn while the app is down (a seeded state)."""

        await asyncio.to_thread(
            self._update,
            "chat_turns",
            {"room_id": room_id, "client_request_id": client_request_id},
            change,
        )

    async def update_link(self, room_id: str, change: dict[str, Any]) -> None:
        """Change a room's stored Session link."""

        await asyncio.to_thread(
            self._update, "chat_room_sessions", {"room_id": room_id}, change
        )

    async def link(self, room_id: str) -> dict[str, Any] | None:
        found = await self.find("chat_room_sessions", {"room_id": room_id})
        return found[0] if found else None

    async def close_session(self, session_id: str) -> None:
        """The owner closes a Session, as the Panel does."""

        assert self.owner is not None
        response = await self.owner.post(
            f"{self.api_url}/sessions/{session_id}/record/close"
        )
        response.raise_for_status()

    async def delete_session(self, session_id: str) -> None:
        """The owner deletes a Session, as the Panel does."""

        assert self.owner is not None
        response = await self.owner.delete(
            f"{self.api_url}/sessions/{session_id}/record"
        )
        response.raise_for_status()

    async def delete_room(self, room_id: str) -> int:
        """Delete a room through the owner's route; the HTTP status."""

        assert self.owner is not None
        response = await self.owner.delete(
            f"{self.api_url}/rooms/{room_id}", timeout=120.0
        )
        return response.status_code

    async def remove(self, name: str, query: dict[str, Any]) -> None:
        await asyncio.to_thread(self._delete, name, query)

    async def update(
        self, name: str, query: dict[str, Any], change: dict[str, Any]
    ) -> None:
        await asyncio.to_thread(self._update, name, query, change)

    async def insert(self, name: str, document: dict[str, Any]) -> None:
        await asyncio.to_thread(self._insert, name, document)

    async def find(self, name: str, query: dict[str, Any]) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._find, name, query)

    # -- agents ----------------------------------------------------------------------

    async def add_agent(
        self,
        *,
        name: str = "TestAgent",
        input_modes: list[str] | None = None,
        **options: Any,
    ) -> tuple[str, ScenarioAgent]:
        """Serve a fake agent on a loopback port and register it as the owner;
        ``input_modes`` are its card's default input modes (``text``)."""

        assert self.owner is not None
        port = free_port()
        url = f"http://127.0.0.1:{port}/"
        stub = ScenarioAgent(
            card=make_agent_card(
                name=name,
                url=url,
                # An acknowledging agent answers the plain send.
                capabilities={"streaming": not options.get("acknowledge")},
                default_input_modes=input_modes,
            ),
            **options,
        )
        server = uvicorn.Server(
            uvicorn.Config(
                stub.app,
                host="127.0.0.1",
                port=port,
                lifespan="off",
                log_config=None,
                access_log=False,
                timeout_graceful_shutdown=1,
            )
        )
        task = asyncio.create_task(server.serve())
        self._agents.append(_Agent(stub, server, task))
        while not server.started:
            if task.done():
                task.result()
                raise RuntimeError("the fake agent stopped during startup")
            await asyncio.sleep(0.02)

        response = await self.owner.post(
            f"{self.api_url}/agent/registerAgent", json={"agent_url": url}
        )
        response.raise_for_status()
        body = response.json()
        agent = body.get("agent") or {}
        if not body.get("success") or not agent.get("agent_id"):
            raise RuntimeError(f"agent registration failed: {body.get('error')}")
        return agent["agent_id"], stub

    # -- setup -----------------------------------------------------------------------

    def _write_home(self) -> None:
        self.home.chmod(0o700)
        config = {
            "version": 1,
            "backend": {
                **self.backend,
                "mongodb_url": self.mongo_url,
                "mongodb_db_name": self.database,
                "frontend_origins": [self.origin],
                "bundled_agents_manifest": "",
                "orchestrator_worker_interval_seconds": WORKER_INTERVAL_SECONDS,
                # Room files stay in the rig's home, not the user-data dir.
                "hybro_file_dir": str(self.home / "files"),
            },
        }
        (self.home / "config.json").write_text(json.dumps(config))

    def _environment(self) -> dict[str, str]:
        environment = dict(os.environ)
        environment["HYBRO_HOME"] = str(self.home)
        for key in (*PROVIDER_KEYS, "HYBRO_CONTAINER"):
            environment.pop(key, None)
        return environment

    async def _wait_ready(self) -> None:
        """Any HTTP answer from ``/health`` within 60 s, then the handoff."""

        deadline = time.monotonic() + READY_SECONDS
        handoff = self.home / "run" / "machine.json"
        async with httpx.AsyncClient(trust_env=False, timeout=2.0) as http:
            while True:
                if self._process is not None and self._process.returncode is not None:
                    raise RuntimeError(
                        f"the app exited during startup\n{self.log_tail()}"
                    )
                with contextlib.suppress(httpx.TransportError):
                    await http.get(f"{self.origin}/health")
                    if handoff.exists():
                        break
                if time.monotonic() > deadline:
                    raise RuntimeError(
                        f"the app did not answer within {READY_SECONDS:.0f} s\n"
                        f"{self.log_tail()}"
                    )
                await asyncio.sleep(0.2)
        # The file names port 8000; only its token is taken.
        self._machine_token = json.loads(handoff.read_text())["token"]

    async def _set_up(self) -> None:
        email = "owner@rig.test"
        password = secrets.token_urlsafe(24)
        machine = {"X-Hybro-Machine-Token": self._machine_token}
        async with httpx.AsyncClient(trust_env=False, timeout=30.0) as http:
            response = await http.post(
                f"{self.api_url}/machine/owner",
                json={"name": "Rig Owner", "email": email, "password": password},
                headers=machine,
            )
            response.raise_for_status()
            response = await http.post(
                f"{self.api_url}/machine/clients",
                json={"name": "Rig client"},
                headers=machine,
            )
            response.raise_for_status()
            self.client_token = response.json()["token"]

        # Every request carrying the owner's cookie sends the rig's Origin.
        owner = self.owner = httpx.AsyncClient(
            trust_env=False, timeout=30.0, headers={"Origin": self.origin}
        )
        response = await owner.post(
            f"{self.api_url}/auth/sign-in",
            json={"email": email, "password": password},
        )
        response.raise_for_status()
        owner.headers["X-Hybro-Browser-Token"] = response.json()["browser_token"]

    # -- rooms and turns ----------------------------------------------------------

    async def create_room(self, agent_ids: list[str]) -> str:
        assert self.owner is not None
        response = await self.owner.post(
            f"{self.api_url}/rooms",
            json={
                "room_name": f"Rig room {secrets.token_hex(3)}",
                "room_owner_name": "Rig Owner",
                "membership_seed_input": "manual",
                "room_agent_ids": agent_ids,
            },
        )
        response.raise_for_status()
        body = response.json()
        room_id = body.get("conversation_id") or (body.get("room") or {}).get(
            "conversation_id"
        )
        if not room_id:
            raise RuntimeError(f"room creation failed: {body.get('error')}")
        return room_id

    async def send(
        self,
        room_id: str,
        text: str,
        *,
        mode: str = "direct",
        scope: dict[str, Any] | None = None,
        client_request_id: str | None = None,
        extra: dict[str, Any] | None = None,
        attachments: list[str] | None = None,
    ) -> dict[str, Any]:
        """Send through the rooms route; the acknowledgement's body.

        ``attachments`` are uploaded file ids, sent as the chat page sends
        them: a top-level ``attachments`` list of ``{"file_id": id}``.
        """

        assert self.owner is not None
        message = {
            "room_id": room_id,
            "message_id": secrets.token_hex(8),
            "message_type": "user",
            "message_content": {"message_text": text},
            **(extra or {}),
        }
        body: dict[str, Any] = {
            "message": message,
            "client_request_id": client_request_id or secrets.token_hex(8),
            "mode": mode,
            "agent_scope": scope or {"source": "room_default"},
        }
        if attachments:
            body["attachments"] = [{"file_id": file_id} for file_id in attachments]
        response = await self.owner.post(
            f"{self.api_url}/rooms/{room_id}/messages", json=body
        )
        return {"http_status": response.status_code, **response.json()}

    async def upload(self, room_id: str, name: str, mime: str, content: bytes) -> str:
        """Upload a file to the room as the owner (``POST /files/upload``);
        its chat file id."""

        assert self.owner is not None
        response = await self.owner.post(
            f"{self.api_url}/files/upload",
            data={"conversation_id": room_id},
            files={"file": (name, content, mime)},
            timeout=60.0,
        )
        response.raise_for_status()
        return response.json()["file_id"]

    async def session_files(self, session_id: str) -> list[dict[str, Any]]:
        """The File records of a Session that exists."""

        assert await self.find("core_sessions", {"session_id": session_id}), session_id
        return await self.find("core_files", {"session_id": session_id})

    async def remove_session_file(self, file_id: str) -> None:
        """Take one File of a Session away, its record and its bytes."""

        await self.remove("core_files", {"file_id": file_id})
        (path,) = (self.home / "files" / "sessions").glob(f"*/{file_id}")
        path.unlink()

    async def cancel(self, room_id: str, message_id: str) -> dict[str, Any]:
        """Stop, through ``POST /sse/message/{id}/cancel``; its status and
        body (``success``, ``message_id``, ``status``, ``outcome``)."""

        assert self.owner is not None
        response = await self.owner.post(
            f"{self.api_url}/sse/message/{message_id}/cancel", timeout=30.0
        )
        return {"http_status": response.status_code, **response.json()}

    async def active(self, room_ids: list[str]) -> list[dict[str, Any]]:
        """Each room's ``GET /rooms/{id}/active-runs``, in order."""

        assert self.owner is not None
        refs: list[dict[str, Any]] = []
        for room_id in room_ids:
            response = await self.owner.get(
                f"{self.api_url}/rooms/{room_id}/active-runs"
            )
            response.raise_for_status()
            refs.extend(response.json()["active_runs"])
        return refs

    async def badges(self) -> dict[str, str]:
        """The room list's status of each of the owner's rooms."""

        assert self.owner is not None
        response = await self.owner.get(f"{self.api_url}/rooms")
        response.raise_for_status()
        return {
            item["conversation_id"]: item["status"] for item in response.json()["items"]
        }

    # -- cards, through the rooms HITL routes ----------------------------------------

    async def cards(self, room_id: str) -> list[dict[str, Any]]:
        """``GET /rooms/{id}/hitl/pending``'s requests."""

        assert self.owner is not None
        response = await self.owner.get(f"{self.api_url}/rooms/{room_id}/hitl/pending")
        response.raise_for_status()
        return response.json()["requests"]

    async def answer_card(
        self,
        room_id: str,
        interaction_id: str,
        answers: list[dict[str, Any]],
        client_request_id: str | None,
    ) -> httpx.Response:
        """``POST /rooms/{id}/hitl/respond-batch``."""

        assert self.owner is not None
        body: dict[str, Any] = {"interaction_id": interaction_id, "answers": answers}
        if client_request_id is not None:
            body["client_request_id"] = client_request_id
        return await self.owner.post(
            f"{self.api_url}/rooms/{room_id}/hitl/respond-batch", json=body
        )

    async def cancel_card(
        self, room_id: str, interaction_id: str, expected_interaction_version: int
    ) -> httpx.Response:
        """``POST /rooms/{id}/hitl/interactions/{interaction_id}/cancel``, with
        a fresh ``client_request_id`` as the chat page sends."""

        assert self.owner is not None
        return await self.owner.post(
            f"{self.api_url}/rooms/{room_id}/hitl/interactions/{interaction_id}/cancel",
            json={
                "interaction_id": interaction_id,
                "expected_interaction_version": expected_interaction_version,
                "client_request_id": secrets.token_hex(8),
            },
        )

    # -- a check rule's ask, through the Inbox's routes --------------------------------

    async def waiting_question(self, session_id: str) -> dict[str, Any] | None:
        """``GET /sessions/{id}/record``'s oldest question for the owner."""

        assert self.owner is not None
        response = await self.owner.get(f"{self.api_url}/sessions/{session_id}/record")
        response.raise_for_status()
        return response.json()["waiting_question"]

    async def decide(
        self, session_id: str, question_id: str, answer: str
    ) -> httpx.Response:
        """``POST /sessions/{id}/record/questions/{question_id}/answer``."""

        assert self.owner is not None
        return await self.owner.post(
            f"{self.api_url}/sessions/{session_id}/record/questions/"
            f"{question_id}/answer",
            json={"answer": answer},
        )

    async def turn(self, room_id: str, client_request_id: str) -> dict[str, Any] | None:
        return await asyncio.to_thread(
            self._find_one,
            "chat_turns",
            {"room_id": room_id, "client_request_id": client_request_id},
        )

    async def turns(self, room_id: str) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._find, "chat_turns", {"room_id": room_id})

    async def ended_turn(
        self, room_id: str, client_request_id: str, *, seconds: float = TURN_END_SECONDS
    ) -> dict[str, Any]:
        """The turn once it is no longer open."""

        deadline = time.monotonic() + seconds
        while True:
            turn = await self.turn(room_id, client_request_id)
            if turn is not None and turn["status"] not in OPEN_TURN_STATUSES:
                return turn
            if time.monotonic() > deadline:
                raise AssertionError(
                    f"the turn did not end within {seconds:.0f} s: "
                    f"{_turn_summary(turn)}\n{self.log_tail()}"
                )
            await asyncio.sleep(0.1)

    async def task_stored(self, room_id: str, client_request_id: str) -> None:
        """Wait until the turn's running calls have their agents' task ids, so
        that a restart goes on with them."""

        deadline = time.monotonic() + TURN_END_SECONDS
        while time.monotonic() < deadline:
            turn = await self.turn(room_id, client_request_id)
            if turn is not None and turn.get("session_id"):
                calls = await self.find(
                    "core_agent_calls",
                    {"session_id": turn["session_id"], "state": "running"},
                )
                if calls and all(call["task_id"] for call in calls):
                    return
            await asyncio.sleep(0.05)
        raise AssertionError(f"no call has its task id\n{self.log_tail()}")

    async def rows(self, room_id: str) -> list[dict[str, Any]]:
        """The room's events, as the chat page replays them."""

        assert self.owner is not None
        rows: list[dict[str, Any]] = []
        after = 0
        while True:
            response = await self.owner.get(
                f"{self.api_url}/sse/room/{room_id}/events",
                params={"after": after, "limit": 1000},
            )
            response.raise_for_status()
            page = response.json()["events"]
            rows.extend(page)
            if len(page) < 1000:
                return rows
            after = int(page[-1]["room_seq"])

    async def snapshot(self, room_id: str) -> dict[str, Any]:
        """The room's events folded by ``delivery/snapshot.py``; a refused
        frame raises."""

        from delivery.snapshot import SnapshotService

        rows = await self.rows(room_id)
        return await SnapshotService(store=_RecordedEvents(rows)).snapshot(
            room_id, force=True
        )

    async def messages(self, room_id: str) -> list[dict[str, Any]]:
        assert self.owner is not None
        response = await self.owner.get(f"{self.api_url}/rooms/{room_id}/messages")
        response.raise_for_status()
        return response.json().get("message_list") or []

    def model_requests(self, marker: str | None = None) -> list[dict[str, Any]]:
        """The scripted model's requests, one per line of the record file."""

        if not self.record_path.exists():
            return []
        lines = [
            json.loads(line)
            for line in self.record_path.read_text().splitlines()
            if line.strip()
        ]
        return [line for line in lines if marker is None or line["marker"] == marker]

    def _find_one(self, name: str, query: dict[str, Any]) -> dict[str, Any] | None:
        from pymongo import MongoClient

        client: MongoClient = MongoClient(self.mongo_url, serverSelectionTimeoutMS=5000)
        try:
            return client[self.database][name].find_one(query, {"_id": 0})
        finally:
            client.close()

    def _find(self, name: str, query: dict[str, Any]) -> list[dict[str, Any]]:
        from pymongo import MongoClient

        client: MongoClient = MongoClient(self.mongo_url, serverSelectionTimeoutMS=5000)
        try:
            return list(client[self.database][name].find(query, {"_id": 0}).limit(1000))
        finally:
            client.close()

    def _update(self, name: str, query: dict[str, Any], change: dict[str, Any]) -> None:
        from pymongo import MongoClient

        client: MongoClient = MongoClient(self.mongo_url, serverSelectionTimeoutMS=5000)
        try:
            result = client[self.database][name].update_one(query, change)
            assert result.matched_count == 1, query
        finally:
            client.close()

    def _delete(self, name: str, query: dict[str, Any]) -> None:
        from pymongo import MongoClient

        client: MongoClient = MongoClient(self.mongo_url, serverSelectionTimeoutMS=5000)
        try:
            client[self.database][name].delete_many(query)
        finally:
            client.close()

    def _insert(self, name: str, document: dict[str, Any]) -> None:
        from pymongo import MongoClient

        client: MongoClient = MongoClient(self.mongo_url, serverSelectionTimeoutMS=5000)
        try:
            client[self.database][name].insert_one(dict(document))
        finally:
            client.close()

    def _limit_transaction_lifetime(self) -> None:
        from pymongo import MongoClient
        from pymongo.errors import OperationFailure

        client: MongoClient = MongoClient(self.mongo_url, serverSelectionTimeoutMS=5000)
        try:
            client.admin.command(
                "setParameter",
                1,
                transactionLifetimeLimitSeconds=RIG_TRANSACTION_LIFETIME_SECONDS,
            )
        except OperationFailure as exc:
            raise RuntimeError(
                "the rig's MongoDB must let it run setParameter "
                "(transactionLifetimeLimitSeconds): use a throwaway server"
            ) from exc
        finally:
            client.close()

    def _drop_database(self) -> None:
        from pymongo import MongoClient

        client: MongoClient = MongoClient(self.mongo_url, serverSelectionTimeoutMS=5000)
        try:
            client.drop_database(self.database)
        finally:
            client.close()
