"""Write the store that a released Hybro leaves, and what that release answered.

``README.md`` beside this file has the commands. The script starts the release's
own backend twice on a throwaway replica set, with a new ``HYBRO_HOME`` and a
scripted agent, and sends it one request for each case over HTTP. The first run
ends with a SIGTERM while a request runs, the second with a SIGKILL. Then it
writes the collections the backend left, and the last ``GET /sessions/{id}`` of
each Session, to one Extended JSON file.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import os
import secrets
import signal
import socket
import tempfile
import tomllib
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from bson import json_util
from pymongo import MongoClient
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

HOST = "127.0.0.1"
LABEL = "Travel client"
# What the copy reads, then two it must leave alone.
COLLECTIONS = (
    "sessions",
    "rooms",
    "room_user_messages",
    "orchestrator_runs",
    "room_agent_messages",
    "room_events",
)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind((HOST, 0))
        return int(probe.getsockname()[1])


class Agent:
    """An A2A 1.0 agent; the first word of a prompt says what it does."""

    def __init__(self) -> None:
        self.port = free_port()
        self.tasks: dict[str, dict[str, Any]] = {}
        # A held stream ends when the process that reads it ends.
        self.released = asyncio.Event()
        self.held = 0
        routes = [
            Route("/.well-known/agent-card.json", self.card),
            Route("/", self.rpc, methods=["POST"]),
        ]
        self.server = uvicorn.Server(
            uvicorn.Config(
                Starlette(routes=routes),
                host=HOST,
                port=self.port,
                log_level="error",
                timeout_graceful_shutdown=1,
            )
        )

    @property
    def url(self) -> str:
        return f"http://{HOST}:{self.port}/"

    async def card(self, _request: Request) -> Response:
        return JSONResponse(
            {
                "name": "Travel agent",
                "description": "A scripted agent",
                "version": "1.0.0",
                "capabilities": {"streaming": True},
                "defaultInputModes": ["text"],
                "defaultOutputModes": ["text"],
                "skills": [
                    {
                        "id": "plan",
                        "name": "Plan",
                        "description": "Plan a trip",
                        "tags": ["travel"],
                    }
                ],
                "supportedInterfaces": [
                    {
                        "url": self.url,
                        "protocolBinding": "JSONRPC",
                        "protocolVersion": "1.0",
                    }
                ],
            }
        )

    def _answer(self, text: str, message: dict[str, Any]) -> dict[str, Any]:
        """The task as it stands after one message."""
        states = {"FAIL": "FAILED", "ASK": "INPUT_REQUIRED", "HOLD": "WORKING"}
        says = {"FAIL": "The agent broke down", "ASK": "Which city?"}
        word = "" if message.get("taskId") else text.split()[0]
        state = states.get(word, "COMPLETED")
        task: dict[str, Any] = {
            "id": message.get("taskId") or f"task-{secrets.token_hex(6)}",
            "contextId": message.get("contextId") or f"ctx-{secrets.token_hex(6)}",
            "status": {"state": f"TASK_STATE_{state}"},
        }
        if word in says:
            task["status"]["message"] = {
                "messageId": f"message-{secrets.token_hex(6)}",
                "role": "ROLE_AGENT",
                "parts": [{"text": says[word], "mediaType": "text/plain"}],
            }
        if word == "ASK":
            # v0.2.19 takes a question without this typed form for a reply.
            question = {
                "question_id": "city",
                "interaction_kind": "questionnaire",
                "prompt": says[word],
                "answer_kind": "text",
                "required": True,
            }
            task["status"]["message"]["metadata"] = {
                "hybro.ai/a2a/interaction": {
                    "schema_version": 1,
                    "interaction_id": f"city-{task['id']}",
                    "questions": [question],
                }
            }
        if state == "COMPLETED":
            reply = f"  **Reply** to: {text.strip()} \n"
            if word == "LONG":
                reply = "x" * 40_000
            task["artifacts"] = [
                {
                    "artifactId": "reply",
                    "name": "reply",
                    "parts": [{"text": reply, "mediaType": "text/plain"}],
                }
            ]
            if word == "FILE":
                raw = base64.b64encode(b"day one").decode()
                part = {"raw": raw, "filename": "plan.txt", "mediaType": "text/plain"}
                task["artifacts"].append(
                    {"artifactId": "file", "name": "plan.txt", "parts": [part]}
                )
        self.tasks[task["id"]] = task
        return task

    async def rpc(self, request: Request) -> Response:
        body = await request.json()
        params = body.get("params") or {}

        def result(value: Any) -> dict[str, Any]:
            return {"jsonrpc": "2.0", "id": body.get("id"), "result": value}

        if body["method"] in ("GetTask", "CancelTask"):
            task = self.tasks[params["id"]]
            if body["method"] == "CancelTask":
                task["status"] = {"state": "TASK_STATE_CANCELED"}
            return JSONResponse(result(task))
        message = params["message"]
        # v0.2.19 sends the prompt twice, in two parts.
        text = next(part["text"] for part in message["parts"] if part.get("text"))
        task = self._answer(text, message)
        if body["method"] == "SendMessage":
            return JSONResponse(result({"task": task}))

        async def frames() -> AsyncIterator[str]:
            yield f"data: {json.dumps(result({'task': task}))}\n\n"
            if task["status"]["state"] == "TASK_STATE_WORKING":
                self.held += 1
                await self.released.wait()

        return StreamingResponse(frames(), media_type="text/event-stream")


class Release:
    """The release's backend, and its HTTP API as a client and the owner use it."""

    def __init__(self, backend: Path, home: Path) -> None:
        self.backend = backend
        self.home = home
        self.port = free_port()
        self.http = httpx.AsyncClient(
            base_url=f"http://{HOST}:{self.port}", trust_env=False, timeout=60
        )
        self.process: asyncio.subprocess.Process | None = None
        self.agent_id = ""
        self.sessions: dict[str, str] = {}

    def configure(
        self, *, mongo_url: str, database: str, redis_url: str, tag: str
    ) -> None:
        backend: dict[str, Any] = {
            "mongodb_url": mongo_url,
            "mongodb_db_name": database,
            "frontend_origins": [f"http://{HOST}:{self.port}"],
            "hybro_file_dir": str(self.home / "files"),
            "redis_url": redis_url,
        }
        config: dict[str, Any] = {"version": 1, "backend": backend}
        if tag.startswith("v0.2."):
            # It does not start without a provider and a key. No request here uses a
            # model, and the key is no key.
            config["provider"] = {"id": "openai", "auth": "api_key"}
            config["models"] = {"text": "gpt-4o-mini"}
            key = {"provider": "openai", "auth": "api_key", "api_key": "unused"}
            self._write("auth.json", key)
        else:
            backend["bundled_agents_manifest"] = ""
        self._write("config.json", config)

    def _write(self, name: str, content: dict[str, Any]) -> None:
        path = self.home / name
        path.write_text(json.dumps(content))
        path.chmod(0o600)

    async def start(self, log: Path, *, proxy: str) -> None:
        """Start it with nothing but this machine in reach: ``proxy`` refuses every
        other host at once. The release asks Clerk for the owner's name."""
        env = {
            "HOME": str(self.home),
            "PATH": os.environ["PATH"],
            "HYBRO_HOME": str(self.home),
            "HTTP_PROXY": proxy,
            "HTTPS_PROXY": proxy,
            "NO_PROXY": f"{HOST},localhost",
        }
        with log.open("ab") as output:
            self.process = await asyncio.create_subprocess_exec(
                str(self.backend / ".venv/bin/python"),
                *("-m", "uvicorn", "main:app", "--host", HOST),
                *("--port", str(self.port)),
                cwd=self.backend,
                env=env,
                stdout=output,
                stderr=asyncio.subprocess.STDOUT,
            )
        async with asyncio.timeout(90):
            while True:
                if self.process.returncode is not None:
                    raise SystemExit(f"the backend exited; see {log}")
                with contextlib.suppress(httpx.TransportError):
                    await self.http.get("/health")
                    return
                await asyncio.sleep(0.2)

    async def stop(self, how: signal.Signals) -> None:
        if self.process is not None and self.process.returncode is None:
            self.process.send_signal(how)
            async with asyncio.timeout(90):
                await self.process.wait()

    async def api(self, method: str, path: str, **kwargs: Any) -> Any:
        response = await self.http.request(method, f"/api/v1{path}", **kwargs)
        if response.status_code != 200:
            raise SystemExit(
                f"{method} {path}: {response.status_code} {response.text[:500]}"
            )
        return response.json()

    async def read(self, name: str) -> dict[str, Any]:
        return await self.api("GET", f"/sessions/{self.sessions[name]}")

    async def send(
        self, name: str, text: str, *, request_id: str | None = None, wait: bool = True
    ) -> None:
        """Send to the Session ``name``, which the first send opens."""
        body = {
            "agent_id": self.agent_id,
            "text": text,
            "client_request_id": request_id or f"{name}-open",
        }
        if name in self.sessions:
            body["session_id"] = self.sessions[name]
        else:
            body["client_label"] = LABEL
        async with asyncio.timeout(90):
            while True:
                receipt = await self.api("POST", "/sessions/messages", json=body)
                if receipt["status"] != "busy":
                    break
                # A request reads completed shortly before its Run is over.
                await asyncio.sleep(0.2)
        self.sessions[name] = receipt["session_id"]
        async with asyncio.timeout(90):
            while wait and (await self.read(name))["state"] == "working":
                await asyncio.sleep(0.1)

    async def question(self, name: str) -> tuple[str, dict[str, Any]]:
        """The path of the Session's questions, and the one that waits."""
        record = await self.api("GET", f"/sessions/{self.sessions[name]}/record")
        path = f"/rooms/{record['conversation_id']}/hitl"
        async with asyncio.timeout(90):
            while True:
                waiting = (await self.api("GET", f"{path}/pending"))["requests"]
                if waiting:
                    return path, waiting[0]
                await asyncio.sleep(0.1)

    async def answer(self, name: str, text: str) -> None:
        path, question = await self.question(name)
        body = {
            "interaction_id": question["interaction_id"],
            "answers": [{"request_id": question["request_id"], "user_input": text}],
            "client_request_id": question["client_request_id"],
        }
        await self.api("POST", f"{path}/respond-batch", json=body)
        async with asyncio.timeout(90):
            while (await self.read(name))["state"] != "completed":
                await asyncio.sleep(0.1)

    async def reject(self, name: str) -> None:
        path, question = await self.question(name)
        interaction_id = question["interaction_id"]
        body = {
            "interaction_id": interaction_id,
            "expected_interaction_version": question["interaction_version"],
            "client_request_id": f"{name}-reject",
        }
        await self.api(
            "POST", f"{path}/interactions/{interaction_id}/cancel", json=body
        )
        async with asyncio.timeout(90):
            while (await self.read(name))["state"] != "rejected":
                await asyncio.sleep(0.1)

    async def close(self, name: str) -> None:
        await self.api("POST", f"/sessions/{self.sessions[name]}/close")


