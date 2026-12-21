"""A2A push notifications: the callback setting, which has no effect any more, the
push config a direct client can send, the push payload parser and the deprecated
push route.
"""

from __future__ import annotations

import json
import logging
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
from google.protobuf.json_format import MessageToDict
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr, ValidationError

from a2a_adapter.orchestrator_direct_client import OrchestratorDirectA2AClient
from a2a_adapter.webhook_payloads import parse_push_notification_payload
from common.config.loader import Settings, validate_backend
from main import app, create_app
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


def test_the_settings_page_says_that_the_address_has_no_effect():
    from instance_settings.registry import field_spec

    spec = field_spec("backend.a2a_push_callback_base_url")
    assert spec.description.startswith("Has no effect:")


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


# -- the deprecated route ----------------------------------------------------

ROUTE = "/api/v1/a2a/push/{call_record_id}"


@pytest.mark.parametrize("token", [None, TOKEN])
@pytest.mark.parametrize(
    "body",
    [_push_body(_completed_task()), b"not json", b"x" * 20_000_000],
    ids=["task", "invalid", "large"],
)
async def test_every_push_is_rejected(token, body, caplog):
    """As v0.4.10 rejects one for an unknown or ended call."""
    caplog.set_level(logging.DEBUG)
    headers = {} if token is None else {"X-A2A-Notification-Token": token}
    async with AsyncClient(
        transport=ASGITransport(app=create_app()), base_url="http://localhost"
    ) as client:
        response = await client.post(
            ROUTE.format(call_record_id="call-4711"), content=body, headers=headers
        )

    assert response.status_code == 401
    assert response.json() == {"detail": "Push notification rejected"}
    logged = [str(vars(record)) for record in caplog.records]
    assert any("http_request_completed" in line for line in logged)
    assert not any("call-4711" in line or TOKEN in line for line in logged)


async def test_a_push_body_is_not_read():
    app, reads = create_app(), 0
    sent = []

    async def receive():
        nonlocal reads
        reads += 1
        return {"type": "http.request", "body": b"x", "more_body": False}

    async def send(message):
        sent.append(message)

    path = ROUTE.format(call_record_id="call-1")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"localhost"), (b"content-length", b"999999999")],
        "client": ("127.0.0.1", 1234),
        "server": ("localhost", 80),
    }
    await app(scope, receive, send)

    assert sent[0]["status"] == 401
    assert reads == 0


def test_the_push_route_is_deprecated():
    from fastapi.routing import APIRoute

    from api_gateway.registry import resolve_declared_owner, route_group_for_path

    route = next(
        route
        for route in app.routes
        if isinstance(route, APIRoute) and route.name == "receive_a2a_push"
    )
    assert (route.path, route.methods, route.status_code) == (ROUTE, {"POST"}, 401)
    assert route.dependant.dependencies == []
    assert route_group_for_path(route.path) == "a2a_push"
    assert resolve_declared_owner(route) == "api_gateway.routes.a2a_push_routes"
    assert app.openapi()["paths"][ROUTE]["post"]["deprecated"] is True
