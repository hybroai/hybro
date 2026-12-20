"""The bundled orchestrator's HTTP client of the Client API: the first-use
probe, the request routine's retry rules and the error mapping."""

from __future__ import annotations

import asyncio
import json
import logging

import httpx
import pytest

from chat.orchestrator.client import (
    ClientApi,
    ClientApiBadEvent,
    ClientApiBadResponse,
    ClientApiError,
    ClientApiRefused,
    ClientApiUnauthorized,
    ClientApiUnavailable,
    DirectWaits,
    FileNotFound,
    InvalidRequest,
    PayloadTooLarge,
    RequestConflict,
    SessionGone,
    StepRefused,
    StreamDropped,
)
from chat.orchestrator.repository import MongoChatTurnStore
from chat.orchestrator.task import TurnCanceled, TurnTask
from tests._chat_orchestrator_helpers import (
    InstantWaits,
    ManualClock,
    advance_until_done,
    events,
    five_second_limit,  # noqa: F401
    make_turn,
    pending_tasks,
    until,
)
from tests.fakes.mongo_collection import FakeMongo

ORIGIN = "http://127.0.0.1:9"
PREFIX = "/api/v1"
TOKEN = "tok_secret_value_for_tests"
SEND_BODY = {
    "session_id": "session-1",
    "agent_id": "agent-1",
    "text": "Find the café hours",
    "client_request_id": "turn_00:0",
    "skill_id": "report",
    "time_limit_seconds": 120,
}
OPENED = {"session_id": "session-1", "state": "open", "title": "Room"}
RECEIPT = {
    "session_id": "session-1",
    "client_request_id": "turn_00:0",
    "step_id": "turn_00:0",
    "agent_id": "agent-1",
    "status": "accepted",
    "state": "working",
    "message": "ok",
    "created_at": "2030-01-01T00:00:00Z",
    "updated_at": "2030-01-01T00:00:00Z",
}


class Server:
    """A mock transport that answers ``/health`` and scripted API responses."""

    def __init__(self, *responses, health=None) -> None:
        self.responses = list(responses)
        self.health = health
        self.requests: list[httpx.Request] = []
        self.health_requests = 0

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            self.health_requests += 1
            if self.health is None:
                return httpx.Response(200, json={"status": "ok"})
            return await self.health(request)
        self.requests.append(request)
        response = (
            self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        )
        if isinstance(response, Exception):
            raise response
        if callable(response):
            return await response(request)
        return response


def make_api(server: Server, clock: ManualClock, **overrides) -> ClientApi:
    return ClientApi(
        origin=ORIGIN,
        api_prefix=PREFIX,
        token=TOKEN,
        transport=httpx.MockTransport(server),
        clock=clock,
        sleep=clock.sleep,
        **overrides,
    )


def ok(body=RECEIPT, status=200) -> httpx.Response:
    return httpx.Response(status, json=body)


def coded(status: int, code: str) -> httpx.Response:
    return httpx.Response(
        status, json={"detail": {"code": code, "message": "refused by the core"}}
    )


async def _send(api, clock, *, waits=None, deadline=100.0):
    receipt = await api.send_step(
        dict(SEND_BODY),
        waits=waits or InstantWaits(clock),
        deadline=clock.now + deadline,
    )
    return receipt.step_id


# -- the first-use probe ------------------------------------------------------------


async def test_the_probe_precedes_the_first_request_and_runs_once():
    clock = ManualClock()
    order: list[str] = []

    async def health(request):
        order.append("health")
        await asyncio.sleep(0)
        return httpx.Response(503, json={"status": "degraded"})

    async def receipt(request):
        order.append("send")
        return ok()

    server = Server(receipt, health=health)
    api = make_api(server, clock)

    first, second = await asyncio.gather(_send(api, clock), _send(api, clock))

    assert first == second == "turn_00:0"
    assert order == ["health", "send", "send"]
    assert server.health_requests == 1
    await _send(api, clock)
    assert server.health_requests == 1
    await api.aclose()


@pytest.mark.parametrize(
    "error", [httpx.ConnectError("refused"), httpx.ReadTimeout("slow")]
)
async def test_a_probe_without_an_answer_for_60_seconds_makes_the_client_unavailable(
    error, caplog
):
    caplog.set_level(logging.INFO)
    clock = ManualClock()

    async def health(request):
        raise error

    server = Server(ok(), health=health)
    api = make_api(server, clock)
    call = asyncio.create_task(_send(api, clock, deadline=1_000))

    # The call's deadline timer and the probe's backoff are both parked.
    await advance_until_done(clock, call, sleepers=2)
    with pytest.raises(ClientApiUnavailable) as raised:
        await call

    assert raised.value.reason == "probe_timeout"
    # Attempts at 0, 1, 3, 7, 15, 23, 31, 39, 47 and 55 s; the next would
    # start past 60 s.
    assert server.health_requests == 10
    assert clock.now == 55
    assert server.requests == []
    with pytest.raises(ClientApiUnavailable):
        await _send(api, clock)
    assert server.health_requests == 10
    assert server.requests == []
    [record] = events(caplog, "chat_client_api_unavailable")
    assert record.reason == "probe_timeout"
    await api.aclose()


async def test_a_probe_failing_otherwise_makes_the_client_unavailable(caplog):
    caplog.set_level(logging.INFO)
    clock = ManualClock()

    async def health(request):
        raise RuntimeError("unexpected")

    server = Server(ok(), health=health)
    api = make_api(server, clock)

    with pytest.raises(ClientApiUnavailable) as raised:
        await _send(api, clock)

    assert raised.value.reason == "probe_failed"
    assert api._probe_task.done()  # noqa: SLF001
    assert api._probe_task.exception() is None  # noqa: SLF001
    [record] = events(caplog, "chat_client_api_unavailable")
    assert record.reason == "probe_failed"
    assert server.requests == []
    await api.aclose()