async def first_run(release: Release, agent: Agent) -> None:
    registered = await release.api(
        "POST", "/agent/registerAgent", json={"agent_url": agent.url}
    )
    release.agent_id = registered["agent"]["agent_id"]
    await release.send("done", "Plan a trip")
    await release.send("done", "Add a museum", request_id="done-2")
    await release.send("spaces", "  Plan a **short** trip \n\n- by train \n")
    await release.send("failed", "FAIL on this trip")
    await release.send("long", "LONG travel report")
    await release.send("file", "FILE with the plan")
    await release.send("answered", "ASK about the city")
    await release.answer("answered", "Kyoto of course")
    await release.send("rejected", "ASK about the budget")
    await release.reject("rejected")
    await release.send("closed", "Plan and then close")
    await release.close("closed")
    await release.send("closed_waiting", "ASK and then close")
    await release.question("closed_waiting")
    await release.close("closed_waiting")
    # The id "1" twice: a later request here, the opening one in the next.
    await release.send("one_later", "Plan the first of two")
    await release.send("one_later", "Say more on the first", request_id="1")
    await release.send("one_opens", "Plan the second of two", request_id="1")
    await release.send("waiting", "ASK and wait for me")
    await release.question("waiting")
    await hold(release, agent, "terminated")


async def hold(release: Release, agent: Agent, name: str) -> None:
    """Send a request that still runs when the backend stops."""
    held = agent.held
    await release.send(name, f"HOLD until {name}", wait=False)
    async with asyncio.timeout(90):
        while agent.held == held:
            await asyncio.sleep(0.05)
    # The Run stores the call it waits for just after it reads the first frame.
    await asyncio.sleep(1)


