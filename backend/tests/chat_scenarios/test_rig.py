"""The rig's self-test: the setup, the agent registration, the client's
probe and its retry-safe open run against the real app on a real replica
set."""

from __future__ import annotations

import asyncio
import secrets
import time

import pytest

from chat.orchestrator.client import ClientApi, DirectWaits
from tests.chat_scenarios.checks import NEEDS_STEP

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]


# The bundled orchestrator's own Client API routes (plan 5.3).
SELF_CALL_ROUTES = ("route=/api/v1/agents/discovery", "route=/api/v1/sessions")


async def test_startup_makes_no_request_to_its_own_port(rig):
    # Runs first: no turn exists yet, so nothing may have called the app's
    # Client API (plan 5.3: building the orchestrator makes no HTTP call).
    log = rig.log_path.read_text(errors="replace")
    assert "event=chat_orchestrator_ready" in log
    assert not [
        line for line in log.splitlines() if any(r in line for r in SELF_CALL_ROUTES)
    ]


@NEEDS_STEP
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
    assert response.json() == {"session_id": first, "steps": [], "total_steps": 0}


# -- B4: the fault proxy, the model's hold and a restart -----------------------


async def _send(rig, room_id, tag):
    request_id = secrets.token_hex(8)
    ack = await rig.send(room_id, f"hi {tag}", client_request_id=request_id)
    assert ack["success"] is True, ack
    return request_id


@NEEDS_STEP
async def test_the_app_reaches_its_own_port_through_the_proxy(rig):
    from tests.chat_scenarios.checks import finished, marker

    agent_id, _agent = await rig.add_agent(name="ProxyAgent")
    room_id = await rig.create_room([agent_id])
    tag = marker("text")

    request_id = await _send(rig, room_id, tag)
    done = await finished(rig, room_id, request_id, tag)

    assert done.turn["status"] == "completed"
    assert rig.proxy.seen("GET", "/health") >= 1
    assert rig.proxy.seen("POST", "/api/v1/sessions") >= 1


@NEEDS_STEP
async def test_a_fault_answers_the_chosen_route_and_the_rest_pass(rig):
    from tests.chat_scenarios.checks import finished, marker
    from tests.chat_scenarios.proxy import Fault, coded

    agent_id, _agent = await rig.add_agent(name="FaultAgent")
    room_id = await rig.create_room([agent_id])
    tag = marker("text")
    fault = rig.proxy.add(
        Fault("GET", "/api/v1/agents/discovery", **coded(503, "busy"), times=1)
    )
    try:
        request_id = await _send(rig, room_id, tag)
        done = await finished(rig, room_id, request_id, tag)
    finally:
        rig.proxy.clear()

    # The client retried the 503 and the second discovery passed through.
    assert fault.hits == 1
    assert done.turn["status"] == "completed"


async def test_the_proxy_counts_only_the_apps_own_requests():
    from tests.chat_scenarios.proxy import FaultProxy

    proxy = FaultProxy(upstream_port=0, port=0)
    # Something outside the rig knocks on the proxy's port.
    proxy.requests.append(("GET", "/.well-known/agent-card.json"))
    assert proxy.own_requests() == []

    proxy.requests += [("GET", "/health"), ("POST", "/api/v1/sessions")]
    assert proxy.own_requests() == [("GET", "/health"), ("POST", "/api/v1/sessions")]


@NEEDS_STEP
async def test_the_model_holds_until_the_test_releases_it(rig):
    from tests.chat_scenarios.checks import finished, marker

    agent_id, _agent = await rig.add_agent(name="HoldAgent")
    room_id = await rig.create_room([agent_id])
    tag = marker("held_text")

    request_id = await _send(rig, room_id, tag)
    await rig.held(tag)
    held = await rig.turn(room_id, request_id)
    assert held is not None and held["status"] == "running"
    rig.release(tag)
    done = await finished(rig, room_id, request_id, tag)

    assert done.turn["status"] == "completed"
    assert done.answer()["message_content"]["message_text"] == "Held then done."