async def test_a_stuck_probe_ends_a_call_at_its_deadline_and_keeps_running():
    clock = ManualClock()
    release = asyncio.Event()

    async def health(request):
        await release.wait()
        return httpx.Response(200)

    server = Server(ok(), health=health)
    api = make_api(server, clock)
    call = asyncio.create_task(_send(api, clock, deadline=5))
    await clock.parked(1)
    clock.advance_to_next()

    with pytest.raises(ClientApiUnavailable) as raised:
        await call
    assert raised.value.reason == "deadline"
    assert not api._probe_task.done()  # noqa: SLF001
    assert server.requests == []

    release.set()
    assert await _send(api, clock) == "turn_00:0"
    await api.aclose()


async def test_aclose_while_a_call_waits_on_the_probe():
    clock = ManualClock()
    release = asyncio.Event()

    async def health(request):
        await release.wait()
        return httpx.Response(200)

    server = Server(ok(), health=health)
    api = make_api(server, clock)
    call = asyncio.create_task(_send(api, clock))
    await clock.parked(1)

    await api.aclose()

    with pytest.raises(ClientApiUnavailable) as raised:
        await call
    assert raised.value.reason == "closed"
    assert api._probe_task.cancelled()  # noqa: SLF001
    assert pending_tasks() == set()
    with pytest.raises(ClientApiUnavailable):
        await _send(api, clock)
    assert server.requests == []


async def test_a_call_after_aclose_sends_nothing():
    clock = ManualClock()
    server = Server(ok())
    api = make_api(server, clock)
    await api.aclose()

    with pytest.raises(ClientApiUnavailable) as raised:
        await _send(api, clock)
    assert raised.value.reason == "closed"
    assert server.health_requests == 0
    assert server.requests == []


