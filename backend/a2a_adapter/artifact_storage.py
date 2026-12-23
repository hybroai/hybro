"""The files in an agent's reply: their limits, decoding, and download."""

from __future__ import annotations

import base64
import binascii
import socket
from typing import Any
from urllib.parse import urljoin, urlparse

import aiohttp
from aiohttp.abc import AbstractResolver

from .address_policy import address_allowed, resolve_allowed

MAX_FILE_PARTS = 20
MAX_FILE_RAW_BYTES = 50 * 1024 * 1024
MAX_TOTAL_RAW_BYTES = 100 * 1024 * 1024
MAX_REDIRECTS = 3


class ArtifactSizeLimitError(ValueError):
    """A file of a reply is over a limit."""


class InvalidBase64ArtifactError(ValueError):
    """An A2A FileWithBytes payload was not strict Base64."""


def decode_base64(value: str, limit: int) -> bytes:
    """The bytes, of which there may be ``limit``."""
    if len(value) > 4 * ((limit + 2) // 3):
        raise ArtifactSizeLimitError("encoded file exceeds size limit")
    try:
        decoded = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise InvalidBase64ArtifactError("invalid base64 file content") from exc
    if len(decoded) > limit:
        raise ArtifactSizeLimitError("decoded file exceeds size limit")
    return decoded


class _PinnedResolver(AbstractResolver):
    def __init__(self, hostname: str, addresses: list[tuple[int, str]]) -> None:
        self._hostname = hostname
        self._addresses = addresses

    async def resolve(
        self,
        host: str,
        port: int = 0,
        family: socket.AddressFamily = socket.AF_INET,
    ) -> list[dict[str, Any]]:
        if host != self._hostname:
            raise OSError("unexpected hostname")
        return [
            {
                "hostname": host,
                "host": address,
                "port": port,
                "family": address_family,
                "proto": 0,
                "flags": socket.AI_NUMERICHOST,
            }
            for address_family, address in self._addresses
        ]

    async def close(self) -> None:
        return None


def _public_address(value: str) -> bool:
    return address_allowed(value, allow_private=False)


async def _resolve_public(hostname: str, port: int) -> list[tuple[int, str]]:
    # Artifact URIs come from the agent, never the owner, so only public
    # addresses are allowed whatever the agent's registered address.
    return await resolve_allowed(hostname, port, allow_private=False)


async def fetch_remote_file(uri: str, limit: int) -> tuple[bytes, str]:
    """The file's bytes, of which there may be ``limit``, and its answered type.
    Each redirect has a timeout of its own: the caller sets the overall one."""
    current = uri
    timeout = aiohttp.ClientTimeout(total=60, connect=5, sock_read=30)
    for redirect_count in range(MAX_REDIRECTS + 1):
        parsed = urlparse(current)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            raise ValueError("unsupported remote URI")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        addresses = await _resolve_public(parsed.hostname, port)
        connector = aiohttp.TCPConnector(
            resolver=_PinnedResolver(parsed.hostname, addresses),
            use_dns_cache=False,
        )
        async with aiohttp.ClientSession(
            connector=connector,
            timeout=timeout,
            trust_env=False,
        ) as session:
            async with session.get(current, allow_redirects=False) as response:
                connection = response.connection
                transport = connection.transport if connection is not None else None
                peer = transport.get_extra_info("peername") if transport else None
                peer_address = peer[0] if isinstance(peer, tuple) and peer else None
                if (
                    not isinstance(peer_address, str)
                    or not _public_address(peer_address)
                    or peer_address not in {address for _, address in addresses}
                ):
                    raise ValueError("remote URI peer did not match pinned DNS")
                if response.status in {301, 302, 303, 307, 308}:
                    if redirect_count >= MAX_REDIRECTS:
                        raise ValueError("too many redirects")
                    location = response.headers.get("location")
                    if not location:
                        raise ValueError("redirect missing location")
                    current = urljoin(current, location)
                    continue
                if response.status != 200:
                    raise ValueError(f"remote URI returned {response.status}")
                declared = response.content_length
                if declared is not None and declared > limit:
                    raise ArtifactSizeLimitError("remote file exceeds size limit")
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.content.iter_chunked(64 * 1024):
                    total += len(chunk)
                    if total > limit:
                        raise ArtifactSizeLimitError("remote file exceeds size limit")
                    chunks.append(chunk)
                mime_type = (
                    response.headers.get("content-type", "application/octet-stream")
                    .split(";", 1)[0]
                    .strip()
                    or "application/octet-stream"
                )
                return b"".join(chunks), mime_type
    raise ValueError("remote URI could not be fetched")


__all__ = [
    "MAX_FILE_PARTS",
    "MAX_FILE_RAW_BYTES",
    "MAX_TOTAL_RAW_BYTES",
    "ArtifactSizeLimitError",
    "InvalidBase64ArtifactError",
    "decode_base64",
    "fetch_remote_file",
]
