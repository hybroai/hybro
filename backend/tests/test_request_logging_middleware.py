import asyncio
import json
import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from common.middleware.request_logging import RequestLoggingMiddleware
from common.observability.logging import StructuredFormatter


@pytest.fixture
def app() -> RequestLoggingMiddleware:
    application = FastAPI()

    @application.post("/items/{item_id}")
    async def item(item_id: str):
        return {"item_id": item_id}

    @application.get("/bad-request")
    async def bad_request():
        from fastapi import HTTPException

        raise HTTPException(status_code=422, detail="invalid")

    @application.get("/explode")
    async def explode():
        raise RuntimeError("private exception text")

    return RequestLoggingMiddleware(application)


@pytest.mark.parametrize(
    ("supplied", "expected"),
    [
        ("request-123", "request-123"),
        ("contains spaces", None),
        ("x" * 129, None),
    ],
)
def test_request_id_validation_response_header_and_route_template(
    app,
    caplog,
    supplied,
    expected,
):
    caplog.set_level(logging.INFO, logger="common.middleware.request_logging")
    with TestClient(app) as client:
        response = client.post(
            "/items/abc?secret=PRIVATE_QUERY",
            headers={"X-Request-ID": supplied},
            content="PRIVATE_BODY",
        )

    request_id = response.headers["X-Request-ID"]
    if expected is None:
        assert request_id != supplied
        assert len(request_id) == 36
    else:
        assert request_id == expected
    records = [
        record
        for record in caplog.records
        if record.getMessage() == "http_request_completed"
    ]
    assert len(records) == 1
    assert records[0].route == "/items/{item_id}"
    assert records[0].status == 200
    assert records[0].duration_ms >= 0
    assert records[0].request_id == request_id
    assert records[0].trace_id == request_id
    assert "PRIVATE_BODY" not in records[0].__dict__.values()
    assert "PRIVATE_QUERY" not in records[0].__dict__.values()


def test_missing_request_id_is_generated(app, caplog):
    caplog.set_level(logging.INFO, logger="common.middleware.request_logging")
    with TestClient(app) as client:
        response = client.get("/bad-request")

    assert len(response.headers["X-Request-ID"]) == 36
    record = next(
        record
        for record in caplog.records
        if record.getMessage() == "http_request_completed"
    )
    assert record.status == 422
    assert record.outcome == "client_error"


def test_unhandled_exception_returns_request_id_and_logs_once(app, caplog):
    caplog.set_level(logging.INFO, logger="common.middleware.request_logging")
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get(
            "/explode",
            headers={"X-Request-ID": "explode-request"},
        )

    assert response.status_code == 500
    assert response.headers["X-Request-ID"] == "explode-request"
    records = [
        record
        for record in caplog.records
        if record.getMessage() == "http_request_completed"
    ]
    assert len(records) == 1
    assert records[0].status == 500
    assert records[0].outcome == "error"
    assert records[0].error_type == "RuntimeError"
    assert len(records[0].error_fingerprint) == 16
    assert ":explode" in records[0].error_stack
    formatted = StructuredFormatter(
        output_format="json",
        environment="test",
        service_version="test",
    ).format(records[0])
    assert "private exception text" not in formatted
    assert json.loads(formatted)["error_type"] == "RuntimeError"


def test_unhandled_exception_still_propagates_to_test_client(app, caplog):
    caplog.set_level(logging.INFO, logger="common.middleware.request_logging")

    with TestClient(app) as client:
        with pytest.raises(RuntimeError, match="private exception text"):
            client.get("/explode")

    records = [
        record
        for record in caplog.records
        if record.getMessage() == "http_request_completed"
    ]
    assert len(records) == 1
    assert records[0].status == 500


@pytest.mark.asyncio
async def test_post_start_failure_overrides_success_status(caplog):
    private_sentinel = "PRIVATE_POST_START_FAILURE"

    async def downstream(scope, receive, send):
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [],
            }
        )
        raise RuntimeError(private_sentinel)

    middleware = RequestLoggingMiddleware(downstream)
    sent = []
    caplog.set_level(logging.INFO, logger="common.middleware.request_logging")

    async def send(message):
        sent.append(message)

    with pytest.raises(RuntimeError, match=private_sentinel):
        await middleware(
            {
                "type": "http",
                "method": "GET",
                "path": "/stream",
                "headers": [],
            },
            None,
            send,
        )

    record = next(
        record
        for record in caplog.records
        if record.getMessage() == "http_request_completed"
    )
    formatted = StructuredFormatter(
        output_format="json",
        environment="test",
        service_version="test",
    ).format(record)
    assert record.status == 200
    assert record.outcome == "error"
    assert record.error_type == "RuntimeError"
    assert private_sentinel not in formatted


