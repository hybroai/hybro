"""A request path with a control character, on the real app.

uvicorn percent-decodes the path, so ``/sessions/messages%0A`` reaches the app
as ``/sessions/messages\\n``. The concurrency pools, the body limits and the
cross-site check compare the path exactly and would miss it, while the route,
whose pattern ends in ``$``, still matches before a final newline. The path
check refuses such a request before any of them runs.

httpx's test transport decodes the path the same way (pinned below), so these
tests send the encoded form.
"""

from __future__ import annotations

import json

import httpx
import pytest
from starlette.middleware.errors import ServerErrorMiddleware

from common.middleware.request_logging import RequestLoggingMiddleware
from common.observability.logging import StructuredFormatter
from main import create_app
from tests.test_api_clients import (
    API,
    BODY,
    FILES,
    SEND,
    UPLOAD,
    client_for,
    make_app,
)

SETUP = f"{API}/auth/setup"
FOREIGN = {"Origin": "http://evil.example"}
REFUSAL = {
    "detail": {
        "code": "invalid_path",
        "message": "The request path contains a control character.",
    }
}
SUFFIXES = ["%0A", "%0D", "%00"]


def test_the_test_transport_decodes_the_path_as_uvicorn_does():
    assert httpx.URL(f"http://hybro.test{SEND}%0A").path == f"{SEND}\n"
    assert httpx.URL(f"http://hybro.test{SEND}%00").path == f"{SEND}\x00"


@pytest.mark.parametrize("suffix", SUFFIXES)
async def test_a_send_is_refused(suffix):
    app, network, _ = make_app()
    async with client_for(app) as client:
        response = await client.post(f"{SEND}{suffix}", json=BODY)

    assert (response.status_code, response.json()) == (400, REFUSAL)
    assert network.calls == []


@pytest.mark.parametrize("suffix", SUFFIXES)
async def test_an_add_file_is_refused(suffix):
    app, network, _ = make_app()
    async with client_for(app) as client:
        response = await client.post(f"{FILES}{suffix}", files=UPLOAD)

    assert (response.status_code, response.json()) == (400, REFUSAL)
    assert network.calls == []


@pytest.mark.parametrize("suffix", SUFFIXES)
async def test_setup_from_another_website_is_refused(suffix):
    app, _, _ = make_app()
    async with client_for(app) as client:
        plain = await client.post(SETUP, json={}, headers=FOREIGN)
        response = await client.post(f"{SETUP}{suffix}", json={}, headers=FOREIGN)

    # Without the control character the cross-site check answers.
    assert plain.json()["detail"]["code"] == "cross_site_request"
    assert (response.status_code, response.json()) == (400, REFUSAL)


async def test_the_path_is_checked_before_the_host():
    app, _, _ = make_app()
    async with client_for(app, host="evil.example") as client:
        plain = await client.post(SEND, json=BODY)
        response = await client.post(f"{SEND}%0A", json=BODY)

    assert plain.status_code == 421
    assert (response.status_code, response.json()) == (400, REFUSAL)


def test_the_path_check_sits_just_inside_the_request_log():
    from common.middleware.request_path import ControlCharacterPathMiddleware

    stack = create_app().build_middleware_stack()

    assert isinstance(stack, RequestLoggingMiddleware)
    assert isinstance(stack.app, ControlCharacterPathMiddleware)
    assert isinstance(stack.app.app, ServerErrorMiddleware)


async def test_the_refusal_is_logged_on_one_line(caplog):
    app, _, _ = make_app()
    free_text = "caller-free-text-ctrl-7741"
    async with client_for(app) as client:
        with caplog.at_level("INFO"):
            response = await client.post(
                f"{API}/sessions/{free_text}/files%0A%00%1B%7F",
                files=UPLOAD,
            )

    assert response.status_code == 400
    [record] = [
        record
        for record in caplog.records
        if record.getMessage() == "http_request_completed"
    ]
    assert (record.status, record.outcome, record.route) == (
        400,
        "client_error",
        "<unmatched>",
    )
    for output_format in ("json", "logfmt"):
        line = StructuredFormatter(
            output_format=output_format, environment="test"
        ).format(record)
        assert not any(ord(char) < 0x20 or ord(char) == 0x7F for char in line)
        assert free_text not in line
        if output_format == "json":
            assert json.loads(line)["route"] == "<unmatched>"
