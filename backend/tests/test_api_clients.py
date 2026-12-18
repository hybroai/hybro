"""Client tokens on the Client API, the owner's /clients routes, and the
owner's own session routes.

The app is the real one with its middleware; the session facade is a fake that
records who each call acted for, so the tests show which caller a route
resolves and what it refuses before any session work.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest

from account.protocols import OWNER_USER_ID, OwnerCreate
from api_gateway.client_token import ClientCaller
from api_gateway.dependencies import get_agent_network
from api_gateway.owner_session import get_current_user
from client import ClientService
from client.models import ClientRecord
from client.protocols import NO_TOKEN, ClientIdentity, token_digest
from common.auth import ClerkUser
from main import (
    SESSION_FILE_MAX_BODY_BYTES,
    SESSION_FILE_MAX_CONCURRENT,
    SESSION_MESSAGE_MAX_CONCURRENT,
    create_app,
)
from models.session import (
    SessionClosed,
    SessionDeleted,
    SessionFile,
    SessionListResponse,
    SessionMessageResponse,
    SessionOpened,
    SessionQuestionAnswered,
    SessionStatus,
    SessionStepStatus,
)
from session.events import ClientFrame
from session.protocols import SessionOwner
from tests.fakes.account import build_service, sign_out, store_with_owner
from tests.fakes.client import MemoryClientStore, store_with_requirement

NOW = datetime(2026, 11, 20, tzinfo=UTC)
API = "/api/v1"
SEND = f"{API}/sessions/messages"
BODY = {
    "agent_id": "agent-1",
    "text": "Plan a trip",
    "client_request_id": "cr-1",
    "client_label": "Buyer agent",
}
SOURCE_ROUTES = (
    ("POST", SEND, BODY),
    ("POST", f"{API}/sessions", {"client_request_id": "open-1", "client_label": "B"}),
    ("GET", f"{API}/sessions/sess-1", None),
    ("POST", f"{API}/sessions/sess-1/close", None),
    ("DELETE", f"{API}/sessions/sess-1", None),
    ("POST", f"{API}/sessions/sess-1/questions/int-1/answer", {"answer": "approve"}),
    ("GET", f"{API}/sessions/sess-1/steps/cr-1", None),
    ("POST", f"{API}/sessions/sess-1/steps/cr-1/cancel", None),
    ("POST", f"{API}/sessions/sess-1/files", None),
    ("GET", f"{API}/sessions/sess-1/events", None),
    ("GET", f"{API}/agents/discovery", None),
    ("GET", f"{API}/agents/search?query=trip", None),
    ("GET", f"{API}/agents/groups", None),
    ("GET", f"{API}/agents/agent-1/profile", None),
)


class EndedStream:
    """A followed stream that ends at once."""

    client_id = "no_token"

    def attach(self, slot) -> None:
        self.slot = slot

    async def frames(self):
        yield ClientFrame("stream_end", {"reason": "closed"})


class RecordingFacade:
    """Records the owner and client of each call; answers with fixed payloads."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, SessionOwner, ClientIdentity | None]] = []
        self.checks: list = []

    async def send(self, request, *, owner, client, resolver):
        self.calls.append(("send", owner, client))
        return SessionMessageResponse(
            session_id="sess-1",
            client_request_id=request.client_request_id,
            step_id=request.client_request_id,
            agent_id=request.agent_id,
            status="created",
            state="working",
            message="Created.",
            created_at=NOW,
            updated_at=NOW,
        )

    async def open(self, request, *, owner, client):
        self.calls.append(("open", owner, client))
        return SessionOpened(
            session_id="sess-1",
            client_request_id=request.client_request_id,
            status="created",
            state="open",
            created_at=NOW,
            updated_at=NOW,
        )

    async def check(self, session_id, *, owner, client):
        self.calls.append(("check", owner, client))
        return SessionStatus(
            session_id=session_id, state="working", created_at=NOW, updated_at=NOW
        )

    async def close(self, session_id, *, owner, client):
        self.calls.append(("close", owner, client))
        return SessionClosed(session_id=session_id, status="closed")

    async def delete(self, session_id, *, owner, client):
        self.calls.append(("delete", owner, client))
        return SessionDeleted(session_id=session_id, status="deleted")

    async def answer(self, session_id, question_id, request, *, owner, client):
        self.calls.append(("answer", owner, client))
        return SessionQuestionAnswered(
            session_id=session_id, question_id=question_id, answer=request.answer
        )

    async def step_status(self, session_id, step_id, *, owner, client):
        self.calls.append(("step_status", owner, client))
        return SessionStepStatus(
            step_id=step_id, text="Plan a trip", state="working", sent_at=NOW
        )

    async def cancel_step(self, session_id, step_id, *, owner, client):
        self.calls.append(("cancel_step", owner, client))
        return SessionStepStatus(
            step_id=step_id, text="Plan a trip", state="working", sent_at=NOW
        )

    async def add_file(
        self, session_id, *, content, file_name, content_type, owner, client
    ):
        self.calls.append(("add_file", owner, client))
        return SessionFile(
            file_id="f" * 32,
            name=file_name,
            mime_type=content_type or "application/octet-stream",
            size_bytes=len(content),
        )

    async def follow(self, session_id, *, after, still_current, owner, client):
        self.calls.append(("follow", owner, client))
        self.checks.append(still_current)
        return EndedStream()

    async def close_for_owner(self, session_id, *, owner):
        self.calls.append(("close_for_owner", owner, None))
        return SessionClosed(session_id=session_id, status="closed")

    async def delete_for_owner(self, session_id, *, owner):
        self.calls.append(("delete_for_owner", owner, None))
        return SessionDeleted(session_id=session_id, status="deleted")

    async def list_for_owner(self, *, owner, client_ids=None):
        self.calls.append(("list", owner, None))
        return SessionListResponse()

    async def record_for_owner(self, session_id, *, owner):
        raise AssertionError("not used")

    async def steps_for_owner(self, session_id, *, owner, limit=None, since=None):
        raise AssertionError("not used")


