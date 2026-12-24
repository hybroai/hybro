from __future__ import annotations

import json

import httpx
import pytest
from pydantic import ValidationError

from a2a_bridge.harnessrouter_client import (
    HarnessRouterClient,
    HarnessRouterError,
    SessionBusyError,
)
from common.config.loader import PRIVATE_FIELDS, Settings


def _client(
    handler,
) -> tuple[HarnessRouterClient, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    async def transport(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    return (
        HarnessRouterClient(
            "https://router.example.com/",
            "secret-key",
            transport=httpx.MockTransport(transport),
        ),
        requests,
    )


async def test_create_response_posts_background_payload_with_bearer_token():
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"id": "resp-1", "status": "queued"})

    client, _ = _client(handler)
    response = await client.create_response(
        "harness-1",
        "hello",
        previous_response_id="resp-0",
    )
    await client.aclose()

    assert response["id"] == "resp-1"
    request = captured[0]
    assert request.method == "POST"
    assert request.url.path == "/v1/responses"
    assert request.headers["authorization"] == "Bearer secret-key"
    assert json.loads(request.content) == {
        "input": "hello",
        "background": True,
        "metadata": {"harness_id": "harness-1"},
        "previous_response_id": "resp-0",
    }


async def test_create_response_omits_previous_response_id_when_unset():
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"id": "resp-1"})

    client, _ = _client(handler)
    await client.create_response("harness-1", "hello")
    await client.aclose()

    assert "previous_response_id" not in json.loads(captured[0].content)


@pytest.mark.parametrize(
    ("status", "error_type"),
    [(409, SessionBusyError), (500, HarnessRouterError), (404, HarnessRouterError)],
)
async def test_error_statuses_raise_typed_errors(status: int, error_type: type) -> None:
    client, _ = _client(lambda request: httpx.Response(status, json={}))
    with pytest.raises(error_type) as excinfo:
        await client.get_response("resp/1")
    await client.aclose()

    assert excinfo.value.status_code == status


async def test_get_and_cancel_response_quote_the_response_id():
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.raw_path.decode())
        return httpx.Response(200, json={"id": "resp/1"})

    client, _ = _client(handler)
    await client.get_response("resp/1")
    await client.cancel_response("resp/1")
    await client.aclose()

    assert paths == ["/v1/responses/resp%2F1", "/v1/responses/resp%2F1/cancel"]


@pytest.mark.parametrize("payload", ["not json", '["list"]'])
async def test_invalid_payloads_raise_harnessrouter_error(payload: str) -> None:
    client, _ = _client(
        lambda request: httpx.Response(
            200, text=payload, headers={"content-type": "application/json"}
        )
    )
    with pytest.raises(HarnessRouterError):
        await client.list_harnesses()
    await client.aclose()


async def test_network_failures_raise_harnessrouter_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    client, _ = _client(handler)
    with pytest.raises(HarnessRouterError):
        await client.list_harnesses()
    await client.aclose()


async def test_list_harnesses_returns_only_dict_items() -> None:
    client, _ = _client(
        lambda request: httpx.Response(
            200,
            json={"harnesses": [{"id": "a"}, "junk", {"id": "b"}]},
        )
    )
    assert await client.list_harnesses() == [{"id": "a"}, {"id": "b"}]
    await client.aclose()


async def test_list_harnesses_rejects_payload_without_a_list() -> None:
    client, _ = _client(lambda request: httpx.Response(200, json={}))
    with pytest.raises(HarnessRouterError):
        await client.list_harnesses()
    await client.aclose()


async def test_from_settings_reads_harnessrouter_fields() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"harnesses": []})

    settings = Settings(
        harnessrouter_base_url="https://router.example.com",
        harnessrouter_api_key="secret-key",
    )
    client = HarnessRouterClient.from_settings(
        settings, transport=httpx.MockTransport(handler)
    )
    await client.list_harnesses()
    await client.aclose()

    assert captured[0].url.path == "/v1/harnesses"
    assert captured[0].headers["authorization"] == "Bearer secret-key"


def test_harnessrouter_api_key_is_private_and_not_in_settings_repr() -> None:
    assert "harnessrouter_api_key" in PRIVATE_FIELDS
    settings = Settings(harnessrouter_api_key="secret-key")
    assert "secret-key" not in repr(settings)


def test_bridge_settings_defaults() -> None:
    settings = Settings()

    assert settings.harnessrouter_base_url == ""
    assert settings.a2a_bridge_enabled is False
    assert settings.a2a_bridge_require_loopback is True
    assert settings.a2a_bridge_base_url == ""
    assert settings.a2a_bridge_blocking_timeout_seconds == 30.0
    assert settings.a2a_bridge_poll_interval_seconds == 1.0
    assert settings.a2a_bridge_reconcile_interval_seconds == 300.0


@pytest.mark.parametrize(
    "url",
    [
        "https://router.example.com",
        "https://router.example.com/",
        "http://127.0.0.1:8000/api/v1",
        "http://localhost:8000",
        "http://host.docker.internal:8000",
        "http://10.0.0.5:8000",
    ],
)
def test_bridge_url_validator_accepts_supported_hosts(url: str) -> None:
    settings = Settings(harnessrouter_base_url=url)

    assert settings.harnessrouter_base_url == url.rstrip("/")


@pytest.mark.parametrize(
    "url",
    [
        "ftp://router.example.com",
        "http://router.example.com",
        "https://user:pass@router.example.com",
        "https://router.example.com?x=1",
        "https://router.example.com#fragment",
        "https://router.example.com/a b",
    ],
)
def test_bridge_url_validator_rejects_unsafe_urls(url: str) -> None:
    with pytest.raises(ValidationError) as excinfo:
        Settings(a2a_bridge_base_url=url)

    assert "a2a_bridge_base_url" in str(excinfo.value)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:99999",
        "http://127.0.0.1:abc",
        "http://127.0.0.1:",
        "http://127.0.0.1:0",
        "http://127.0.0.1:8000/a/../b",
        "http://127.0.0.1:8000//b",
        "http://[::1%25lo]:8000",
    ],
)
def test_bridge_url_validator_rejects_bad_ports_and_paths(url: str) -> None:
    with pytest.raises(ValidationError) as excinfo:
        Settings(a2a_bridge_base_url=url)

    assert "a2a_bridge_base_url" in str(excinfo.value)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("HTTP://127.0.0.1:8000/api/v1", "http://127.0.0.1:8000/api/v1"),
        ("http://[::1]:8000/", "http://[::1]:8000"),
        ("http://[::ffff:127.0.0.1]:8000", "http://[::ffff:127.0.0.1]:8000"),
    ],
)
def test_bridge_url_validator_normalizes_the_base_url(url: str, expected: str) -> None:
    assert Settings(harnessrouter_base_url=url).harnessrouter_base_url == expected


@pytest.mark.parametrize("seconds", [0, -1])
def test_bridge_intervals_must_be_positive(seconds: float) -> None:
    with pytest.raises(ValidationError):
        Settings(a2a_bridge_blocking_timeout_seconds=seconds)