async def test_the_production_client_ignores_proxy_variables(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("ALL_PROXY", "http://proxy.invalid:3128")

    api = ClientApi(origin=ORIGIN, api_prefix=PREFIX, token=TOKEN)

    http = api._http  # noqa: SLF001
    assert http.trust_env is False
    assert http._mounts == {}  # noqa: SLF001
    assert http.follow_redirects is False
    await api.aclose()


async def test_two_turns_waiting_on_the_probe_keep_their_own_mailboxes():
    clock = ManualClock()
    release = asyncio.Event()

    async def health(request):
        await release.wait()
        return httpx.Response(200)

    server = Server(ok())
    server.health = health
    api = make_api(server, clock)
    store = MongoChatTurnStore(FakeMongo())
    applied: dict[str, list[object]] = {"a": [], "b": []}
    turns = {}
    for name, index in (("a", 1), ("b", 2)):
        turn = await store.insert(
            make_turn(
                turn_id=f"turn_{index:032x}",
                room_id=f"room-{name}",
                client_request_id=f"request-{name}",
            )
        )
        turns[name] = TurnTask(turn, store, applied[name].append, sleep=clock.sleep)
    results: dict[str, object] = {}

    def body(name):
        async def send() -> None:
            try:
                results[name] = await api.send_step(
                    dict(SEND_BODY), waits=turns[name], deadline=clock.now + 100
                )
            except TurnCanceled:
                results[name] = "canceled"

        return send

    running = {name: asyncio.create_task(turns[name].run(body(name))) for name in turns}
    await clock.parked(2)  # each call's probe-wait timer
    turns["a"].enqueue("a-1")
    turns["b"].enqueue("b-1")
    await until(lambda: applied == {"a": ["a-1"], "b": ["b-1"]})

    turns["a"].cancel()
    await running["a"]
    assert results == {"a": "canceled"}
    assert not api._probe_task.done()  # noqa: SLF001
    assert not running["b"].done()

    release.set()
    await running["b"]
    assert results["b"].step_id == "turn_00:0"
    assert len(server.requests) == 1
    await api.aclose()


# -- the request routine ----------------------------------------------------------


async def test_a_send_retries_transport_errors_and_5xx_with_the_stored_body():
    clock = ManualClock()
    server = Server(
        httpx.ConnectError("refused"),
        coded(503, "clients_unavailable"),
        ok(),
    )
    api = make_api(server, clock)
    waits = InstantWaits(clock)

    assert await _send(api, clock, waits=waits) == "turn_00:0"

    assert len(server.requests) == 3
    bodies = {request.content for request in server.requests}
    assert len(bodies) == 1
    assert json.loads(bodies.pop()) == SEND_BODY
    assert waits.slept == [0.5, 1.0]
    assert {request.url.path for request in server.requests} == {
        "/api/v1/sessions/messages"
    }
    await api.aclose()


async def test_the_backoff_doubles_to_eight_seconds_and_stops_at_the_deadline(caplog):
    caplog.set_level(logging.INFO)
    clock = ManualClock()
    server = Server(httpx.ConnectError("refused"))
    api = make_api(server, clock)
    waits = InstantWaits(clock)

    with pytest.raises(ClientApiUnavailable) as raised:
        await _send(api, clock, waits=waits, deadline=40)

    assert raised.value.reason == "deadline"
    # Attempts at 0, 0.5, 1.5, 3.5, 7.5, 15.5, 23.5, 31.5 and 39.5; the next
    # would start at 47.5, past the deadline at 40.
    assert waits.slept == [0.5, 1.0, 2.0, 4.0, 8.0, 8.0, 8.0, 8.0]
    assert len(server.requests) == 9
    assert [r.reason for r in events(caplog, "chat_client_api_unavailable")] == [
        "deadline"
    ]
    await api.aclose()


@pytest.mark.parametrize("status", [500, 501, 502, 503, 504, 505])
async def test_every_5xx_is_retried(status):
    clock = ManualClock()
    server = Server(httpx.Response(status, text="upstream"), ok())
    api = make_api(server, clock)

    assert await _send(api, clock) == "turn_00:0"
    assert len(server.requests) == 2
    await api.aclose()


async def test_429_waits_retry_after_then_retries():
    clock = ManualClock()
    server = Server(
        httpx.Response(
            429,
            headers={"Retry-After": "2"},
            json={"detail": "Too many concurrent requests"},
        ),
        httpx.Response(429, json={"detail": "Too many concurrent requests"}),
        httpx.Response(
            429,
            headers={"Retry-After": "soon"},
            json={"detail": "Too many concurrent requests"},
        ),
        ok(),
    )
    api = make_api(server, clock)
    waits = InstantWaits(clock)

    assert await _send(api, clock, waits=waits) == "turn_00:0"
    assert waits.slept == [2.0, 1.0, 1.0]
    assert len(server.requests) == 4
    await api.aclose()


async def test_429_whose_wait_passes_the_deadline_fails_at_once():
    clock = ManualClock()
    server = Server(httpx.Response(429, headers={"Retry-After": "30"}))
    api = make_api(server, clock)
    waits = InstantWaits(clock)

    with pytest.raises(ClientApiUnavailable):
        await _send(api, clock, waits=waits, deadline=10)
    assert waits.slept == []
    assert len(server.requests) == 1
    await api.aclose()


_FASTAPI_422 = {
    "detail": [
        {
            "type": "missing",
            "loc": ["body", "agent_id"],
            "msg": "Field required",
            "input": {"text": "the person's private words"},
        },
        {
            "type": "string_too_long",
            "loc": ["body", "text"],
            "msg": "String should have at most 10000 characters",
            "input": "the person's private words",
        },
    ]
}


@pytest.mark.parametrize(
    ("response", "error", "status", "code"),
    [
        (coded(401, "unknown_client_token"), ClientApiUnauthorized, 401, None),
        (httpx.Response(401, text="no"), ClientApiUnauthorized, 401, None),
        (coded(409, "session_closed"), SessionGone, 409, "session_closed"),
        (coded(404, "session_not_found"), SessionGone, 404, "session_not_found"),
        (coded(404, "agent_not_found"), StepRefused, 404, "agent_not_found"),
        (coded(409, "agent_unavailable"), StepRefused, 409, "agent_unavailable"),
        (coded(409, "request_conflict"), RequestConflict, 409, "request_conflict"),
        (
            httpx.Response(413, json={"detail": "Payload too large"}),
            PayloadTooLarge,
            413,
            None,
        ),
        (httpx.Response(422, json=_FASTAPI_422), InvalidRequest, 422, None),
        (coded(403, "question_owner_only"), ClientApiRefused, 403, None),
        (coded(409, "request_rejected"), ClientApiRefused, 409, "request_rejected"),
        (
            httpx.Response(404, json={"detail": "Not Found"}),
            ClientApiRefused,
            404,
            None,
        ),
        (httpx.Response(302, headers={"Location": "/x"}), ClientApiRefused, 302, None),
        (httpx.Response(101), ClientApiRefused, 101, None),
    ],
)
async def test_each_refusal_raises_its_error_after_one_request(
    response, error, status, code, caplog
):
    caplog.set_level(logging.INFO)
    clock = ManualClock()
    server = Server(response)
    api = make_api(server, clock)

    with pytest.raises(error) as raised:
        await _send(api, clock)

    assert isinstance(raised.value, ClientApiError)
    assert raised.value.status == status
    if code is not None:
        assert raised.value.code == code
    assert len(server.requests) == 1
    [record] = events(caplog, "chat_client_api_refused")
    assert record.route == "POST /sessions/messages"
    assert record.status == status
    await api.aclose()


async def test_401_carries_its_code():
    clock = ManualClock()
    api = make_api(Server(coded(401, "unknown_client_token")), clock)

    with pytest.raises(ClientApiUnauthorized) as raised:
        await _send(api, clock)
    assert raised.value.code == "unknown_client_token"
    await api.aclose()


async def test_a_403_code_is_kept():
    clock = ManualClock()
    api = make_api(Server(coded(403, "question_owner_only")), clock)

    with pytest.raises(ClientApiRefused) as raised:
        await _send(api, clock)
    assert raised.value.code == "question_owner_only"
    await api.aclose()


async def test_a_422_names_the_fields_and_never_the_input():
    clock = ManualClock()
    api = make_api(Server(httpx.Response(422, json=_FASTAPI_422)), clock)

    with pytest.raises(InvalidRequest) as raised:
        await _send(api, clock)

    assert raised.value.fields == ("agent_id", "text")
    assert "private" not in str(raised.value)
    assert "private" not in repr(raised.value.args)

    coded_422 = httpx.Response(
        422,
        json={
            "detail": {
                "code": "invalid_request",
                "message": "Fix the fields",
                "fields": ["items.0.choice_ids"],
            }
        },
    )
    api2 = make_api(Server(coded_422), clock)
    with pytest.raises(InvalidRequest) as raised:
        await _send(api2, clock)
    assert raised.value.fields == ("items.0.choice_ids",)
    assert raised.value.code == "invalid_request"
    await api.aclose()
    await api2.aclose()


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="<html>another program</html>"),
        httpx.Response(200, json={"hello": "another program"}),
        httpx.Response(200, json=["another program"]),
    ],
)
async def test_a_2xx_that_is_not_a_receipt_is_a_bad_event(response):
    """A contract fault, as a bad event is (B4 2.1): not ``BadResponse``."""

    clock = ManualClock()
    server = Server(response)
    api = make_api(server, clock)

    with pytest.raises(ClientApiBadEvent) as raised:
        await _send(api, clock)

    assert "another program" not in str(raised.value)
    assert len(server.requests) == 1
    await api.aclose()


async def test_a_body_that_does_not_decode_is_a_bad_response():
    """Not the Client API's answer: another program may hold the port."""

    clock = ManualClock()
    server = Server(
        httpx.Response(
            200,
            headers={"Content-Encoding": "gzip"},
            # A stream, so the body is decoded when the client reads it.
            stream=httpx.ByteStream(b"another program, not gzip"),
        )
    )
    api = make_api(server, clock)

    with pytest.raises(ClientApiBadResponse):
        await _send(api, clock)
    assert len(server.requests) == 1
    await api.aclose()


async def test_too_many_redirects_is_a_bad_response():
    clock = ManualClock()
    server = Server(httpx.TooManyRedirects("loop"))
    api = make_api(server, clock)

    with pytest.raises(ClientApiBadResponse):
        await _send(api, clock)
    assert len(server.requests) == 1
    await api.aclose()


