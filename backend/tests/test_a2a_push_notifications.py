"""A2A push notifications: the callback setting, the push config sent with a
call, the push payload parser and the push route.
"""

from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from a2a.types import (
    Artifact,
    Message,
    Part,
    Role,
    Task,
    TaskArtifactUpdateEvent,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from a2a.utils.proto_utils import to_stream_response
from fastapi import FastAPI
from google.protobuf.json_format import MessageToDict
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr, ValidationError

from a2a_adapter.orchestrator_direct_client import OrchestratorDirectA2AClient
from a2a_adapter.webhook_payloads import parse_push_notification_payload
from api_gateway.dependencies import A2APushReceipt
from common.config.loader import Settings, validate_backend
from tests._a2a_task_builders import build_completed_text_task
from tests._kept_helpers import NOW
from tests.test_orchestrator_direct_client_adapter import (
    A2ADispatchCommand,
    A2ADispatchReceipt,
    A2APushNotificationConfig,
    AgentCardContractError,
    NormalizedA2AObservation,
    RecoverableTransportError,
)

ENDPOINT = "https://agent.example/a2a"
TOKEN = "push-token-" + "x" * 40


def _card(*, push: bool) -> dict:
    return {
        "name": "Agent",
        "version": "1.0.0",
        "capabilities": {"pushNotifications": push},
        "supportedInterfaces": [
            {"url": ENDPOINT, "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
        ],
    }


def _push_body(event) -> bytes:
    """Serialize exactly as the SDK BasePushNotificationSender does."""
    return json.dumps(MessageToDict(to_stream_response(event))).encode()


def _completed_task(*, task_id: str = "task-1", context_id: str = "ctx-1") -> Task:
    return Task(
        id=task_id,
        context_id=context_id,
        status=TaskStatus(
            state=TaskState.TASK_STATE_COMPLETED,
            message=Message(
                message_id="m-1", role=Role.ROLE_AGENT, parts=[Part(text="done")]
            ),
        ),
        artifacts=[Artifact(artifact_id="a-1", parts=[Part(text="result")])],
    )


def _status_update(state, *, task_id: str = "task-1") -> TaskStatusUpdateEvent:
    return TaskStatusUpdateEvent(
        task_id=task_id, context_id="ctx-1", status=TaskStatus(state=state)
    )


# -- configuration ----------------------------------------------------------


def test_push_callback_base_url_defaults_to_disabled():
    assert Settings().a2a_push_callback_base_url == ""


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://hybro.example.com/", "https://hybro.example.com"),
        ("http://host.docker.internal:8000", "http://host.docker.internal:8000"),
        ("https://hybro.example.com/backend", "https://hybro.example.com/backend"),
        ("http://localhost:8000", "http://localhost:8000"),
        ("http://127.0.0.2:8000/", "http://127.0.0.2:8000"),
        ("http://[::1]:8000", "http://[::1]:8000"),
        ("http://10.1.2.3", "http://10.1.2.3"),
        ("http://172.20.0.5:8000", "http://172.20.0.5:8000"),
        ("http://192.168.1.10", "http://192.168.1.10"),
    ],
)
def test_push_callback_base_url_accepts_https_and_private_http(raw, expected):
    settings = validate_backend({"a2a_push_callback_base_url": raw})
    assert settings.a2a_push_callback_base_url == expected


@pytest.mark.parametrize(
    "raw",
    [
        "ftp://hybro.example.com",
        "http://hybro.example.com",
        "http://8.8.8.8",
        "http://172.32.0.1",
        "http://169.254.169.254",
        "http://[2001:db8::1]",
        "https://user:pass@hybro.example.com",
        "https://hybro.example.com/?token=x",
        "https://hybro.example.com/#frag",
        "hybro.example.com",
        "https://hybro example.com",
    ],
)
def test_push_callback_base_url_rejects_unsafe_values(raw):
    with pytest.raises((ValueError, ValidationError)):
        validate_backend({"a2a_push_callback_base_url": raw})


class _RecordingSdk:
    def __init__(self, *, push: bool):
        self.card = _card(push=push)
        self.calls: list[dict] = []

    async def fetch_agent_card(self, url, **kwargs):
        return self.card

    async def send_message(self, card, message, **kwargs):
        self.calls.append(kwargs)
        task = build_completed_text_task(task_id="task-1", text="ok")
        return {"kind": "task", "result": task.model_dump(mode="json", by_alias=True)}

    def stream_message(self, card, message, **kwargs):
        self.calls.append(kwargs)

        async def frames():
            if False:  # pragma: no cover - structural async generator
                yield None

        return frames()


