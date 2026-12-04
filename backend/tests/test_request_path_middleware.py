"""The path check on its own: a decoded path with a control character is refused.

Scopes are built by hand with the decoded path, as uvicorn builds them: it
percent-decodes the request target, so ``%0A`` arrives as ``"\\n"``.
"""

from __future__ import annotations

import json

import pytest

from common.middleware.request_path import (
    ControlCharacterPathMiddleware,
    printable_path,
)

CONTROL_CHARACTERS = [chr(code) for code in (*range(0x20), 0x7F)]
REFUSAL = {
    "detail": {
        "code": "invalid_path",
        "message": "The request path contains a control character.",
    }
}


class Inner:
    def __init__(self) -> None:
        self.scopes: list[dict] = []

    async def __call__(self, scope, receive, send) -> None:
        self.scopes.append(scope)
        if scope["type"] == "http":
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body", "body": b""})


async def call(path: str, *, scope_type: str = "http"):
    inner = Inner()
    sent: list[dict] = []
    received = 0

    async def receive() -> dict:
        nonlocal received
        received += 1
        return {"type": "http.request", "body": b"x" * 1000, "more_body": False}

    async def send(message: dict) -> None:
        sent.append(message)

    scope = {
        "type": scope_type,
        "method": "POST",
        "path": path,
        "raw_path": path.encode("utf-8", "surrogateescape"),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"hybro.test")],
    }
    await ControlCharacterPathMiddleware(inner)(scope, receive, send)
    return inner, sent, received


@pytest.mark.parametrize(
    "character", CONTROL_CHARACTERS, ids=[f"U+{ord(c):04X}" for c in CONTROL_CHARACTERS]
)
@pytest.mark.parametrize(
    "where", ["/api/v1/sessions/messages{}", "/api/v1/{}sessions/messages", "{}/"]
)
async def test_every_control_character_is_refused_without_reading_the_body(
    character, where
):
    inner, sent, received = await call(where.format(character))

    assert inner.scopes == []
    assert received == 0
    start, body = sent
    assert start["status"] == 400
    assert dict(start["headers"]) == {
        b"content-type": b"application/json",
        b"content-length": str(len(body["body"])).encode(),
    }
    assert json.loads(body["body"]) == REFUSAL
    assert body.get("more_body", False) is False


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/sessions/messages",
        "/",
        "/api/v1/files/a b",  # %20
        "/api/v1/files/a/b",  # %2F, decoded to a slash as uvicorn does
        "/api/v1/files/résumé",
        "/api/v1/files/报告",
        "/api/v1/files/\u0080 ",  # outside U+0000-U+001F and U+007F
        "/api/v1/files/~!$&'()*+,;=:@%",
    ],
)
async def test_ordinary_paths_pass(path):
    inner, sent, _ = await call(path)

    assert [scope["path"] for scope in inner.scopes] == [path]
    assert sent[0]["status"] == 204


@pytest.mark.parametrize("scope_type", ["websocket", "lifespan"])
async def test_other_scopes_pass_untouched(scope_type):
    inner, sent, _ = await call("/api/v1/x\n", scope_type=scope_type)

    assert [scope["type"] for scope in inner.scopes] == [scope_type]
    assert sent == []


@pytest.mark.parametrize(
    ("path", "printed"),
    [
        ("/api/v1/sessions/messages\n", "/api/v1/sessions/messages\\x0a"),
        ("/a\x00b\r\x7f", "/a\\x00b\\x0d\\x7f"),
        ("/api/v1/files/a b/报告", "/api/v1/files/a b/报告"),
    ],
)
def test_printable_path_spells_control_characters_out(path, printed):
    assert printable_path(path) == printed