def make_app(
    *,
    auth_mode: str = "mock",
    owner_id: str | None = OWNER_USER_ID,
    required: bool | None = None,
    store: MemoryClientStore | None = None,
):
    """The app, with the owner account under ``owner_id`` (none for ``None``).

    The switch is seeded as at startup: ``required``, or on in Clerk mode and
    off otherwise, as for an install that already has data. ``store``, when
    given, is the client store instead, with its own switch.
    """
    app = create_app()
    facade = RecordingFacade()
    if required is None:
        required = auth_mode == "clerk"
    clients = ClientService(
        store if store is not None else store_with_requirement(required=required),
        auth_mode=auth_mode,
    )
    app.state.client_registry = clients
    store = store_with_owner(owner_id) if owner_id else None
    app.state.owner_account = build_service(store=store, auth_mode=auth_mode)
    app.state.api_gateway_deps = SimpleNamespace(
        session_facade=facade,
        agent_service=object(),
        agent_group_store=object(),
        agent_matcher=object(),
        agent_exclusion_reader=object(),
    )
    app.dependency_overrides[get_current_user] = lambda: ClerkUser(
        user_id=owner_id or OWNER_USER_ID, session_id="s", claims={"name": "Ada"}
    )
    return app, facade, clients


def client_for(app, host: str = "hybro.test"):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url=f"http://{host}",
    )


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# -- Who a Client API request is --------------------------------------------


async def test_no_token_is_no_token_and_acts_for_the_owner():
    app, facade, _ = make_app()
    async with client_for(app) as client:
        response = await client.post(SEND, json=BODY)

    assert response.status_code == 200
    _, owner, identity = facade.calls[0]
    assert identity == NO_TOKEN
    assert owner.user_id == OWNER_USER_ID


async def test_a_token_names_its_client():
    app, facade, clients = make_app()
    created = await clients.create("CI bot")
    async with client_for(app) as client:
        response = await client.post(SEND, json=BODY, headers=bearer(created.token))

    assert response.status_code == 200
    _, owner, identity = facade.calls[0]
    assert (identity.client_id, identity.name, identity.has_token) == (
        created.client_id,
        "CI bot",
        True,
    )
    assert owner.user_id == OWNER_USER_ID


async def test_the_mcp_mark_is_recorded_on_the_clients_last_request():
    app, _, clients = make_app()
    api = await clients.create("CI bot")
    mcp = await clients.create("Claude Code")
    async with client_for(app) as client:
        await client.post(SEND, json=BODY, headers=bearer(api.token))
        await client.post(
            SEND, json=BODY, headers={**bearer(mcp.token), "X-Hybro-Via": "mcp"}
        )
        listed = await client.get(f"{API}/clients")

    assert listed.status_code == 200
    via = {s["name"]: s["last_used_via"] for s in listed.json()["clients"]}
    assert via == {"CI bot": "api", "Claude Code": "mcp"}


@pytest.mark.parametrize("value", ["MCP", "stdio", ""])
async def test_any_other_mark_counts_as_the_api(value):
    app, _, clients = make_app()
    created = await clients.create("CI bot")
    async with client_for(app) as client:
        await client.post(
            SEND, json=BODY, headers={**bearer(created.token), "X-Hybro-Via": value}
        )
    listed = await clients.list_clients()
    assert listed.clients[0].last_used_via == "api"


async def test_client_label_is_optional_with_a_token():
    app, facade, clients = make_app()
    created = await clients.create("CI bot")
    body = {key: value for key, value in BODY.items() if key != "client_label"}
    async with client_for(app) as client:
        response = await client.post(SEND, json=body, headers=bearer(created.token))

    assert response.status_code == 200
    assert facade.calls[0][0] == "send"


@pytest.mark.parametrize(("method", "path", "body"), SOURCE_ROUTES)
@pytest.mark.parametrize(
    "header",
    [
        "Bearer hybro_client_not-a-real-token",
        # The Panel's leftover bearer, which mock mode used to ignore.
        "Bearer mock-jwt-token",
        "Bearer ",
        "Basic dXNlcjpwYXNz",
        "hybro_client_without_scheme",
    ],
)
async def test_an_unknown_or_malformed_token_is_refused_everywhere(
    method, path, body, header
):
    app, facade, _ = make_app()
    async with client_for(app) as client:
        response = await client.request(
            method, path, json=body, headers={"Authorization": header}
        )

    assert response.status_code == 401
    detail = response.json()["detail"]
    assert detail["code"] == "unknown_client_token"
    assert "Authorization" in detail["message"]
    assert "client token" in detail["message"]
    assert response.headers["www-authenticate"] == "Bearer"
    assert facade.calls == []


@pytest.mark.parametrize("auth_mode", ["mock", "clerk"])
async def test_a_revoked_or_replaced_token_is_refused(auth_mode):
    app, facade, clients = make_app(auth_mode=auth_mode)
    revoked = await clients.create("old")
    await clients.revoke(revoked.client_id)
    rotated = await clients.create("rotated")
    await clients.rotate(rotated.client_id)
    async with client_for(app) as client:
        responses = [
            await client.post(SEND, json=BODY, headers=bearer(token))
            for token in (revoked.token, rotated.token)
        ]

    assert [r.status_code for r in responses] == [401, 401]
    assert facade.calls == []


