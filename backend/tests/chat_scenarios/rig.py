"""The scenario rig: the real app in a subprocess against a throwaway
replica-set MongoDB, set up over HTTP, with fake agents served in the
test's event loop.

The subprocess gets a fresh ``HYBRO_HOME`` and its own database, no model
provider, no bundled agents and no Redis. The rig reads only that home's
``run/machine.json``, and only its token, never ``~/.hybro``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import secrets
import signal
import socket
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import uvicorn

from tests.fakes.a2a_v1 import make_agent_card
from tests.fakes.a2a_v1_agent import A2A10AgentStub

BACKEND = Path(__file__).resolve().parents[2]
API_PREFIX = "/api/v1"
READY_SECONDS = 60.0
STOP_SECONDS = 10.0
PROVIDER_KEYS = ("OPENAI_API_KEY", "DEEPSEEK_API_KEY", "ANTHROPIC_API_KEY")
LOG_TAIL_BYTES = 20_000


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class _Agent:
    def __init__(self, stub: A2A10AgentStub, server: uvicorn.Server, task) -> None:
        self.stub = stub
        self.server = server
        self.task = task


class Rig:
    def __init__(self, *, mongo_url: str, home: Path) -> None:
        self.mongo_url = mongo_url
        self.home = home
        self.port = free_port()
        self.origin = f"http://127.0.0.1:{self.port}"
        self.api_prefix = API_PREFIX
        self.api_url = self.origin + API_PREFIX
        self.database = f"hybro_rig_{secrets.token_hex(8)}"
        self.log_path = home / "app.log"
        self.client_token = ""
        self._machine_token = ""
        self.owner: httpx.AsyncClient | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._log_file: Any = None
        self._agents: list[_Agent] = []

    # -- lifecycle -------------------------------------------------------------------

    async def start(self) -> None:
        self._write_home()
        self._log_file = self.log_path.open("wb")
        self._process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "tests.chat_scenarios.serve",
            "--port",
            str(self.port),
            cwd=BACKEND,
            env=self._environment(),
            stdout=self._log_file,
            stderr=asyncio.subprocess.STDOUT,
        )
        await self._wait_ready()
        await self._set_up()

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
        process = self._process
        if process is not None and process.returncode is None:
            process.send_signal(signal.SIGTERM)
            try:
                await asyncio.wait_for(process.wait(), STOP_SECONDS)
            except TimeoutError:
                process.kill()
                await process.wait()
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

    # -- agents ----------------------------------------------------------------------

    async def add_agent(self, **stub_options: Any) -> tuple[str, A2A10AgentStub]:
        """Serve a fake agent on a loopback port and register it as the owner."""

        assert self.owner is not None
        port = free_port()
        url = f"http://127.0.0.1:{port}/"
        stub = A2A10AgentStub(
            card=make_agent_card(url=url, capabilities={"streaming": True}),
            **stub_options,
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
                "mongodb_url": self.mongo_url,
                "mongodb_db_name": self.database,
                "frontend_origins": [self.origin],
                "bundled_agents_manifest": "",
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

    def _drop_database(self) -> None:
        from pymongo import MongoClient

        client: MongoClient = MongoClient(self.mongo_url, serverSelectionTimeoutMS=5000)
        try:
            client.drop_database(self.database)
        finally:
            client.close()