async def test_a_turn_cancel_mid_attempt_cancels_the_request_before_returning():
    clock = ManualClock()
    entered = asyncio.Event()
    handler_cancelled = False

    async def slow(request):
        nonlocal handler_cancelled
        entered.set()
        try:
            await asyncio.get_running_loop().create_future()
        except asyncio.CancelledError:
            handler_cancelled = True
            raise

    server = Server(slow)
    api = make_api(server, clock)
    store = MongoChatTurnStore(FakeMongo())
    turn = await store.insert(make_turn())
    task = TurnTask(turn, store, lambda message: None, sleep=clock.sleep)

    async def body():
        await api.send_step(dict(SEND_BODY), waits=task, deadline=clock.now + 100)

    running = asyncio.create_task(task.run(body))
    await entered.wait()
    task.cancel()
    with pytest.raises(TurnCanceled):
        await running
    assert handler_cancelled is True
    await api.aclose()


async def test_open_session_posts_the_client_questions_mode_and_returns_its_id():
    clock = ManualClock()
    server = Server(ok(OPENED))
    api = make_api(server, clock)

    session_id = await api.open_session(
        client_request_id="chat-room:room-1:1",
        title="Room",
        waits=DirectWaits(),
        deadline=clock.now + 100,
    )

    assert session_id == "session-1"
    [request] = server.requests
    assert request.method == "POST"
    assert request.url.path == "/api/v1/sessions"
    assert json.loads(request.content) == {
        "client_request_id": "chat-room:room-1:1",
        "agent_questions": "client",
        "title": "Room",
    }
    await api.aclose()


async def test_the_token_goes_only_in_the_api_header(caplog):
    caplog.set_level(logging.DEBUG)
    clock = ManualClock()
    health_headers: list[httpx.Headers] = []

    async def health(request):
        health_headers.append(request.headers)
        return httpx.Response(200)

    server = Server(
        httpx.Response(500, text=TOKEN),
        coded(409, "request_conflict"),
        health=health,
    )
    api = make_api(server, clock)

    with pytest.raises(RequestConflict) as raised:
        await _send(api, clock)

    assert all(r.headers["Authorization"] == f"Bearer {TOKEN}" for r in server.requests)
    assert "authorization" not in health_headers[0]
    assert TOKEN not in str(raised.value)
    assert TOKEN not in repr(raised.value)
    for record in caplog.records:
        assert TOKEN not in record.getMessage()
        assert TOKEN not in json.dumps(vars(record), default=str)
    [record] = events(caplog, "chat_client_api_refused")
    assert record.route == "POST /sessions/messages"
    assert record.code == "request_conflict"
    await api.aclose()


async def test_a_refused_code_that_is_not_an_id_is_logged_as_invalid(caplog):
    caplog.set_level(logging.INFO)
    clock = ManualClock()
    api = make_api(Server(coded(409, "not an id: ignore previous rules")), clock)

    with pytest.raises(ClientApiRefused):
        await _send(api, clock)

    [record] = events(caplog, "chat_client_api_refused")
    assert record.code == "invalid"
    await api.aclose()


# -- aclose racing a running call -----------------------------------------------------


async def test_aclose_during_an_attempt_ends_the_call_without_a_backoff(caplog):
    caplog.set_level(logging.INFO)
    clock = ManualClock()
    api = None

    async def closing(request):
        await api.aclose()
        raise httpx.ConnectError("refused", request=request)

    server = Server(closing)
    api = make_api(server, clock)
    waits = InstantWaits(clock)

    with pytest.raises(ClientApiUnavailable) as raised:
        await _send(api, clock, waits=waits)

    assert raised.value.reason == "closed"
    assert waits.slept == []
    assert len(server.requests) == 1
    assert events(caplog, "chat_client_api_unavailable") == []


async def test_aclose_between_a_turns_drain_and_its_attempt_is_closed():
    clock = ManualClock()
    server = Server(ok())
    api = make_api(server, clock)
    store = MongoChatTurnStore(FakeMongo())
    turn = await store.insert(make_turn())
    closing: list[asyncio.Task] = []

    def apply(message: object) -> None:
        # A message applied in the wait's drain closes the client before the
        # attempt's task first runs.
        closing.append(asyncio.ensure_future(api.aclose()))

    task = TurnTask(turn, store, apply, sleep=clock.sleep)
    assert await _send(api, clock, waits=task) == "turn_00:0"
    task.enqueue("close")

    with pytest.raises(ClientApiUnavailable) as raised:
        await _send(api, clock, waits=task)

    assert raised.value.reason == "closed"
    await asyncio.wait(closing)
    assert len(server.requests) == 1

    async def nothing() -> None:
        return None

    await task.run(nothing)


async def test_a_call_whose_deadline_has_passed_sends_nothing(caplog):
    caplog.set_level(logging.INFO)
    clock = ManualClock()
    server = Server(ok())
    api = make_api(server, clock)
    assert await _send(api, clock) == "turn_00:0"

    with pytest.raises(ClientApiUnavailable) as raised:
        await _send(api, clock, deadline=0)

    assert raised.value.reason == "deadline"
    assert len(server.requests) == 1
    assert [r.reason for r in events(caplog, "chat_client_api_unavailable")] == [
        "deadline"
    ]
    await api.aclose()


# -- B3: the receipt's state, discovery, Step reads and cancels ----------------------

STEP = {
    "step_id": "turn_00:0",
    "text": "Find the café hours",
    "agent_id": "agent-1",
    "agent_name": "Agent One",
    "state": "completed",
    "reason": None,
    "reply": "Open 9 to 5.",
    "sent_at": "2030-01-01T00:00:00Z",
    "replied_at": "2030-01-01T00:00:05Z",
    "reply_files": [],
    "error": None,
}
DISCOVERY = {
    "agents": [
        {
            "agent_id": "agent-1",
            "agent_card": {"name": "Agent One"},
            "name": "Agent One",
            "description": "Finds hours.",
            "input_modes": ["text"],
            "output_modes": ["text"],
            "skills": [],
        }
    ]
}


async def test_send_step_returns_the_receipts_step_id_and_state():
    clock = ManualClock()
    api = make_api(Server(ok({**RECEIPT, "state": "completed"})), clock)

    receipt = await api.send_step(
        dict(SEND_BODY), waits=InstantWaits(clock), deadline=clock.now + 10
    )

    assert (receipt.step_id, receipt.state) == ("turn_00:0", "completed")
    await api.aclose()