def _sdk_client(sdk: _RecordingSdk) -> OrchestratorDirectA2AClient:
    return OrchestratorDirectA2AClient(
        send_message=sdk.send_message,
        stream_message=sdk.stream_message,
        cancel_remote_task=AsyncMock(),
        fetch_remote_task=AsyncMock(),
        fetch_agent_card=sdk.fetch_agent_card,
        receipt_factory=A2ADispatchReceipt,
        observation_factory=NormalizedA2AObservation,
        recoverable_transport_error_factory=RecoverableTransportError,
        agent_card_contract_error_factory=AgentCardContractError,
        agent_error_text=str,
    )


def _command(*, push: bool, mode: str = "sync"):
    return A2ADispatchCommand(
        command_id="command-1",
        call_record_id="call-1",
        invocation_id="inv-1",
        message_id="message-1",
        binding_id="binding-1",
        agent_id="agent-1",
        endpoint_scope=ENDPOINT,
        transport_kind="direct",
        direct_mode=mode,
        task="do work",
        materialized_resources=[],
        conversation_id="room-1",
        room_epoch=1,
        deadline_at=NOW + timedelta(seconds=30),
        push_notification=(
            A2APushNotificationConfig(
                url="https://hybro.example.com/api/v1/a2a/push/call-1",
                token=SecretStr(TOKEN),
            )
            if push
            else None
        ),
    )


@pytest.mark.parametrize(
    ("card_push", "command_push", "registered"),
    [(True, True, True), (False, True, False), (True, False, False)],
)
@pytest.mark.parametrize("method", ["send", "start_poll", "open_stream"])
async def test_push_config_is_sent_only_when_card_and_configuration_allow(
    card_push, command_push, registered, method
):
    sdk = _RecordingSdk(push=card_push)
    client = _sdk_client(sdk)

    await getattr(client, method)(_command(push=command_push))

    config = sdk.calls[0]["push_notification_config"]
    if registered:
        assert config == {
            "url": "https://hybro.example.com/api/v1/a2a/push/call-1",
            "token": TOKEN,
        }
    else:
        assert config is None


def test_push_payload_parser_accepts_sdk_frames_and_rejects_messages():
    frame, task = parse_push_notification_payload(
        json.loads(_push_body(_completed_task()))
    )
    assert (frame, task.id, task.context_id) == ("task", "task-1", "ctx-1")
    frame, task = parse_push_notification_payload(
        json.loads(_push_body(_status_update(TaskState.TASK_STATE_WORKING)))
    )
    assert (frame, task.id) == ("status_update", "task-1")
    artifact = TaskArtifactUpdateEvent(
        task_id="task-1", artifact=Artifact(artifact_id="a", parts=[Part(text="x")])
    )
    frame, _ = parse_push_notification_payload(json.loads(_push_body(artifact)))
    assert frame == "artifact_update"
    with pytest.raises(ValueError):
        parse_push_notification_payload({"message": {"messageId": "m", "parts": []}})
    with pytest.raises(ValueError):
        parse_push_notification_payload({"statusUpdate": {"status": {}}})


# -- route ------------------------------------------------------------------


class _FakeReceiver:
    def __init__(self, receipt: A2APushReceipt, *, max_body_bytes: int = 1024):
        self.receipt = receipt
        self._max = max_body_bytes
        self.received: list[tuple[str, str | None, bytes]] = []
        self.processed: list[str] = []
        self.auth = A2APushReceipt("accepted")
        self.authenticated: list[tuple[str, str | None]] = []

    @property
    def max_body_bytes(self) -> int:
        return self._max

    async def authenticate(self, call_record_id, *, token):
        self.authenticated.append((call_record_id, token))
        return self.auth

    async def receive(self, call_record_id, *, token, body):
        self.received.append((call_record_id, token, body))
        return self.receipt

    async def process(self, observation_id):
        self.processed.append(observation_id)


def _app(receiver) -> FastAPI:
    from api_gateway.routes.a2a_push_routes import router

    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    if receiver is not None:
        app.state.a2a_push_receiver = receiver
    return app


async def _post(app, body: bytes = b"{}", **headers):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.post(
            "/api/v1/a2a/push/call-1", content=body, headers=headers
        )


async def test_route_passes_token_and_schedules_processing():
    receiver = _FakeReceiver(A2APushReceipt("accepted", "observation-1"))

    response = await _post(
        _app(receiver), b'{"task": {}}', **{"X-A2A-Notification-Token": TOKEN}
    )

    assert response.status_code == 202
    assert receiver.received == [("call-1", TOKEN, b'{"task": {}}')]
    assert receiver.processed == ["observation-1"]