@pytest.mark.asyncio
async def test_request_cancellation_is_logged_and_propagated(caplog):
    async def downstream(scope, receive, send):
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [],
            }
        )
        raise asyncio.CancelledError

    middleware = RequestLoggingMiddleware(downstream)
    caplog.set_level(logging.INFO, logger="common.middleware.request_logging")

    async def send(_message):
        return None

    with pytest.raises(asyncio.CancelledError):
        await middleware(
            {
                "type": "http",
                "method": "GET",
                "path": "/stream",
                "headers": [],
            },
            None,
            send,
        )

    record = next(
        record
        for record in caplog.records
        if record.getMessage() == "http_request_completed"
    )
    assert record.status == 200
    assert record.outcome == "cancelled"
    assert record.error_type == "CancelledError"


def _asgi_app(
    bodies: list[bytes],
    *,
    status: int = 200,
    content_type: bytes = b"application/json",
):
    async def application(scope, receive, send):
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [(b"content-type", content_type)],
            }
        )
        for index, body in enumerate(bodies):
            await send(
                {
                    "type": "http.response.body",
                    "body": body,
                    "more_body": index < len(bodies) - 1,
                }
            )

    application.bodies = bodies
    return application


async def _completed_record(application, caplog) -> logging.LogRecord:
    caplog.set_level(logging.INFO, logger="common.middleware.request_logging")
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    await RequestLoggingMiddleware(application)(
        {"type": "http", "method": "GET", "path": "/x", "headers": []},
        receive,
        send,
    )
    sent_bodies = [m["body"] for m in sent if m["type"] == "http.response.body"]
    assert sent[0]["type"] == "http.response.start"
    assert sent_bodies == application.bodies  # forwarded untouched
    [record] = [r for r in caplog.records if r.getMessage() == "http_request_completed"]
    return record


@pytest.mark.parametrize(
    ("envelope", "outcome", "envelope_status"),
    [
        ({"success": False, "status_code": 404}, "client_error", 404),
        ({"success": False, "status_code": 500}, "error", 500),
        ({"success": False}, "client_error", None),
        ({"success": False, "status_code": "500"}, "client_error", None),
        ({"success": False, "status_code": 200}, "client_error", 200),
        ({"success": True, "status_code": 500}, "success", None),
    ],
)
async def test_failure_envelope_sets_the_outcome(
    caplog, envelope, outcome, envelope_status
):
    record = await _completed_record(_asgi_app([json.dumps(envelope).encode()]), caplog)

    assert record.status == 200
    assert record.outcome == outcome
    assert getattr(record, "envelope_status", None) == envelope_status


@pytest.mark.parametrize(
    "application",
    [
        _asgi_app([b'{"success": false}'], content_type=b"text/event-stream"),
        _asgi_app([b"not json"]),
        _asgi_app([b'{"success": false, "pad": "' + b"x" * (64 * 1024) + b'"}']),
        _asgi_app([b'{"success": ', b"false}"]),
        _asgi_app([b'{"success": false}'], status=201),
        _asgi_app([b""]),
        _asgi_app([b'{"success": false, "x": ' + b"[" * 30000 + b"]" * 30000 + b"}"]),
    ],
    ids=[
        "streaming",
        "non_json",
        "oversized",
        "two_chunks",
        "not_200",
        "empty",
        "deeply_nested",
    ],
)
async def test_uninspected_responses_stay_success(caplog, application):
    record = await _completed_record(application, caplog)

    assert record.outcome == "success"
    assert not hasattr(record, "envelope_status")


async def test_exception_after_a_failure_envelope_reports_error(caplog):
    inner = _asgi_app([b'{"success": false, "status_code": 404}'])

    async def application(scope, receive, send):
        await inner(scope, receive, send)
        raise RuntimeError("after body")

    caplog.set_level(logging.INFO, logger="common.middleware.request_logging")

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        return None

    with pytest.raises(RuntimeError):
        await RequestLoggingMiddleware(application)(
            {"type": "http", "method": "GET", "path": "/x", "headers": []},
            receive,
            send,
        )

    [record] = [r for r in caplog.records if r.getMessage() == "http_request_completed"]
    assert record.outcome == "error"
    assert not hasattr(record, "envelope_status")


