import socket
from unittest.mock import AsyncMock

import pytest

from a2a_adapter.artifact_storage import (
    fetch_remote_file,
)


async def test_remote_file_allows_public_uri_with_internal_looking_path(monkeypatch):
    resolver = AsyncMock(side_effect=RuntimeError("dns reached"))
    monkeypatch.setattr("a2a_adapter.artifact_storage._resolve_public", resolver)

    with pytest.raises(RuntimeError, match="dns reached"):
        await fetch_remote_file("https://files.example.com/api/v1/files/a/content")
    resolver.assert_awaited_once_with("files.example.com", 443)


async def test_remote_file_still_rejects_relative_internal_content_endpoint(
    monkeypatch,
):
    resolver = AsyncMock()
    monkeypatch.setattr("a2a_adapter.artifact_storage._resolve_public", resolver)

    with pytest.raises(ValueError, match="unsupported remote URI"):
        await fetch_remote_file("/api/v1/files/a/content")
    resolver.assert_not_awaited()


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.1",
        "100.64.0.1",
        "169.254.1.1",
        "::1",
        "fc00::1",
        "fe80::1",
    ],
)
async def test_remote_file_rejects_non_public_dns_results(monkeypatch, address):
    family = socket.AF_INET6 if ":" in address else socket.AF_INET

    async def getaddrinfo(*args, **kwargs):
        del args, kwargs
        sockaddr = (address, 443, 0, 0) if family == socket.AF_INET6 else (address, 443)
        return [(family, socket.SOCK_STREAM, 0, "", sockaddr)]

    monkeypatch.setattr("a2a_adapter.address_policy._getaddrinfo", getaddrinfo)

    with pytest.raises(ValueError, match="non-public"):
        await fetch_remote_file("https://example.com/file")