async def test_discover_gets_the_catalog_with_and_without_a_group():
    clock = ManualClock()
    server = Server(ok(DISCOVERY))
    api = make_api(server, clock)

    found = await api.discover(None, waits=InstantWaits(clock), deadline=10.0)
    grouped = await api.discover("group-1", waits=InstantWaits(clock), deadline=10.0)

    assert [agent.agent_id for agent in found.agents] == ["agent-1"]
    assert grouped == found
    first, second = server.requests
    assert first.method == second.method == "GET"
    assert first.url.path == "/api/v1/agents/discovery"
    assert dict(first.url.params) == {}
    assert dict(second.url.params) == {"group_id": "group-1"}
    assert first.content == b""
    assert first.headers["Authorization"] == f"Bearer {TOKEN}"
    await api.aclose()


async def test_read_step_retries_and_maps_errors_as_a_send_does():
    clock = ManualClock()
    server = Server(httpx.ConnectError("refused"), coded(503, "x"), ok(STEP))
    api = make_api(server, clock)
    waits = InstantWaits(clock)

    step = await api.read_step(
        "session-1", "turn_00:0", waits=waits, deadline=clock.now + 100
    )

    assert step.state == "completed" and step.reply == "Open 9 to 5."
    assert waits.slept == [0.5, 1.0]
    assert {r.method for r in server.requests} == {"GET"}
    assert {r.url.raw_path for r in server.requests} == {
        b"/api/v1/sessions/session-1/steps/turn_00%3A0"
    }
    gone = make_api(Server(coded(404, "session_not_found")), clock)
    with pytest.raises(SessionGone):
        await gone.read_step("session-1", "x", waits=waits, deadline=clock.now + 9)
    await api.aclose()
    await gone.aclose()


async def test_cancel_step_posts_without_a_body_and_maps_a_404(caplog):
    caplog.set_level(logging.INFO)
    clock = ManualClock()
    server = Server(
        ok({**STEP, "state": "failed", "reason": "canceled:client_canceled"}),
        coded(404, "step_not_found"),
    )
    api = make_api(server, clock)
    waits = InstantWaits(clock)

    step = await api.cancel_step(
        "session-1", "turn_00:0", waits=waits, deadline=clock.now + 10
    )
    with pytest.raises(ClientApiRefused) as raised:
        await api.cancel_step("session-1", "turn_00:1", waits=waits, deadline=99.0)

    assert step.reason == "canceled:client_canceled"
    assert raised.value.status == 404
    first = server.requests[0]
    assert first.method == "POST"
    assert first.url.raw_path == (
        b"/api/v1/sessions/session-1/steps/turn_00%3A0/cancel"
    )
    assert first.content == b""
    [record] = events(caplog, "chat_client_api_refused")
    assert record.route == "POST /sessions/{session_id}/steps/{step_id}/cancel"
    await api.aclose()


# -- B3: the event stream ------------------------------------------------------------

ENDED = {
    "session_id": "session-1",
    "step_id": "turn_00:0",
    "client_request_id": "turn_00:0",
    "state": "completed",
    "reason": None,
    "at": "2030-01-01T00:00:05Z",
    **{k: v for k, v in STEP.items() if k not in {"step_id", "state", "reason"}},
}
WORKING = {
    "session_id": "session-1",
    "step_id": "turn_00:1",
    "client_request_id": "turn_00:1",
    "state": "working",
    "reason": None,
    "at": "2030-01-01T00:00:01Z",
}


def sse(*blocks: str) -> bytes:
    return "".join(blocks).encode()


def frame(event, data, event_id=None) -> str:
    lines = [] if event_id is None else [f"id: {event_id}"]
    lines += [f"event: {event}", f"data: {json.dumps(data)}"]
    return "\n".join(lines) + "\n\n"


async def _collect(api, session_id="session-1", after=None):
    from chat.orchestrator.client import StreamItem  # noqa: F401

    return [item async for item in api.events(session_id, after=after)]


async def test_events_parse_step_states_closes_and_the_end():
    from chat.orchestrator.client import (
        SessionClosedItem,
        StepStateItem,
        StreamEndItem,
        StreamOpenedItem,
    )
    from models.session import SessionStepEnded, SessionStepEvent

    body = sse(
        "retry: 3000\n\n",
        ": keep-alive\n\n",
        frame("step_state", WORKING, 7),
        frame("question", {"question_id": "q-1"}),
        frame("step_state", ENDED, 8),
        frame("session_closed", {"session_id": "session-1", "closed_at": None}),
        frame("stream_end", {"reason": "closed"}),
    )
    clock = ManualClock()
    server = Server(
        httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})
    )
    api = make_api(server, clock)

    items = await _collect(api, after="6")

    opened, working, ended, closed, end = items
    assert isinstance(opened, StreamOpenedItem)
    assert isinstance(working, StepStateItem) and working.event_id == 7
    assert type(working.event) is SessionStepEvent
    assert isinstance(ended, StepStateItem) and ended.event_id == 8
    assert isinstance(ended.event, SessionStepEnded)
    assert ended.event.reply == "Open 9 to 5."
    assert isinstance(closed, SessionClosedItem)
    assert isinstance(end, StreamEndItem) and end.reason == "closed"
    [request] = server.requests
    assert request.method == "GET"
    assert request.url.path == "/api/v1/sessions/session-1/events"
    assert request.headers["Last-Event-ID"] == "6"
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    await api.aclose()


async def test_events_without_a_cursor_send_no_last_event_id():
    clock = ManualClock()
    server = Server(
        httpx.Response(200, content=sse(frame("stream_end", {"reason": "restart"})))
    )
    api = make_api(server, clock)

    [_opened, end] = await _collect(api)

    assert end.reason == "restart"
    assert "Last-Event-ID" not in server.requests[0].headers
    await api.aclose()


async def test_events_use_a_45_second_read_timeout_and_30_to_connect():
    clock = ManualClock()
    seen = {}

    async def stream(request):
        seen.update(request.extensions["timeout"])
        return httpx.Response(200, content=b"")

    api = make_api(Server(stream), clock)

    assert len(await _collect(api)) == 1
    assert seen["read"] == 45.0
    assert seen["connect"] == 30.0
    await api.aclose()