@pytest.mark.asyncio
async def test_404_413_and_429_log_unmatched_without_caller_path_text(caplog):
    import httpx
    from fastapi import Request

    from common.middleware.request_concurrency import (
        RequestConcurrencyLimitMiddleware,
    )
    from common.middleware.request_path import ControlCharacterPathMiddleware
    from common.middleware.request_size import RequestBodyLimitMiddleware

    application = FastAPI()

    @application.post("/api/v1/sessions/{session_id}/files")
    async def add_file(session_id: str, request: Request):
        body = await request.body()
        return {"session_id": session_id, "size": len(body)}

    pattern = r"^/api/v1/sessions/[^/]+/files$"
    application.add_middleware(
        RequestBodyLimitMiddleware,
        path="/api/v1/sessions",
        path_pattern=pattern,
        method="POST",
        max_bytes=16,
    )
    application.add_middleware(
        RequestConcurrencyLimitMiddleware,
        path="/api/v1/sessions",
        path_pattern=pattern,
        max_concurrent=1,
    )
    stack = RequestLoggingMiddleware(ControlCharacterPathMiddleware(application))

    text_400 = "free-text-400-control-char"
    text_404 = "free-text-404-secret-path"
    text_413_header = "free-text-413-content-length"
    text_413_stream = "free-text-413-streamed-body"
    text_429 = "free-text-429-concurrency-pool"
    text_405 = "free-text-405-wrong-method"

    started = asyncio.Event()
    finish = asyncio.Event()

    async def held_body():
        started.set()
        await finish.wait()
        yield b"ok"

    async def oversized_stream():
        yield b"x" * 32

    transport = httpx.ASGITransport(app=stack)
    caplog.set_level(logging.INFO, logger="common.middleware.request_logging")
    async with httpx.AsyncClient(
        transport=transport, base_url="http://hybro.test"
    ) as client:
        res_400 = await client.post(
            f"/api/v1/sessions/{text_400}/files%0A", content=b"ok"
        )
        res_404 = await client.get(f"/api/v1/unknown/{text_404}")
        res_413_header = await client.post(
            f"/api/v1/sessions/{text_413_header}/files",
            content=b"",
            headers={"Content-Length": "64"},
        )
        res_413_stream = await client.post(
            f"/api/v1/sessions/{text_413_stream}/files",
            content=oversized_stream(),
        )
        res_405 = await client.delete(f"/api/v1/sessions/{text_405}/files")

        holder = asyncio.create_task(
            client.post(
                "/api/v1/sessions/sess-valid/files",
                content=held_body(),
            )
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            res_429 = await client.post(
                f"/api/v1/sessions/{text_429}/files",
                content=b"ok",
            )
        finally:
            finish.set()
            res_200 = await holder

    assert res_400.status_code == 400
    assert res_404.status_code == 404
    assert res_413_header.status_code == 413
    assert res_413_stream.status_code == 413
    assert res_405.status_code == 405
    assert res_429.status_code == 429
    assert res_200.status_code == 200

    server_records = [
        r for r in caplog.records if not r.name.startswith(("httpx", "httpcore"))
    ]
    completed = [
        r for r in server_records if r.getMessage() == "http_request_completed"
    ]
    assert [(r.status, r.route) for r in completed] == [
        (400, "<unmatched>"),
        (404, "<unmatched>"),
        (413, "<unmatched>"),
        (413, "/api/v1/sessions/{session_id}/files"),
        (405, "/api/v1/sessions/{session_id}/files"),
        (429, "<unmatched>"),
        (200, "/api/v1/sessions/{session_id}/files"),
    ]
    for record in server_records:
        raw_text = f"{record.getMessage()} {vars(record)}"
        json_line = StructuredFormatter(
            output_format="json", environment="test", service_version="test"
        ).format(record)
        logfmt_line = StructuredFormatter(
            output_format="logfmt", environment="test", service_version="test"
        ).format(record)
        for sentinel in (
            text_400,
            text_404,
            text_413_header,
            text_413_stream,
            text_429,
            text_405,
        ):
            assert sentinel not in raw_text
            assert sentinel not in json_line
            assert sentinel not in logfmt_line