async def test_clerk_mode_requires_a_token():
    app, facade, clients = make_app(auth_mode="clerk")
    created = await clients.create("CI bot")
    async with client_for(app) as client:
        refused = await client.post(SEND, json=BODY)
        accepted = await client.post(SEND, json=BODY, headers=bearer(created.token))

    assert refused.status_code == 401
    assert refused.json()["detail"]["code"] == "client_token_required"
    assert accepted.status_code == 200
    assert len(facade.calls) == 1


@pytest.mark.parametrize("required", [True, False])
async def test_a_revoked_token_is_refused_with_the_switch_on_and_off(required):
    app, facade, clients = make_app(required=required)
    revoked = await clients.create("old")
    await clients.revoke(revoked.client_id)
    async with client_for(app) as client:
        response = await client.post(SEND, json=BODY, headers=bearer(revoked.token))

    assert response.status_code == 401
    assert response.json()["detail"]["code"] == "unknown_client_token"
    assert facade.calls == []


async def test_with_the_switch_on_no_token_is_refused_and_a_token_passes():
    app, facade, clients = make_app(required=True)
    created = await clients.create("CI bot")
    async with client_for(app) as client:
        refused = [
            await client.request(method, path, json=body)
            for method, path, body in SOURCE_ROUTES
        ]
        accepted = await client.post(SEND, json=BODY, headers=bearer(created.token))

    assert {r.status_code for r in refused} == {401}
    assert {r.json()["detail"]["code"] for r in refused} == {"client_token_required"}
    assert refused[0].headers["www-authenticate"] == "Bearer"
    assert accepted.status_code == 200
    assert facade.calls[0][2].client_id == created.client_id


async def test_the_switch_applies_at_once_without_a_restart():
    app, facade, _ = make_app(required=False)
    async with client_for(app) as client:
        before = await client.post(SEND, json=BODY)
        turned_on = await client.put(
            f"{API}/clients/token-requirement", json={"required": True}
        )
        after = await client.post(SEND, json=BODY)

    assert before.status_code == 200
    assert turned_on.status_code == 200
    assert after.status_code == 401
    assert len(facade.calls) == 1


async def test_the_client_api_acts_for_the_owner_record():
    # An account created in Clerk mode took a listed administrator's id.
    app, facade, clients = make_app(auth_mode="clerk", owner_id="user_abc")
    created = await clients.create("CI bot")
    async with client_for(app) as client:
        await client.post(SEND, json=BODY, headers=bearer(created.token))

    assert (facade.calls[0][1].user_id, facade.calls[0][1].name) == (
        "user_abc",
        "Ada",
    )


@pytest.mark.parametrize("token", [False, True])
async def test_the_client_api_refuses_until_the_account_exists(token):
    app, facade, clients = make_app(owner_id=None)
    created = await clients.create("CI bot")
    headers = bearer(created.token) if token else {}
    async with client_for(app) as client:
        refused = await client.post(SEND, json=BODY, headers=headers)
        await app.state.owner_account.create_owner(
            OwnerCreate(
                name="Ada", email="ada@example.com", password="correct horse battery"
            )
        )
        accepted = await client.post(SEND, json=BODY, headers=headers)

    assert refused.status_code == 503
    assert refused.json()["detail"]["code"] == "no_account"
    assert "hybro" in refused.json()["detail"]["message"]
    assert accepted.status_code == 200
    assert len(facade.calls) == 1


# -- The event stream's re-check of its caller ---------------------------------

EVENTS = f"{API}/sessions/sess-1/events"


async def test_the_event_stream_re_checks_a_token_by_its_hash():
    app, facade, clients = make_app()
    created = await clients.create("CI bot")
    async with client_for(app) as client:
        response = await client.get(EVENTS, headers=bearer(created.token))

    assert response.status_code == 200
    [check] = facade.checks
    assert await check() is True
    await clients.rotate(created.client_id)
    assert await check() is False


async def test_a_token_caller_without_its_digest_is_never_current():
    from api_gateway.client_token import get_caller_check

    app, facade, clients = make_app(required=False)
    created = await clients.create("CI bot")
    identity = await clients.resolve(created.token)
    caller = ClientCaller(
        client=identity, owner=SessionOwner(user_id="owner", name="Ada")
    )

    assert await get_caller_check(caller, clients)() is False


async def test_the_event_stream_re_checks_no_token_by_the_switch():
    app, facade, clients = make_app(required=False)
    async with client_for(app) as client:
        response = await client.get(EVENTS)

    assert response.status_code == 200
    [check] = facade.checks
    assert await check() is True
    await clients.set_token_required(True)
    assert await check() is False


async def test_the_event_stream_logs_no_token(caplog):
    app, facade, clients = make_app()
    created = await clients.create("CI bot")
    async with client_for(app) as client:
        with caplog.at_level("DEBUG"):
            response = await client.get(
                EVENTS + "?after=777001",
                headers={**bearer(created.token), "Last-Event-ID": "777002"},
            )

    assert response.status_code == 200
    assert caplog.records
    for record in caplog.records:
        text = f"{record.getMessage()} {vars(record)}"
        assert created.token not in text
        assert "Bearer" not in text
        # The request log carries neither the query string nor the header.
        assert "777001" not in text
        assert "777002" not in text


# -- Requests that another website makes a browser send ------------------------


@pytest.mark.parametrize(("method", "path", "body"), SOURCE_ROUTES)
async def test_no_token_with_a_foreign_origin_is_refused(method, path, body):
    app, facade, _ = make_app()
    async with client_for(app) as client:
        response = await client.request(
            method, path, json=body, headers={"Origin": "https://evil.example"}
        )

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "cross_site_request"
    assert facade.calls == []


# As the MCP server passes a public listener's caller on: it calls the backend
# on loopback and forwards the caller's address as X-Forwarded-Host, and its
# Origin, so these checks judge the caller, not the MCP server.
MCP_CALL = {"X-Hybro-Via": "mcp"}