async def make(
    tag: str, backend: Path, mongo_url: str, redis_url: str, target: Path
) -> None:
    agent = Agent()
    serving = asyncio.create_task(agent.server.serve())
    database = f"released_{secrets.token_hex(4)}"
    mongo: MongoClient[dict[str, Any]] = MongoClient(mongo_url, tz_aware=True)
    log = Path(tempfile.gettempdir()) / f"released-sessions-{tag}.log"
    log.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(prefix="released-sessions-") as folder:
        release = Release(backend, Path(folder))
        release.configure(
            mongo_url=mongo_url, database=database, redis_url=redis_url, tag=tag
        )
        try:
            await release.start(log, proxy=agent.url)
            await first_run(release, agent)
            await release.stop(signal.SIGTERM)
            await release.start(log, proxy=agent.url)
            await hold(release, agent, "killed")
            answers = {name: await release.read(name) for name in release.sessions}
            await release.stop(signal.SIGKILL)
            store = {
                name: list(mongo[database][name].find(sort=[("_id", 1)]))
                for name in COLLECTIONS
            }
        finally:
            await release.stop(signal.SIGKILL)
            await release.http.aclose()
            agent.released.set()
            agent.server.should_exit = True
            await serving
            mongo.drop_database(database)
            mongo.close()
    content = {
        "release": tag,
        "agent_id": release.agent_id,
        "client_label": LABEL,
        "sessions": release.sessions,
        "answers": answers,
        "store": store,
    }
    target.write_text(json_util.dumps(content, indent=1, ensure_ascii=False) + "\n")
    print({name: len(rows) for name, rows in store.items()}, target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag", help="the release, such as v0.4.10")
    parser.add_argument("backend", type=Path, help="its backend, with its .venv")
    parser.add_argument("mongo_url", help="a throwaway replica set")
    parser.add_argument("target", type=Path, help="the file to write")
    parser.add_argument(
        "--redis-url", default="", help="a throwaway Redis; v0.2.19 had one"
    )
    options = parser.parse_args()
    project = tomllib.loads((options.backend / "pyproject.toml").read_text())
    if f"v{project['project']['version']}" != options.tag:
        parser.error(f"{options.backend} is not the backend of {options.tag}")
    asyncio.run(
        make(
            options.tag,
            options.backend.resolve(),
            options.mongo_url,
            options.redis_url,
            options.target,
        )
    )