@pytest.mark.parametrize(
    ("outcome", "status"),
    [("unauthorized", 401), ("invalid", 400), ("too_large", 413), ("unavailable", 503)],
)
async def test_route_maps_rejections_uniformly(outcome, status):
    receiver = _FakeReceiver(A2APushReceipt(outcome))

    response = await _post(_app(receiver))

    assert response.status_code == status
    assert set(response.json()) == {"detail"}
    assert receiver.processed == []


async def test_route_enforces_the_body_limit_before_receiving():
    receiver = _FakeReceiver(A2APushReceipt("accepted"), max_body_bytes=8)

    response = await _post(_app(receiver), b"x" * 9)

    assert response.status_code == 413
    assert receiver.received == []


def _counting_receive(app):
    """Wrap an ASGI app and count request-body messages it pulls."""
    reads = {"body": 0}

    async def wrapped(scope, receive, send):
        async def counted():
            message = await receive()
            if message["type"] == "http.request":
                reads["body"] += 1
            return message

        await app(scope, counted, send)

    return wrapped, reads


async def test_wrong_token_with_large_body_is_rejected_without_reading_it():
    receiver = _FakeReceiver(A2APushReceipt("accepted"), max_body_bytes=4096)
    receiver.auth = A2APushReceipt("unauthorized")
    app, reads = _counting_receive(_app(receiver))

    response = await _post(app, b"x" * 4000, **{"X-A2A-Notification-Token": "bad"})

    assert response.status_code == 401
    assert receiver.authenticated == [("call-1", "bad")]
    assert reads["body"] == 0
    assert receiver.received == []


async def test_declared_oversized_body_is_rejected_before_authentication():
    receiver = _FakeReceiver(A2APushReceipt("accepted"), max_body_bytes=8)

    response = await _post(_app(receiver), b"x" * 9)

    assert response.status_code == 413
    assert receiver.authenticated == []


async def test_authenticated_push_reads_the_body():
    receiver = _FakeReceiver(A2APushReceipt("accepted"))
    app, reads = _counting_receive(_app(receiver))

    response = await _post(app, b'{"task": {}}', **{"X-A2A-Notification-Token": TOKEN})

    assert response.status_code == 202
    assert reads["body"] >= 1
    assert receiver.received == [("call-1", TOKEN, b'{"task": {}}')]


def test_push_path_has_a_concurrency_cap():
    from common.middleware.request_concurrency import (
        RequestConcurrencyLimitMiddleware,
    )
    from main import A2A_PUSH_MAX_CONCURRENT, app

    caps = [
        middleware.kwargs
        for middleware in app.user_middleware
        if middleware.cls is RequestConcurrencyLimitMiddleware
        and middleware.kwargs["path"] == "/api/v1/a2a/push"
    ]
    assert caps == [
        {
            "path": "/api/v1/a2a/push",
            "max_concurrent": A2A_PUSH_MAX_CONCURRENT,
            "include_subpaths": True,
        }
    ]


async def test_concurrency_cap_applies_to_push_subpaths():
    import asyncio

    from common.middleware.request_concurrency import (
        RequestConcurrencyLimitMiddleware,
    )

    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow(scope, receive, send):
        entered.set()
        await release.wait()
        await send({"type": "http.response.start", "status": 202, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    app = RequestConcurrencyLimitMiddleware(
        slow, path="/api/v1/a2a/push", max_concurrent=1, include_subpaths=True
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        first = asyncio.create_task(client.post("/api/v1/a2a/push/call-1"))
        await asyncio.wait_for(entered.wait(), 5)
        second = await client.post("/api/v1/a2a/push/call-2")
        other = asyncio.create_task(client.post("/api/v1/a2a/pushy"))
        release.set()
        assert (await first).status_code == 202
        assert (await other).status_code == 202
    assert second.status_code == 429
    assert second.headers["retry-after"] == "1"


async def test_route_without_bound_receiver_is_unavailable():
    response = await _post(_app(None))

    assert response.status_code == 503


def test_route_is_registered_with_push_token_policy():
    from fastapi.routing import APIRoute

    from api_gateway.registry import resolve_declared_owner, route_group_for_path
    from main import app

    route = next(
        route
        for route in app.routes
        if isinstance(route, APIRoute) and route.name == "receive_a2a_push"
    )
    assert route.path == "/api/v1/a2a/push/{call_record_id}"
    assert route.methods == {"POST"}
    assert route.status_code == 202
    assert route_group_for_path(route.path) == "a2a_push"
    assert "a2a_push" in route.tags
    assert resolve_declared_owner(route) == "api_gateway.routes.a2a_push_routes"
    assert "get_current_user" not in {
        dependency.call.__name__ for dependency in route.dependant.dependencies
    }