@pytest.mark.parametrize(("method", "path", "body"), SOURCE_ROUTES)
async def test_a_rebound_name_through_mcp_is_refused_without_a_token(
    method, path, body
):
    app, facade, _ = make_app(required=False)
    async with client_for(app, host="127.0.0.1:8000") as client:
        response = await client.request(
            method,
            path,
            json=body,
            headers={
                **MCP_CALL,
                "X-Forwarded-Host": "evil.test:3000",
                "Origin": "http://evil.test:3000",
            },
        )

    assert response.status_code == 421
    assert response.json()["detail"]["code"] == "unknown_host"
    assert "evil.test" not in response.text
    assert facade.calls == []


@pytest.mark.parametrize(
    "headers",
    [
        # Reached by IP, by the configured name, and by loopback, with or
        # without an Origin (most MCP clients send none).
        {"X-Forwarded-Host": "192.168.1.10:3000"},
        {"X-Forwarded-Host": "hybro.test", "Origin": "http://hybro.test"},
        {"X-Forwarded-Host": "localhost:3000", "Origin": "http://localhost:3000"},
    ],
)
@pytest.mark.parametrize("token", [False, True])
async def test_a_remote_mcp_client_by_a_trusted_address_passes(headers, token):
    app, facade, clients = make_app(required=False)
    created = await clients.create("Laptop")
    auth = bearer(created.token) if token else {}
    async with client_for(app, host="127.0.0.1:8000") as client:
        response = await client.post(
            SEND, json=BODY, headers={**MCP_CALL, **headers, **auth}
        )

    assert response.status_code == 200, response.text
    assert facade.calls[0][2].client_id == (
        created.client_id if token else NO_TOKEN.client_id
    )


async def test_a_web_page_by_ip_through_mcp_needs_a_token():
    # An IP cannot be rebound, but a page there is still another website.
    app, facade, clients = make_app(required=False)
    created = await clients.create("Laptop")
    page = {
        **MCP_CALL,
        "X-Forwarded-Host": "192.168.1.10:3000",
        "Origin": "http://192.168.1.99:8080",
    }
    async with client_for(app, host="127.0.0.1:8000") as client:
        refused = await client.post(SEND, json=BODY, headers=page)
        accepted = await client.post(
            SEND, json=BODY, headers={**page, **bearer(created.token)}
        )

    assert refused.status_code == 403
    assert refused.json()["detail"]["code"] == "cross_site_request"
    assert accepted.status_code == 200


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Origin": "http://hybro.test"},
        # Through Caddy or the Next dev proxy, which pass the browser's host.
        {"Origin": "http://localhost:3000", "X-Forwarded-Host": "localhost:3000"},
    ],
)
async def test_no_token_from_no_origin_or_our_own_address_passes(headers):
    app, facade, _ = make_app()
    async with client_for(app) as client:
        response = await client.post(SEND, json=BODY, headers=headers)

    assert response.status_code == 200
    assert facade.calls[0][2] == NO_TOKEN


async def test_a_file_is_added_with_a_token_and_without_one_from_no_origin():
    app, facade, clients = make_app()
    created = await clients.create("CI bot")
    upload = {"file": ("report.txt", b"hello", "text/plain")}
    async with client_for(app) as client:
        with_token = await client.post(
            f"{API}/sessions/sess-1/files", files=upload, headers=bearer(created.token)
        )
        without = await client.post(f"{API}/sessions/sess-1/files", files=upload)

    assert (with_token.status_code, without.status_code) == (200, 200)
    assert [call[0] for call in facade.calls] == ["add_file", "add_file"]
    assert facade.calls[0][2].client_id == created.client_id
    assert facade.calls[1][2] == NO_TOKEN


async def test_a_token_with_a_foreign_origin_is_accepted():
    app, facade, clients = make_app()
    created = await clients.create("Web tool")
    async with client_for(app) as client:
        response = await client.post(
            SEND,
            json=BODY,
            headers={**bearer(created.token), "Origin": "https://tool.example"},
        )

    assert response.status_code == 200
    assert facade.calls[0][2].client_id == created.client_id


# -- The owner's session routes ---------------------------------------------


async def test_the_owner_routes_act_for_the_owner_without_a_client():
    app, facade, _ = make_app()
    async with client_for(app) as client:
        listing = await client.get(f"{API}/sessions")
        closed = await client.post(f"{API}/sessions/sess-1/record/close")
        deleted = await client.delete(f"{API}/sessions/sess-1/record")
        # A leftover bearer is not read by the owner's routes in this release.
        with_bearer = await client.get(
            f"{API}/sessions", headers=bearer("mock-jwt-token")
        )

    assert listing.status_code == closed.status_code == with_bearer.status_code == 200
    assert deleted.status_code == 200
    assert closed.json() == {"session_id": "sess-1", "status": "closed"}
    assert deleted.json() == {"session_id": "sess-1", "status": "deleted"}
    assert [call[0] for call in facade.calls] == [
        "list",
        "close_for_owner",
        "delete_for_owner",
        "list",
    ]
    assert all(call[1].user_id == OWNER_USER_ID for call in facade.calls)


OWNER_SESSION_ROUTES = (
    ("GET", f"{API}/sessions"),
    ("GET", f"{API}/sessions/sess-1/record"),
    ("POST", f"{API}/sessions/sess-1/record/close"),
    ("DELETE", f"{API}/sessions/sess-1/record"),
)


@pytest.mark.parametrize(("method", "path"), OWNER_SESSION_ROUTES)
async def test_a_client_token_does_not_open_the_owner_session_routes(
    monkeypatch, method, path
):
    app, facade, clients = make_app()
    created = await clients.create("CI bot")
    sign_out(app, monkeypatch)
    async with client_for(app) as client:
        response = await client.request(method, path, headers=bearer(created.token))

    assert response.status_code == 401
    assert facade.calls == []


