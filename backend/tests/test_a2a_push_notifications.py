"""A2A push notifications: the callback setting, which has no effect any more, and the
deprecated
push route.
"""

from __future__ import annotations

import json
import logging

import pytest
from a2a.types import (
    Artifact,
    Message,
    Part,
    Role,
    Task,
    TaskState,
    TaskStatus,
)
from a2a.utils.proto_utils import to_stream_response
from google.protobuf.json_format import MessageToDict
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from common.config.loader import Settings, validate_backend
from main import app, create_app

TOKEN = "push-token-" + "x" * 40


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


@pytest.mark.parametrize(
    "path",
    [
        "backend.a2a_push_callback_base_url",
        "backend.orchestrator_passthrough_max_transport_retries_per_call",
        "backend.session_run_start_grace_seconds",
    ],
)
def test_the_settings_page_says_that_the_setting_has_no_effect(path):
    from instance_settings.registry import field_spec

    assert field_spec(path).description.startswith("Has no effect")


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
