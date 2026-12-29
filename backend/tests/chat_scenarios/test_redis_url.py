"""A start with ``backend.redis_url`` still in the configuration."""

from __future__ import annotations

from contextlib import aclosing

import httpx
import pytest

from tests.chat_scenarios.conftest import _started

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio(loop_scope="module"),
]


async def test_a_start_with_an_old_redis_url_reports_the_released_health(
    tmp_path_factory,
):
    backend = {"redis_url": "redis://127.0.0.1:6379/0"}
    async with aclosing(_started(tmp_path_factory, backend)) as started:
        rig = await anext(started)
        async with httpx.AsyncClient(trust_env=False) as http:
            response = await http.get(f"{rig.origin}/health")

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