async def test_the_owner_sees_the_sessions_clients_opened_in_clerk_mode():
    app, facade, clients = make_app(auth_mode="clerk", owner_id="user_abc")
    created = await clients.create("CI bot")
    async with client_for(app) as client:
        await client.post(SEND, json=BODY, headers=bearer(created.token))
        listing = await client.get(f"{API}/sessions")

    assert listing.status_code == 200
    sent_for, listed_for = facade.calls[0][1], facade.calls[1][1]
    assert sent_for.user_id == listed_for.user_id == "user_abc"


async def test_the_client_close_route_needs_the_client():
    app, facade, clients = make_app()
    created = await clients.create("CI bot")
    async with client_for(app) as client:
        response = await client.post(
            f"{API}/sessions/sess-1/close", headers=bearer(created.token)
        )

    assert response.status_code == 200
    name, _, identity = facade.calls[0]
    assert name == "close" and identity.client_id == created.client_id


def test_get_agent_network_acts_for_the_caller_owner():
    deps = SimpleNamespace(
        agent_service=object(),
        agent_group_store=object(),
        agent_matcher=object(),
        agent_exclusion_reader=object(),
    )
    caller = ClientCaller(
        client=NO_TOKEN, owner=SessionOwner(user_id="user_abc", name="user_abc")
    )

    network = get_agent_network(caller, deps)

    assert network._requesting_user_id == "user_abc"


# -- The owner's /clients routes ------------------------------------------------


async def test_the_owner_creates_lists_renames_rotates_and_revokes_a_client():
    app, _, _ = make_app()
    async with client_for(app) as client:
        created = await client.post(f"{API}/clients", json={"name": "CI bot"})
        token = created.json()["token"]
        client_id = created.json()["client_id"]
        listing = await client.get(f"{API}/clients")
        renamed = await client.patch(
            f"{API}/clients/{client_id}", json={"name": "Nightly"}
        )
        rotated = await client.post(f"{API}/clients/{client_id}/rotate")
        old = await client.post(SEND, json=BODY, headers=bearer(token))
        new = await client.post(
            SEND, json=BODY, headers=bearer(rotated.json()["token"])
        )
        revoked = await client.post(f"{API}/clients/{client_id}/revoke")
        after = await client.post(
            SEND, json=BODY, headers=bearer(rotated.json()["token"])
        )
        rotate_revoked = await client.post(f"{API}/clients/{client_id}/rotate")
        missing = await client.patch(f"{API}/clients/nope", json={"name": "x"})

    assert created.status_code == 201
    assert token.startswith("hybro_client_")
    assert listing.json()["clients"][0]["client_id"] == client_id
    assert "token" not in listing.json()["clients"][0]
    assert renamed.json()["name"] == "Nightly"
    assert rotated.status_code == 200 and rotated.json()["token"] != token
    assert (old.status_code, new.status_code) == (401, 200)
    assert revoked.json()["has_token"] is False
    assert after.status_code == 401
    assert rotate_revoked.status_code == 409
    assert rotate_revoked.json()["detail"]["code"] == "client_revoked"
    assert missing.status_code == 404
    assert missing.json()["detail"]["code"] == "client_not_found"


@pytest.mark.parametrize("name", ["", "   ", "x" * 121])
async def test_a_client_needs_a_name(name):
    app, _, _ = make_app()
    async with client_for(app) as client:
        response = await client.post(f"{API}/clients", json={"name": name})
    assert response.status_code == 422


async def test_a_client_token_does_not_open_the_clients_routes(monkeypatch):
    app, _, clients = make_app()
    created = await clients.create("CI bot")
    # The owner's credential is the sign-in cookie; a client token is not one.
    sign_out(app, monkeypatch)
    async with client_for(app) as client:
        response = await client.get(f"{API}/clients", headers=bearer(created.token))
    # The owner routes take the owner's credential, never a client token.
    assert response.status_code == 401


# -- The owner's switch -----------------------------------------------------------


async def test_the_owner_reads_and_changes_the_switch():
    app, _, _ = make_app(required=False)
    async with client_for(app) as client:
        read = await client.get(f"{API}/clients/token-requirement")
        changed = await client.put(
            f"{API}/clients/token-requirement", json={"required": True}
        )
        again = await client.get(f"{API}/clients/token-requirement")

    assert read.status_code == 200
    assert read.json()["required"] is False
    assert read.json()["started_off"] is True
    assert changed.json()["required"] is True
    # How it started never changes; the one-time notice relies on it.
    assert changed.json()["started_off"] is True
    assert again.json() == changed.json()


async def test_clerk_mode_shows_the_switch_on_and_refuses_to_turn_it_off():
    app, _, clients = make_app(auth_mode="clerk", owner_id="user_abc")
    clients._store.requirement = clients._store.requirement.model_copy(
        update={"required": False}
    )
    async with client_for(app) as client:
        read = await client.get(f"{API}/clients/token-requirement")
        refused = await client.put(
            f"{API}/clients/token-requirement", json={"required": False}
        )
        discovery = await client.get(f"{API}/agents/discovery")

    assert read.json()["required"] is True
    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "token_required_by_auth_mode"
    assert discovery.status_code == 401


@pytest.mark.parametrize("body", [{}, {"required": "yes"}, {"required": True, "x": 1}])
async def test_the_switch_needs_a_boolean(body):
    app, _, _ = make_app()
    async with client_for(app) as client:
        response = await client.put(f"{API}/clients/token-requirement", json=body)
    assert response.status_code == 422