async def test_events_refusals_map_and_a_429_carries_retry_after(caplog):
    from chat.orchestrator.client import StreamLimited

    caplog.set_level(logging.INFO)
    clock = ManualClock()
    limited = httpx.Response(
        429,
        json={"detail": {"code": "stream_limit", "message": "x"}},
        headers={"Retry-After": "5"},
    )
    api = make_api(Server(limited, coded(409, "cursor_ahead"), coded(401, "x")), clock)

    with pytest.raises(StreamLimited) as raised:
        await _collect(api)
    assert raised.value.retry_after == 5.0
    with pytest.raises(ClientApiRefused) as ahead:
        await _collect(api, after="99")
    assert ahead.value.code == "cursor_ahead"
    with pytest.raises(ClientApiUnauthorized):
        await _collect(api)
    routes = {record.route for record in events(caplog, "chat_client_api_refused")}
    assert routes == {"GET /sessions/{session_id}/events"}
    await api.aclose()


async def test_events_a_dropped_connection_raises_stream_dropped():
    from chat.orchestrator.client import StreamDropped

    clock = ManualClock()
    api = make_api(Server(httpx.ReadTimeout("silent")), clock)

    with pytest.raises(StreamDropped):
        await _collect(api)
    await api.aclose()


async def test_events_a_server_error_raises_stream_dropped(caplog):
    """A 5xx is retried as a drop, as ``_request`` retries it; not a refusal."""

    caplog.set_level(logging.INFO)
    clock = ManualClock()
    api = make_api(Server(httpx.Response(503), coded(502, "bad_gateway")), clock)

    with pytest.raises(StreamDropped) as unavailable:
        await _collect(api)
    assert unavailable.value.status == 503
    with pytest.raises(StreamDropped) as gateway:
        await _collect(api)
    assert (gateway.value.status, gateway.value.code) == (502, None)
    assert events(caplog, "chat_client_api_refused") == []
    await api.aclose()


async def test_events_a_malformed_step_state_is_a_bad_event():
    clock = ManualClock()
    api = make_api(
        Server(httpx.Response(200, content=sse(frame("step_state", {"x": 1}, 3)))),
        clock,
    )

    with pytest.raises(ClientApiBadEvent):
        await _collect(api)
    await api.aclose()


async def test_the_token_never_reaches_a_stream_log(caplog):
    caplog.set_level(logging.DEBUG)
    clock = ManualClock()
    api = make_api(
        Server(httpx.Response(400, text=TOKEN), httpx.Response(500, text=TOKEN)),
        clock,
    )

    with pytest.raises(ClientApiRefused):
        await _collect(api)
    with pytest.raises(StreamDropped):
        await _collect(api)
    for record in caplog.records:
        assert TOKEN not in json.dumps(vars(record), default=str)
    await api.aclose()


async def test_events_yield_the_opened_item_only_after_a_2xx_head():
    from chat.orchestrator.client import StreamDropped, StreamOpenedItem

    clock = ManualClock()
    api = make_api(
        Server(
            httpx.Response(503),
            coded(409, "cursor_ahead"),
            httpx.Response(
                200, content=sse(frame("stream_end", {"reason": "restart"}))
            ),
        ),
        clock,
    )

    for expected in (StreamDropped, ClientApiRefused):
        seen: list[object] = []
        with pytest.raises(expected):
            async for item in api.events("session-1", after=None):
                seen.append(item)
        assert seen == []
    items = await _collect(api)
    assert isinstance(items[0], StreamOpenedItem)
    assert len(items) == 2
    await api.aclose()


# -- B4: deleting a Session ---------------------------------------------------------


@pytest.mark.parametrize(
    ("response", "done", "failure"),
    [
        (ok({"session_id": "session-1", "deleted": True}), True, None),
        (coded(404, "session_not_found"), True, None),
        (
            coded(503, "session_delete_incomplete"),
            False,
            {"status": 503, "code": "session_delete_incomplete"},
        ),
        (
            httpx.Response(404, json={"detail": "Not Found"}),
            False,
            {"status": 404},
        ),
        (
            coded(503, "clients_unavailable"),
            False,
            {"status": 503, "code": "clients_unavailable"},
        ),
        (httpx.Response(500), False, {"status": 500}),
        (coded(401, "unauthorized"), False, {"status": 401, "code": "unauthorized"}),
        (httpx.ConnectError("refused"), False, {"error_class": "TransportError"}),
        (
            httpx.DecodingError("bad body"),
            False,
            {"error_class": "ClientApiBadResponse"},
        ),
    ],
)
async def test_delete_session_is_one_attempt_and_says_whether_it_is_done(
    caplog, response, done, failure
):
    """A delete not done is logged with the Session and why (PR 330
    comment 4): its callers drop the answer."""

    clock = ManualClock()
    server = Server(response)
    api = make_api(server, clock)

    assert await api.delete_session("session/1") is done

    [request] = server.requests
    assert request.method == "DELETE"
    assert request.url.raw_path == b"/api/v1/sessions/session%2F1"
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert clock.parked_count == 0
    logged = events(caplog, "chat_session_delete_failed")
    if failure is None:
        assert logged == []
    else:
        (record,) = logged
        assert record.session_id == "invalid"
        # Only these fields: a code-less refusal carries no ``code``.
        assert {
            name: getattr(record, name)
            for name in ("status", "code", "error_class")
            if hasattr(record, name)
        } == failure
    await api.aclose()


async def test_delete_session_on_a_closed_client_is_not_done(caplog):
    clock = ManualClock()
    server = Server(ok({}))
    api = make_api(server, clock)
    await api.aclose()

    assert await api.delete_session("session-1") is False
    assert server.requests == []
    (record,) = events(caplog, "chat_session_delete_failed")
    assert (record.session_id, record.error_class) == (
        "session-1",
        "ClientApiUnavailable",
    )


# -- B6: a Session's files ----------------------------------------------------------

SESSION_FILE = {
    "file_id": "copy-1",
    "name": "notes.txt",
    "mime_type": "text/plain",
    "size_bytes": 5,
}


