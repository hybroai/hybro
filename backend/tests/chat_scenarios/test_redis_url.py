"""A start with ``backend.redis_url`` still in the configuration."""

from __future__ import annotations

import asyncio
from contextlib import aclosing, suppress

import httpx
import pytest

from tests.chat_scenarios.conftest import _started

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio(loop_scope="module"),
]


async def test_a_configured_redis_url_is_accepted_and_not_used(tmp_path_factory):
    received: list[bytes] = []

    async def connected(reader, writer) -> None:
        # Another program on the machine may connect and send nothing; a Redis
        # client sends a command.
        with suppress(TimeoutError):
            received.append(await asyncio.wait_for(reader.read(100), 5))
        writer.close()

    redis = await asyncio.start_server(connected, "127.0.0.1", 0)
    port = redis.sockets[0].getsockname()[1]
    backend = {"redis_url": f"redis://127.0.0.1:{port}/0"}
    async with redis, aclosing(_started(tmp_path_factory, backend)) as started:
        rig = await anext(started)
        async with httpx.AsyncClient(trust_env=False) as http:
            response = await http.get(f"{rig.origin}/health")

    assert b"".join(received) == b""
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "delivery_pubsub_connected": False,
        "delivery_kv_connected": False,
        "redis_runtime_connected": False,
        "redis_expected": False,
        "broker_connected": False,
        "broker_expected": False,
        "redis_service_connected": False,
        "agent_search_index_ready": True,
    }