async def test_the_switch_is_the_owners_only(monkeypatch):
    app, _, clients = make_app(required=True)
    created = await clients.create("CI bot")
    sign_out(app, monkeypatch)
    async with client_for(app) as client:
        read = await client.get(
            f"{API}/clients/token-requirement", headers=bearer(created.token)
        )
        change = await client.put(
            f"{API}/clients/token-requirement",
            json={"required": False},
            headers=bearer(created.token),
        )

    assert (read.status_code, change.status_code) == (401, 401)
    assert await clients.token_required() is True


async def test_an_unseeded_switch_is_unavailable_and_requires_a_token():
    app, facade, _ = make_app()
    app.state.client_registry = ClientService(MemoryClientStore(), auth_mode="mock")
    async with client_for(app) as client:
        read = await client.get(f"{API}/clients/token-requirement")
        change = await client.put(
            f"{API}/clients/token-requirement", json={"required": False}
        )
        send = await client.post(SEND, json=BODY)

    assert (read.status_code, change.status_code) == (503, 503)
    assert read.json()["detail"]["code"] == "token_requirement_unavailable"
    assert send.status_code == 401
    assert facade.calls == []


async def test_clients_are_unavailable_without_the_registry():
    app, facade, _ = make_app()
    del app.state.client_registry
    async with client_for(app) as client:
        response = await client.post(SEND, json=BODY)
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "clients_unavailable"
    assert facade.calls == []


# -- The grant to answer permission questions ------------------------------------


def grant_url(client_id: str) -> str:
    return f"{API}/clients/{client_id}/answer-grant"


async def test_the_owner_grants_and_clears_the_right_to_answer():
    app, _, clients = make_app()
    first = await clients.create("CI bot")
    second = await clients.create("Chat app")
    async with client_for(app) as client:
        granted = await client.put(grant_url(first.client_id), json={"granted": True})
        also = await client.put(grant_url(second.client_id), json={"granted": True})
        listed = await client.get(f"{API}/clients")
        renamed = await client.patch(
            f"{API}/clients/{first.client_id}", json={"name": "Nightly"}
        )
        rotated = await client.post(f"{API}/clients/{first.client_id}/rotate")
        cleared = await client.put(grant_url(second.client_id), json={"granted": False})
        revoked = await client.post(f"{API}/clients/{first.client_id}/revoke")
        created = await client.post(f"{API}/clients", json={"name": "New"})

    assert granted.status_code == 200
    assert granted.json()["answer_grant"] is True
    assert also.json()["answer_grant"] is True
    assert {c["name"]: c["answer_grant"] for c in listed.json()["clients"]} == {
        "CI bot": True,
        "Chat app": True,
    }
    assert renamed.json()["answer_grant"] is True
    assert rotated.json()["answer_grant"] is True
    assert cleared.json()["answer_grant"] is False
    assert revoked.json()["answer_grant"] is False
    assert created.json()["answer_grant"] is False


@pytest.mark.parametrize("granted", [True, False])
async def test_the_grant_is_refused_for_no_token(granted):
    app, _, _ = make_app(required=False)
    async with client_for(app) as client:
        response = await client.put(
            grant_url(NO_TOKEN.client_id), json={"granted": granted}
        )

    assert response.status_code == 409
    assert response.json()["detail"] == {
        "code": "client_built_in",
        "message": "A built-in client, such as No token, cannot be granted "
        "anything. Create a client with a token.",
    }


async def test_the_grant_is_refused_for_a_revoked_client():
    app, _, clients = make_app()
    created = await clients.create("CI bot")
    await clients.revoke(created.client_id)
    async with client_for(app) as client:
        refused = await client.put(grant_url(created.client_id), json={"granted": True})
        cleared = await client.put(
            grant_url(created.client_id), json={"granted": False}
        )

    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "client_revoked"
    assert cleared.status_code == 200
    assert cleared.json()["answer_grant"] is False


async def test_the_grant_on_an_unknown_client_is_not_found():
    app, _, _ = make_app()
    async with client_for(app) as client:
        response = await client.put(grant_url("client_nope"), json={"granted": True})

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "client_not_found"


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"granted": "yes-please-secret"},
        {"granted": 1},
        {"granted": None},
        {"granted": True, "x": 1},
        {"name": "x"},
    ],
)
async def test_the_grant_needs_a_strict_boolean(body):
    app, _, clients = make_app()
    created = await clients.create("CI bot")
    async with client_for(app) as client:
        response = await client.put(grant_url(created.client_id), json=body)

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "invalid_request"
    assert detail["fields"] == ["granted"]
    assert "granted" in detail["message"]
    assert "yes-please-secret" not in response.text
    assert (await clients.list_clients()).clients[0].answer_grant is False


async def test_the_grant_is_the_owners_only(monkeypatch):
    app, _, clients = make_app(required=True)
    created = await clients.create("CI bot")
    sign_out(app, monkeypatch)
    async with client_for(app) as client:
        response = await client.put(
            grant_url(created.client_id),
            json={"granted": True},
            headers=bearer(created.token),
        )

    assert response.status_code == 401
    assert (await clients.list_clients()).clients[0].answer_grant is False


async def test_the_client_api_does_not_show_the_grant():
    # The grant is the owner's view only; a client's own calls are unchanged.
    app, facade, clients = make_app()
    created = await clients.create("CI bot")
    await clients.set_answer_grant(created.client_id, True)
    async with client_for(app) as client:
        response = await client.post(SEND, json=BODY, headers=bearer(created.token))

    assert response.status_code == 200
    assert "answer_grant" not in response.text
    identity = facade.calls[0][2]
    assert not hasattr(identity, "answer_grant")


# -- The token check before a request takes a concurrency slot ----------------