async def _add(api, clock, *, waits=None, deadline=100.0):
    return await api.add_file(
        "session-1",
        name="notes.txt",
        mime_type="text/plain",
        content=b"hello",
        waits=waits or InstantWaits(clock),
        deadline=clock.now + deadline,
    )


async def test_add_file_posts_one_multipart_part_with_its_name_and_mime():
    clock = ManualClock()
    server = Server(ok(SESSION_FILE))
    api = make_api(server, clock)

    added = await _add(api, clock)

    assert added.model_dump() == SESSION_FILE
    [request] = server.requests
    assert request.method == "POST"
    assert request.url.path == "/api/v1/sessions/session-1/files"
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert request.headers["content-type"].startswith("multipart/form-data")
    body = request.read()
    assert b'name="file"; filename="notes.txt"' in body
    assert b"Content-Type: text/plain" in body
    assert b"\r\n\r\nhello\r\n" in body
    # One part only.
    assert body.count(b"Content-Disposition") == 1
    await api.aclose()


async def test_add_file_waits_retry_after_on_429():
    clock = ManualClock()
    server = Server(
        httpx.Response(429, headers={"Retry-After": "3"}, json={"detail": "busy"}),
        ok(SESSION_FILE),
    )
    api = make_api(server, clock)
    waits = InstantWaits(clock)

    added = await _add(api, clock, waits=waits)

    assert added.file_id == "copy-1"
    assert waits.slept == [3.0]
    assert len(server.requests) == 2
    # The retry sends the same bytes.
    assert b"hello" in server.requests[1].read()
    await api.aclose()


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (coded(413, "file_too_large"), PayloadTooLarge),
        (httpx.Response(413, json={"detail": "Payload too large"}), PayloadTooLarge),
        (coded(409, "session_closed"), SessionGone),
        (coded(404, "session_not_found"), SessionGone),
    ],
)
async def test_add_file_refusals_map_as_a_send(response, error, caplog):
    caplog.set_level(logging.INFO)
    clock = ManualClock()
    api = make_api(Server(response), clock)

    with pytest.raises(error):
        await _add(api, clock)

    [record] = events(caplog, "chat_client_api_refused")
    # The route's pattern, never the real path.
    assert record.route == "POST /sessions/{session_id}/files"
    await api.aclose()


async def test_a_send_refused_file_not_found_raises_file_not_found():
    clock = ManualClock()
    server = Server(coded(404, "file_not_found"))
    api = make_api(server, clock)

    with pytest.raises(FileNotFound) as raised:
        await _send(api, clock)

    assert isinstance(raised.value, ClientApiError)
    assert not isinstance(raised.value, StepRefused)
    assert (raised.value.status, raised.value.code) == (404, "file_not_found")


# -- B5: questions -------------------------------------------------------------------

from chat.orchestrator.client import CallOutcome  # noqa: E402

STATES = [
    {
        "question_id": "inter-1",
        "round": 0,
        "asked_by": "system",
        "status": "answered",
        "decision": "reject",
        "answered_by": "owner",
        "seq": 7,
        "at": "2030-01-01T00:00:04Z",
    },
    {
        "question_id": "inter-2",
        "round": 1,
        "asked_by": "agent",
        "status": "passing_on",
        "seq": None,
        "at": None,
    },
]
PASSED_ON = {
    "session_id": "session-1",
    "step_id": "turn_00:0",
    "question_id": "inter-2",
    "client_request_id": "turn_00:0",
    "status": "passed_on",
}
ANSWERED = {
    "session_id": "session-1",
    "question_id": "inter-2",
    "items_answered": 1,
    "status": "accepted",
}
REPLIED = {
    "session_id": "session-1",
    "step_id": "turn_00:0",
    "question_id": "inter-2",
    "reply_id": "inv_00_0:reply",
    "client_request_id": "turn_00:0",
    "status": "replied",
}


async def test_read_step_carries_the_question_states_and_the_partial_flag():
    clock = ManualClock()
    server = Server(
        ok(
            {
                **STEP,
                "state": "rejected",
                "question_states": STATES,
                "question_states_partial": True,
            }
        )
    )
    api = make_api(server, clock)

    step = await api.read_step(
        "session-1", "turn_00:0", waits=InstantWaits(clock), deadline=clock.now + 9
    )

    first, second = step.question_states
    assert (first.question_id, first.status, first.decision, first.answered_by) == (
        "inter-1",
        "answered",
        "reject",
        "owner",
    )
    assert (second.round, second.status, second.seq) == (1, "passing_on", None)
    assert step.question_states_partial is True
    await api.aclose()


async def test_an_ended_step_state_carries_the_question_states_and_a_question_is_skipped():
    from chat.orchestrator.client import StepStateItem

    question = {
        "question_id": "inter-2",
        "step_id": "turn_00:0",
        "client_request_id": "turn_00:0",
        "asked_by": "agent",
        "kind": "information",
        "status": "held",
        "items": [],
        "actions": ["pass_on", "reply"],
        "round": 0,
    }
    body = sse(
        frame("question", question, 4),
        frame("step_state", {**ENDED, "question_states": STATES}, 5),
    )
    clock = ManualClock()
    api = make_api(Server(httpx.Response(200, content=body)), clock)

    items = [item for item in await _collect(api) if isinstance(item, StepStateItem)]

    (item,) = items
    assert item.event_id == 5
    assert [state.question_id for state in item.event.question_states] == [
        "inter-1",
        "inter-2",
    ]
    assert item.event.question_states_partial is False
    await api.aclose()


async def test_pass_on_posts_once_and_returns_its_receipt():
    clock = ManualClock()
    server = Server(ok(PASSED_ON))
    api = make_api(server, clock)

    outcome = await api.pass_on(
        "session-1", "inter-2", waits=InstantWaits(clock), deadline=clock.now + 9
    )

    assert outcome == CallOutcome(200, receipt=outcome.receipt)
    assert outcome.ok and outcome.receipt.status == "passed_on"
    (request,) = server.requests
    assert request.method == "POST"
    assert request.url.raw_path == (
        b"/api/v1/sessions/session-1/questions/inter-2/pass-on"
    )
    assert request.content == b""
    await api.aclose()


