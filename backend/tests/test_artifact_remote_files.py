import gzip
import socket
import tracemalloc
from unittest.mock import AsyncMock

import pytest
from aiohttp import ClientConnectorError, web
from aiohttp.test_utils import TestServer

from a2a_adapter.artifact_storage import (
    ArtifactSizeLimitError,
    fetch_remote_file,
)


@pytest.fixture
def dns(monkeypatch):
    """Every host is the test server, whose address counts as public."""
    storage = "a2a_adapter.artifact_storage"
    dns = AsyncMock(return_value=[(socket.AF_INET, "127.0.0.1")])
    monkeypatch.setattr(f"{storage}._resolve_public", dns)
    monkeypatch.setattr(f"{storage}._public_address", lambda _address: True)
    return dns


async def test_remote_file_allows_public_uri_with_internal_looking_path(monkeypatch):
    resolver = AsyncMock(side_effect=RuntimeError("dns reached"))
    monkeypatch.setattr("a2a_adapter.artifact_storage._resolve_public", resolver)

    with pytest.raises(RuntimeError, match="dns reached"):
        await fetch_remote_file("https://files.example.com/api/v1/files/a/content", 1)
    resolver.assert_awaited_once_with("files.example.com", 443)


async def test_remote_file_still_rejects_relative_internal_content_endpoint(
    monkeypatch,
):
    resolver = AsyncMock()
    monkeypatch.setattr("a2a_adapter.artifact_storage._resolve_public", resolver)

    with pytest.raises(ValueError, match="unsupported remote URI"):
        await fetch_remote_file("/api/v1/files/a/content", 1)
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
        await fetch_remote_file("https://example.com/file", 1)


# A small file has arrived whole, and its connection is released, before it is read.
@pytest.mark.parametrize("size", [1, 300_000])
@pytest.mark.parametrize("declared", [True, False])
async def test_remote_file_may_have_the_bytes_the_caller_allows(dns, declared, size):
    async def file(request):
        if declared:
            return web.Response(body=b"x" * size, content_type="text/csv")
        response = web.StreamResponse(headers={"content-type": "text/csv"})
        await response.prepare(request)
        await response.write(b"x" * size)
        return response

    app = web.Application()
    app.router.add_get("/a", file)
    async with TestServer(app, host="127.0.0.1") as server:
        uri = f"http://files.example:{server.port}/a"
        content, mime_type = await fetch_remote_file(uri, size)
        assert (len(content), mime_type) == (size, "text/csv")
        with pytest.raises(ArtifactSizeLimitError):
            await fetch_remote_file(uri, size - 1)


@pytest.mark.parametrize("path", ["file", "redirect"])
async def test_remote_file_host_may_have_a_name_that_is_not_ascii(dns, path):
    async def redirect(request):
        # ``HTTPFound`` would encode the name.
        location = f"http://bücher.example:{request.url.port}/file"
        return web.Response(status=302, headers={"Location": location})

    async def file(request):
        return web.Response(body=b"x", content_type="text/csv")

    app = web.Application()
    app.router.add_get("/redirect", redirect)
    app.router.add_get("/file", file)
    host = "bücher.example" if path == "file" else "files.example"
    async with TestServer(app, host="127.0.0.1") as server:
        uri = f"http://{host}:{server.port}/{path}"
        assert await fetch_remote_file(uri, 1) == (b"x", "text/csv")
        dns.assert_awaited_with("xn--bcher-kva.example", server.port)


async def test_a_compressed_remote_file_is_limited_by_its_own_size(dns):
    small, limit = b"a,b\n1,2\n" * 1000, 1024 * 1024
    bodies = {
        "/small": gzip.compress(small),
        "/large": gzip.compress(bytes(64 * limit)),
    }

    async def file(request):
        return web.Response(
            body=bodies[request.path],
            headers={"content-encoding": "gzip", "content-type": "text/csv"},
        )

    app = web.Application()
    app.router.add_get("/{name}", file)
    async with TestServer(app, host="127.0.0.1") as server:
        uri = f"http://files.example:{server.port}"
        assert await fetch_remote_file(f"{uri}/small", limit) == (small, "text/csv")
        tracemalloc.start()
        try:
            with pytest.raises(ArtifactSizeLimitError):
                await fetch_remote_file(f"{uri}/large", limit)
            assert tracemalloc.get_traced_memory()[1] < 8 * limit
        finally:
            tracemalloc.stop()


@pytest.mark.parametrize(
    ("host", "resolved"),
    [
        # aiohttp dials an address in the URL without asking the resolver.
        ("127.0.0.1", ["203.0.113.1"]),
        ("[::ffff:127.0.0.1]", ["203.0.113.1"]),
        ("files.example", ["127.0.0.1"]),
        ("files.example", ["127.0.0.1", "::1"]),
    ],
)
async def test_remote_file_never_dials_a_non_public_address(
    monkeypatch, host, resolved
):
    asked = []

    async def file(request):
        asked.append(request.path)
        return web.Response(body=b"x")

    app = web.Application()
    app.router.add_get("/a", file)
    addresses = [
        (socket.AF_INET6 if ":" in address else socket.AF_INET, address)
        for address in resolved
    ]
    monkeypatch.setattr(
        "a2a_adapter.artifact_storage._resolve_public",
        AsyncMock(return_value=addresses),
    )
    async with TestServer(app, host="127.0.0.1") as server:
        with pytest.raises(ClientConnectorError, match="non-public"):
            await fetch_remote_file(f"http://{host}:{server.port}/a", 1)
    assert asked == []


async def test_remote_file_redirect_never_dials_a_non_public_address(monkeypatch):
    asked = []

    async def file(request):
        asked.append(request.path)
        raise web.HTTPFound(f"http://127.0.0.2:{request.url.port}/private")

    app = web.Application()
    app.router.add_get("/a", file)
    app.router.add_get("/private", file)
    storage = "a2a_adapter.artifact_storage"
    first_hop = AsyncMock(return_value=[(socket.AF_INET, "127.0.0.1")])
    monkeypatch.setattr(f"{storage}._resolve_public", first_hop)
    monkeypatch.setattr(
        f"{storage}._public_address", lambda address: address == "127.0.0.1"
    )
    async with TestServer(app, host="127.0.0.1") as server:
        with pytest.raises(ClientConnectorError, match="non-public"):
            await fetch_remote_file(f"http://files.example:{server.port}/a", 1)
    assert asked == ["/a"]