FILES = f"{API}/sessions/sess-1/files"
UPLOAD = {"file": ("report.txt", b"hello", "text/plain")}
MULTIPART_TYPE = "multipart/form-data; boundary=slowfixture"
MULTIPART_BODY = (
    b"--slowfixture\r\n"
    b'Content-Disposition: form-data; name="file"; filename="report.txt"\r\n'
    b"Content-Type: text/plain\r\n\r\nhello\r\n--slowfixture--\r\n"
)
JSON_TYPE = {"Content-Type": "application/json"}


@asynccontextmanager
async def slow_requests(client, path, count, *, headers, body):
    """``count`` requests whose body waits until the block ends.

    Yields once each request has either been answered or started sending its
    body; a request admitted to a pool holds its slot until then.
    """
    finish = asyncio.Event()

    def incomplete(started: asyncio.Event):
        async def chunks():
            started.set()
            await finish.wait()
            yield body

        return chunks()

    started = [asyncio.Event() for _ in range(count)]
    tasks = [
        asyncio.create_task(
            client.post(path, content=incomplete(event), headers=headers)
        )
        for event in started
    ]
    try:
        async with asyncio.timeout(5):
            for task, event in zip(tasks, started, strict=True):
                waiter = asyncio.create_task(event.wait())
                await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
                waiter.cancel()
            yield tasks
    finally:
        finish.set()
        await asyncio.gather(*tasks, return_exceptions=True)


def refusal(response) -> tuple:
    return (
        response.status_code,
        response.json(),
        response.headers.get("www-authenticate"),
    )


async def test_tokenless_adds_do_not_hold_the_add_file_pool():
    app, facade, clients = make_app(required=True)
    created = await clients.create("CI bot")
    async with client_for(app) as client:
        async with slow_requests(
            client,
            FILES,
            SESSION_FILE_MAX_CONCURRENT,
            headers={"Content-Type": MULTIPART_TYPE},
            body=MULTIPART_BODY,
        ) as slow:
            valid = await client.post(
                FILES, files=UPLOAD, headers=bearer(created.token)
            )
            assert valid.status_code == 200
            assert [call[0] for call in facade.calls] == ["add_file"]

    for task in slow:
        response = task.result()
        assert response.status_code == 401
        assert response.json()["detail"]["code"] == "client_token_required"
        assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize(
    ("required", "headers", "status", "code"),
    [
        (True, {}, 401, "client_token_required"),
        (True, bearer("hybro_client_bogus"), 401, "unknown_client_token"),
        (False, {"Origin": "https://evil.example"}, 403, "cross_site_request"),
    ],
)
async def test_refused_sends_do_not_hold_the_send_pool(required, headers, status, code):
    app, facade, clients = make_app(required=required)
    created = await clients.create("CI bot")
    async with client_for(app) as client:
        async with slow_requests(
            client,
            SEND,
            SESSION_MESSAGE_MAX_CONCURRENT,
            headers={**headers, **JSON_TYPE},
            body=json.dumps(BODY).encode(),
        ) as slow:
            valid = await client.post(SEND, json=BODY, headers=bearer(created.token))
            assert valid.status_code == 200
            assert [call[0] for call in facade.calls] == ["send"]
            # Checked twice, recorded once.
            assert len(clients._store.touched) == 1
        # The open has no pool: the route's own dependency refuses it.
        by_route = await client.post(
            f"{API}/sessions",
            json={"client_request_id": "open-1", "client_label": "B"},
            headers=headers,
        )

    assert by_route.status_code == status
    assert by_route.json()["detail"]["code"] == code
    for task in slow:
        assert refusal(task.result()) == refusal(by_route)
    assert [call[0] for call in facade.calls] == ["send"]


async def test_with_no_token_allowed_tokenless_sends_still_share_the_pool():
    app, facade, _ = make_app(required=False)
    async with client_for(app) as client:
        async with slow_requests(
            client,
            SEND,
            SESSION_MESSAGE_MAX_CONCURRENT,
            headers=JSON_TYPE,
            body=json.dumps(BODY).encode(),
        ) as slow:
            overflow = await client.post(SEND, json=BODY)
            assert overflow.status_code == 429

    assert [task.result().status_code for task in slow] == [
        200
    ] * SESSION_MESSAGE_MAX_CONCURRENT


def test_the_client_api_pools_check_the_token_and_the_push_pool_does_not():
    # Imported here: the module-level import would fail the whole file.
    from api_gateway.client_token import client_token_refusal
    from common.middleware.request_concurrency import (
        RequestConcurrencyLimitMiddleware,
    )

    pools = [
        middleware.kwargs
        for middleware in create_app().user_middleware
        if middleware.cls is RequestConcurrencyLimitMiddleware
    ]
    checked = {
        name: [
            pool.get("check")
            for pool in pools
            if name in (pool.get("path_pattern") or pool["path"])
        ]
        for name in ("sessions/messages", "pass-on", "reply", "files", "a2a/push")
    }

    assert len(pools) == 5
    assert checked == {
        "sessions/messages": [client_token_refusal],
        "pass-on": [client_token_refusal],
        "reply": [client_token_refusal],
        "files": [client_token_refusal],
        "a2a/push": [None],
    }


async def test_with_the_switch_on_the_token_refusal_comes_before_later_layers():
    app, facade, _ = make_app(required=True)
    async with client_for(app) as client:
        declared_oversize = await client.post(
            SEND, content=b"", headers={"Content-Length": "70000"}
        )
        unparsable = await client.post(SEND, content=b"{", headers=JSON_TYPE)
        with_cookie = await client.post(
            SEND,
            json=BODY,
            headers={"Cookie": "hybro_session=x", "Origin": "https://evil.example"},
        )

    for response in (declared_oversize, unparsable, with_cookie):
        assert response.status_code == 401
        assert response.json()["detail"]["code"] == "client_token_required"
    assert facade.calls == []