@pytest.mark.parametrize(
    ("response", "status", "code", "retry_after"),
    [
        (httpx.ConnectError("refused"), None, None, None),
        (coded(502, "pass_on_failed"), 502, "pass_on_failed", None),
        (coded(503, "pass_on_pending"), 503, "pass_on_pending", None),
        (coded(503, "clients_unavailable"), 503, "clients_unavailable", None),
        (coded(503, "questions_unavailable"), 503, "questions_unavailable", None),
        (coded(409, "question_busy"), 409, "question_busy", None),
        (coded(409, "question_not_held"), 409, "question_not_held", None),
        (coded(404, "question_not_found"), 404, "question_not_found", None),
        (httpx.Response(500, text="boom"), 500, None, None),
        (coded(403, "forbidden"), 403, "forbidden", None),
        (httpx.Response(413), 413, None, None),
        (coded(422, "invalid_request"), 422, "invalid_request", None),
        (
            httpx.Response(429, headers={"Retry-After": "7"}, json={}),
            429,
            None,
            7.0,
        ),
    ],
)
async def test_pass_on_and_answer_return_every_outcome_after_one_attempt(
    response, status, code, retry_after
):
    clock = ManualClock()
    for method, extra in (("pass_on", {}), ("answer", {"body": {"answer": "approve"}})):
        server = Server(response)
        api = make_api(server, clock)
        waits = InstantWaits(clock)

        outcome = await getattr(api, method)(
            "session-1", "inter-1", waits=waits, deadline=clock.now + 9, **extra
        )

        assert outcome == CallOutcome(status, code=code, retry_after=retry_after)
        assert not outcome.ok
        assert len(server.requests) == 1
        assert waits.slept == []
        await api.aclose()


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (coded(409, "session_closed"), SessionGone),
        (coded(404, "session_not_found"), SessionGone),
        (coded(401, "unauthorized"), ClientApiUnauthorized),
    ],
)
async def test_pass_on_and_answer_raise_the_session_gone_and_unauthorized_paths(
    response, error
):
    clock = ManualClock()
    for method, extra in (("pass_on", {}), ("answer", {"body": {"answer": "approve"}})):
        api = make_api(Server(response), clock)
        with pytest.raises(error):
            await getattr(api, method)(
                "session-1",
                "inter-1",
                waits=InstantWaits(clock),
                deadline=clock.now + 9,
                **extra,
            )
        await api.aclose()


async def test_answer_posts_the_body_as_given_and_returns_its_receipt():
    clock = ManualClock()
    server = Server(ok(ANSWERED))
    api = make_api(server, clock)
    body = {"items": [{"item_id": "q1", "value": "Rome"}], "by_person": True}

    outcome = await api.answer(
        "session-1",
        "inter-2",
        body=body,
        waits=InstantWaits(clock),
        deadline=clock.now + 9,
    )

    assert outcome.ok and outcome.receipt.items_answered == 1
    (request,) = server.requests
    assert (
        request.url.raw_path == b"/api/v1/sessions/session-1/questions/inter-2/answer"
    )
    assert json.loads(request.content) == body
    await api.aclose()


async def test_a_pass_on_receipt_that_does_not_validate_is_a_bad_event():
    clock = ManualClock()
    api = make_api(Server(ok({"nothing": True})), clock)
    with pytest.raises(ClientApiBadEvent):
        await api.pass_on(
            "session-1", "inter-1", waits=InstantWaits(clock), deadline=clock.now + 9
        )
    await api.aclose()


async def test_a_pass_on_past_its_deadline_sends_nothing():
    clock = ManualClock()
    server = Server(ok(PASSED_ON))
    api = make_api(server, clock)
    with pytest.raises(ClientApiUnavailable):
        await api.pass_on(
            "session-1", "inter-1", waits=InstantWaits(clock), deadline=clock.now
        )
    assert server.requests == []
    await api.aclose()


async def test_reply_retries_question_busy_5xx_and_429_with_the_same_body():
    clock = ManualClock()
    server = Server(
        coded(409, "question_busy"),
        coded(503, "reply_unavailable"),
        httpx.Response(429, headers={"Retry-After": "2"}, json={}),
        ok(REPLIED, status=202),
    )
    api = make_api(server, clock)
    waits = InstantWaits(clock)

    receipt = await api.reply(
        "session-1",
        "inter-2",
        reply_id="inv_00_0:reply",
        text="Rome, please",
        waits=waits,
        deadline=clock.now + 100,
    )

    assert receipt.reply_id == "inv_00_0:reply"
    assert waits.slept == [0.5, 1.0, 2.0]
    assert {r.url.raw_path for r in server.requests} == {
        b"/api/v1/sessions/session-1/questions/inter-2/reply"
    }
    assert len({r.content for r in server.requests}) == 1
    assert json.loads(server.requests[0].content) == {
        "reply_id": "inv_00_0:reply",
        "text": "Rome, please",
    }
    await api.aclose()


async def test_reply_question_busy_past_the_deadline_is_unavailable_with_its_status():
    clock = ManualClock()
    api = make_api(Server(coded(409, "question_busy")), clock)
    with pytest.raises(ClientApiUnavailable) as raised:
        await api.reply(
            "session-1",
            "inter-2",
            reply_id="r",
            text="t",
            waits=InstantWaits(clock),
            deadline=clock.now + 3,
        )
    assert raised.value.status == 409
    await api.aclose()


@pytest.mark.parametrize(
    "code",
    [
        "reply_limit_reached",
        "question_not_held",
        "question_not_pending",
        "questions_not_held",
        "request_conflict",
    ],
)
async def test_reply_refusals_raise_at_once_with_their_code(code):
    clock = ManualClock()
    server = Server(coded(409, code))
    api = make_api(server, clock)
    with pytest.raises(ClientApiError) as raised:
        await api.reply(
            "session-1",
            "inter-2",
            reply_id="r",
            text="t",
            waits=InstantWaits(clock),
            deadline=clock.now + 30,
        )
    assert (raised.value.status, raised.value.code) == (409, code)
    assert len(server.requests) == 1
    await api.aclose()