@NEEDS_STEP
async def test_the_proxy_refuses_while_the_app_is_down_and_a_restart_keeps_the_rig(
    rig,
):
    import httpx

    from tests.chat_scenarios.checks import finished, marker

    agent_id, _agent = await rig.add_agent(name="RestartAgent")
    room_id = await rig.create_room([agent_id])
    port = rig.port

    await rig._stop_process(kill=True)
    async with httpx.AsyncClient(trust_env=False, timeout=5.0) as http:
        with pytest.raises(httpx.TransportError):
            await http.get(f"{rig.proxy.origin}/health")
    (rig.home / "run" / "machine.json").unlink(missing_ok=True)
    await rig._launch()

    assert rig.port == port
    tag = marker("text")
    request_id = await _send(rig, room_id, tag)
    done = await finished(rig, room_id, request_id, tag)
    assert done.turn["status"] == "completed"

    await rig.restart(kill=False)
    tag = marker("text")
    request_id = await _send(rig, room_id, tag)
    done = await finished(rig, room_id, request_id, tag)
    assert done.turn["status"] == "completed"


# -- B6: files through the rig ------------------------------------------------------


async def _step_end(api, session_id, step_id, *, seconds=30.0):
    deadline = time.monotonic() + seconds
    while True:
        status = await api.read_step(
            session_id,
            step_id,
            waits=DirectWaits(),
            deadline=time.monotonic() + 30,
        )
        if status.state in {"completed", "failed", "canceled", "closed"}:
            return status
        if time.monotonic() > deadline:
            raise AssertionError(f"the Step did not end: {status.state}")
        await asyncio.sleep(0.2)


@NEEDS_STEP
async def test_a_step_with_files_reaches_the_agent_and_returns_reply_files(rig):
    # The stub's file artifact and the core's decode, before any
    # orchestrator code depends on them (B6 plan, commit 1).
    agent_id, agent = await rig.add_agent(
        name="FileSelfCheck",
        input_modes=["text", "file"],
        files=[("out.csv", "text/csv", b"a,b\n1,2\n")],
    )
    api = ClientApi(
        origin=rig.origin, api_prefix=rig.api_prefix, token=rig.client_token
    )
    try:
        session_id = await api.open_session(
            client_request_id=f"rig-files-{secrets.token_hex(8)}",
            title="Rig files",
            waits=DirectWaits(),
            deadline=time.monotonic() + 30,
        )
        added = await api.add_file(
            session_id,
            name="notes.txt",
            mime_type="text/plain",
            content=b"hello file",
            waits=DirectWaits(),
            deadline=time.monotonic() + 30,
        )
        step_id = f"rig-step-{secrets.token_hex(8)}"
        await api.send_step(
            {
                "session_id": session_id,
                "agent_id": agent_id,
                "text": "read the file",
                "client_request_id": step_id,
                "files": [added.file_id],
            },
            waits=DirectWaits(),
            deadline=time.monotonic() + 30,
        )
        ended = await _step_end(api, session_id, step_id)
    finally:
        await api.aclose()

    assert ended.state == "completed", ended
    assert agent.received == ["read the file"]
    # The agent gets the Session file by its id, with its bytes and MIME.
    assert agent.received_files(0) == [(added.file_id, "text/plain", b"hello file")]
    [returned] = ended.reply_files
    assert (returned.name, returned.mime_type, returned.size_bytes) == (
        "out.csv",
        "text/csv",
        8,
    )
    # The owner downloads a returned file.
    response = await rig.owner.get(f"{rig.api_url}/files/{returned.file_id}/content")
    assert response.status_code == 200, response.text
    assert response.content == b"a,b\n1,2\n"
    assert {f["file_id"] for f in await rig.session_files(session_id)} >= {
        added.file_id,
        returned.file_id,
    }


@NEEDS_STEP
async def test_a_send_with_attachments_stores_them_on_the_message(rig):
    from tests.chat_scenarios.checks import finished, marker

    agent_id, _agent = await rig.add_agent(name="AttachAgent")
    room_id = await rig.create_room([agent_id])
    file_id = await rig.upload(room_id, "notes.txt", "text/plain", b"attached")
    tag = marker("text")
    request_id = secrets.token_hex(8)

    ack = await rig.send(
        room_id, f"hi {tag}", client_request_id=request_id, attachments=[file_id]
    )
    assert ack["success"] is True, ack
    done = await finished(rig, room_id, request_id, tag)

    assert done.turn["status"] == "completed"
    [message] = [
        item
        for item in await rig.messages(room_id)
        if item.get("message_type") == "user"
    ]
    attachments = message["message_content"]["attachments"]
    assert [item["file_id"] for item in attachments] == [file_id]
    assert attachments[0]["file_name"] == "notes.txt"
