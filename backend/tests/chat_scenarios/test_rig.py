"""The rig's self-test: the setup, the agent registration, the client's
probe and its retry-safe open run against the real app on a real replica
set."""

from __future__ import annotations

import secrets
import time

import pytest

from chat.orchestrator.client import ClientApi, DirectWaits

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]


async def test_a_retried_open_returns_the_same_session_with_no_step(rig):
    agent_id, _agent = await rig.add_agent()
    assert agent_id

    api = ClientApi(
        origin=rig.origin, api_prefix=rig.api_prefix, token=rig.client_token
    )
    request_id = f"chat-room:rig-{secrets.token_hex(8)}:1"
    try:
        first = await api.open_session(
            client_request_id=request_id,
            title="Rig self-test",
            waits=DirectWaits(),
            deadline=time.monotonic() + 30,
        )
        second = await api.open_session(
            client_request_id=request_id,
            title="Rig self-test",
            waits=DirectWaits(),
            deadline=time.monotonic() + 30,
        )
    finally:
        await api.aclose()

    assert second == first
    response = await rig.owner.get(f"{rig.api_url}/sessions/{first}/steps")
    assert response.status_code == 200, response.text
    assert response.json() == {"session_id": first, "steps": []}