async def test_with_the_switch_off_a_cookie_request_reads_the_token_refusal():
    app, facade, _ = make_app(required=False)
    async with client_for(app) as client:
        response = await client.post(
            SEND,
            json=BODY,
            headers={"Cookie": "hybro_session=x", "Origin": "https://evil.example"},
        )

    assert response.status_code == 403
    assert response.json()["detail"] == {
        "code": "cross_site_request",
        "message": "A request without a client token must not come from another "
        "website.",
    }
    assert facade.calls == []


async def test_a_refusal_before_admission_logs_no_path_text_and_no_token(caplog):
    app, facade, _ = make_app(required=True)
    secret = "hybro_client_bogus-value-777003"
    free_text = "caller-free-text-401-token"
    async with client_for(app) as client:
        with caplog.at_level("DEBUG"):
            tokenless = await client.post(
                f"{API}/sessions/{free_text}/files", files=UPLOAD
            )
            bogus = await client.post(SEND, json=BODY, headers=bearer(secret))

    assert (tokenless.status_code, bogus.status_code) == (401, 401)
    completed = [
        record
        for record in caplog.records
        if record.getMessage() == "http_request_completed"
    ]
    # Answered before routing: fixed placeholder, with no caller path text.
    assert [(record.status, record.route) for record in completed] == [
        (401, "<unmatched>"),
        (401, "<unmatched>"),
    ]
    for record in caplog.records:
        combined = f"{record.getMessage()} {vars(record)}"
        assert secret not in combined
        assert free_text not in combined


async def test_404_413_and_429_with_free_text_in_the_path_log_no_caller_text(caplog):
    from common.observability.logging import StructuredFormatter

    app, _, _ = make_app(required=False)
    text_404 = "caller-free-text-404-unknown-segment"
    text_413 = "caller-free-text-413-oversized-file"
    text_429 = "caller-free-text-429-pool-full"

    async with client_for(app) as client:
        with caplog.at_level("DEBUG"):
            not_found = await client.get(f"{API}/unknown/{text_404}/resource")
            too_large = await client.post(
                f"{API}/sessions/{text_413}/files",
                content=b"",
                headers={"Content-Length": str(SESSION_FILE_MAX_BODY_BYTES + 1)},
            )
            async with slow_requests(
                client,
                FILES,
                SESSION_FILE_MAX_CONCURRENT,
                headers={"Content-Type": MULTIPART_TYPE},
                body=MULTIPART_BODY,
            ):
                pool_full = await client.post(
                    f"{API}/sessions/{text_429}/files",
                    files=UPLOAD,
                )

    assert (
        not_found.status_code,
        too_large.status_code,
        pool_full.status_code,
    ) == (404, 413, 429)

    completed = [
        record
        for record in caplog.records
        if record.getMessage() == "http_request_completed"
        and record.status in (404, 413, 429)
    ]
    assert [(record.status, record.route) for record in completed] == [
        (404, "<unmatched>"),
        (413, "<unmatched>"),
        (429, "<unmatched>"),
    ]
    for record in caplog.records:
        raw_text = f"{record.getMessage()} {vars(record)}"
        json_line = StructuredFormatter(
            output_format="json", environment="test"
        ).format(record)
        logfmt_line = StructuredFormatter(
            output_format="logfmt", environment="test"
        ).format(record)
        for sentinel in (text_404, text_413, text_429):
            assert sentinel not in raw_text
            assert sentinel not in json_line
            assert sentinel not in logfmt_line


# -- A client Hybro manages --------------------------------------------------------

MANAGED_ID = "hybro_orchestrator"
MANAGED_REFUSAL = {
    "code": "client_managed",
    "message": "This client is managed by Hybro and cannot be changed.",
}


def app_with_managed_client():
    store = store_with_requirement(required=False)
    record = ClientRecord(
        client_id=MANAGED_ID,
        name="Hybro Orchestrator Agent",
        token_hash=token_digest("hybro_client_managed"),
        token_last4="aged",
        created_at=NOW,
        updated_at=NOW,
        answer_grant=True,
        managed_by="hybro",
    )
    store.records[MANAGED_ID] = record
    app, _, clients = make_app(store=store)
    return app, clients, store, record


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("PATCH", f"{API}/clients/{MANAGED_ID}", {"name": "Mine now"}),
        ("POST", f"{API}/clients/{MANAGED_ID}/rotate", None),
        ("POST", f"{API}/clients/{MANAGED_ID}/revoke", None),
        ("PUT", grant_url(MANAGED_ID), {"granted": True}),
        ("PUT", grant_url(MANAGED_ID), {"granted": False}),
    ],
)
async def test_the_owner_cannot_change_a_managed_client(method, path, body):
    app, _, store, record = app_with_managed_client()
    async with client_for(app) as client:
        response = await client.request(method, path, json=body)
        listed = await client.get(f"{API}/clients")

    assert response.status_code == 409
    assert response.json()["detail"] == MANAGED_REFUSAL
    assert store.records[MANAGED_ID] == record
    assert store.updates == []
    [view] = listed.json()["clients"]
    assert view["managed"] is True
    assert (view["name"], view["has_token"], view["answer_grant"]) == (
        "Hybro Orchestrator Agent",
        True,
        True,
    )
    assert view["token_last4"] == "aged"


async def test_a_create_cannot_make_a_managed_client():
    app, clients, _, _ = app_with_managed_client()
    async with client_for(app) as client:
        refused = await client.post(
            f"{API}/clients", json={"name": "x", "managed_by": "hybro"}
        )
        created = await client.post(f"{API}/clients", json={"name": "CI bot"})

    assert refused.status_code == 422
    assert created.status_code == 201
    assert created.json()["managed"] is False
    listed = (await clients.list_clients()).clients
    assert {c.name: c.managed for c in listed} == {
        "Hybro Orchestrator Agent": True,
        "CI bot": False,
    }
