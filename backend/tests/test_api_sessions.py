"""Session HTTP routes: request validation, error mapping, auth, and limits."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest

from api_gateway.client_token import ClientCaller
from api_gateway.dependencies import get_owner_session_access, get_session_access
from api_gateway.owner_session import get_current_user
from client.protocols import NO_TOKEN
from common.auth import ClerkUser
from common.errors import AppError
from main import SESSION_MESSAGE_MAX_BYTES, SESSION_MESSAGE_MAX_CONCURRENT, create_app
from models.session import (
    SessionAgent,
    SessionClient,
    SessionClosed,
    SessionDeleted,
    SessionHistoryEntry,
    SessionListResponse,
    SessionMessageRequest,
    SessionMessageResponse,
    SessionOpened,
    SessionOpenRequest,
    SessionOwnerRecord,
    SessionQuestionAnswer,
    SessionQuestionAnswered,
    SessionStatus,
    SessionStep,
    SessionStepItem,
    SessionStepQuestion,
    SessionSteps,
    SessionStepStatus,
    SessionSummary,
)
from session.access import BoundOwnerSessionAccess, BoundSessionAccess
from session.protocols import OwnerSessionAccess, SessionAccess, SessionOwner
from tests.fakes.account import sign_out

NOW = datetime(2026, 10, 14, tzinfo=UTC)
NO_TOKEN_CLIENT = SessionClient(client_id="no_token", name="No token", has_token=False)
SEND = "/api/v1/sessions/messages"
OPEN = "/api/v1/sessions"
STEP = SessionStep(
    step_id="cr-1",
    client_id="no_token",
    prompt="Plan a trip",
    agent_id="agent-1",
    agent_name="Travel",
    skill="Trips",
    state="completed",
    result="Day 1: Lyon",
    sent_at=NOW,
    started_at=NOW,
    finished_at=NOW,
    duration_ms=1200,
    questions=[
        SessionStepQuestion(
            question_id="int-1",
            asked_by="system",
            prompt_type="approval",
            asked_at=NOW,
            items=[SessionStepItem(text="Allow Travel to book?")],
            outcome="answered",
            resolved_at=NOW,
            answers=[SessionStepItem(text="Approve")],
        )
    ],
)


class AccessStub:
    def __init__(self) -> None:
        self.sent: list[SessionMessageRequest] = []
        self.answered: list[tuple[str, str, str]] = []
        self.canceled: list[tuple[str, str]] = []
        self.opened: list[SessionOpenRequest] = []
        self.deleted: list[str] = []
        self.error: AppError | None = None
        self.started: asyncio.Queue[str] = asyncio.Queue()
        self.release = asyncio.Event()
        self.release.set()

    def _raise(self) -> None:
        if self.error is not None:
            raise self.error

    async def send(self, request: SessionMessageRequest) -> SessionMessageResponse:
        self.started.put_nowait(request.client_request_id)
        await self.release.wait()
        self._raise()
        self.sent.append(request)
        return SessionMessageResponse(
            session_id="sess-1",
            client_request_id=request.client_request_id,
            step_id=request.client_request_id,
            agent_id=request.agent_id,
            status="created",
            state="working",
            message="Created. Use session_id to query this session.",
            created_at=NOW,
            updated_at=NOW,
        )

    async def open(self, request: SessionOpenRequest) -> SessionOpened:
        self.started.put_nowait(request.client_request_id)
        self._raise()
        self.opened.append(request)
        return SessionOpened(
            session_id="sess-1",
            client_request_id=request.client_request_id,
            status="created",
            state="open",
            created_at=NOW,
            updated_at=NOW,
        )

    def _status(self, session_id: str) -> SessionStatus:
        return SessionStatus(
            session_id=session_id,
            state="waiting_on_owner",
            agents=[SessionAgent(agent_id="agent-1", name="Travel")],
            created_at=NOW,
            updated_at=NOW,
            history=[
                SessionHistoryEntry(
                    client_request_id="cr-0",
                    step_id="cr-0",
                    text="Plan a trip",
                    sent_at=NOW,
                    agent_id="agent-1",
                    agent_name="Travel",
                    state="completed",
                    reply="Earlier answer",
                    replied_at=NOW,
                ),
                SessionHistoryEntry(
                    client_request_id="cr-1",
                    step_id="cr-1",
                    text="Make it longer",
                    sent_at=NOW,
                    agent_id="agent-1",
                    agent_name="Travel",
                    state="waiting_on_owner",
                ),
            ],
        )

    async def check(self, session_id: str) -> SessionStatus:
        self._raise()
        return self._status(session_id)

    async def close(self, session_id: str) -> SessionClosed:
        self._raise()
        return SessionClosed(session_id=session_id, status="closed")

    async def delete(self, session_id: str) -> SessionDeleted:
        self._raise()
        self.deleted.append(session_id)
        return SessionDeleted(session_id=session_id, status="deleted")

    def _step(self, step_id: str, **values) -> SessionStepStatus:
        data = {
            "step_id": step_id,
            "text": "Plan a trip",
            "agent_id": "agent-1",
            "agent_name": "Travel",
            "state": "working",
            "sent_at": NOW,
        }
        data.update(values)
        return SessionStepStatus(**data)

    async def step(self, session_id: str, step_id: str) -> SessionStepStatus:
        self._raise()
        return self._step(step_id)

    async def follow(self, session_id: str, *, after: int, still_current):
        self._raise()
        raise NotImplementedError

    async def cancel_step(self, session_id: str, step_id: str) -> SessionStepStatus:
        self._raise()
        self.canceled.append((session_id, step_id))
        return self._step(step_id, state="failed", reason="canceled:client_canceled")

    async def answer(
        self, session_id: str, question_id: str, request: SessionQuestionAnswer
    ) -> SessionQuestionAnswered:
        self._raise()
        self.answered.append((session_id, question_id, request.answer))
        return SessionQuestionAnswered(
            session_id=session_id, question_id=question_id, answer=request.answer
        )

    async def list_sessions(self) -> SessionListResponse:
        return SessionListResponse(
            sessions=[
                SessionSummary(
                    session_id="sess-1",
                    client=NO_TOKEN_CLIENT,
                    client_label="Buyer agent",
                    state="waiting_on_owner",
                    conversation_id="conv-1",
                    opened_at=NOW,
                    last_activity_at=NOW,
                )
            ]
        )

    async def get_steps(self, session_id: str) -> SessionSteps:
        self._raise()
        return SessionSteps(session_id=session_id, steps=[STEP])

    async def get_record(self, session_id: str) -> SessionOwnerRecord:
        self._raise()
        return SessionOwnerRecord(
            session_id=session_id,
            client=NO_TOKEN_CLIENT,
            client_label="Buyer agent",
            state="waiting_on_owner",
            paused_agent_id="agent-1",
            agents=[SessionAgent(agent_id="agent-1", name="Travel")],
            status="open",
            conversation_id="conv-1",
            opened_at=NOW,
            last_activity_at=NOW,
        )


def body(**overrides) -> dict:
    data = {
        "agent_id": "agent-1",
        "text": "Plan a trip",
        "client_request_id": "cr-1",
        "client_label": "Buyer agent",
    }
    data.update(overrides)
    return {key: value for key, value in data.items() if value is not None}


def make_app():
    access = AccessStub()
    app = create_app()
    app.dependency_overrides[get_session_access] = lambda: access
    app.dependency_overrides[get_owner_session_access] = lambda: access
    app.dependency_overrides[get_current_user] = lambda: ClerkUser(
        user_id="owner", session_id="s", claims={}
    )
    return app, access


def client_for(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://hybro.test",
    )


def test_stub_satisfies_both_session_surfaces():
    assert isinstance(AccessStub(), SessionAccess)
    assert isinstance(AccessStub(), OwnerSessionAccess)


async def test_send_returns_a_receipt():
    app, access = make_app()
    async with client_for(app) as client:
        response = await client.post(SEND, json=body())

    assert response.status_code == 200
    assert response.json() == {
        "session_id": "sess-1",
        "client_request_id": "cr-1",
        "step_id": "cr-1",
        "agent_id": "agent-1",
        "status": "created",
        "state": "working",
        "message": "Created. Use session_id to query this session.",
        "created_at": "2026-10-14T00:00:00Z",
        "updated_at": "2026-10-14T00:00:00Z",
    }
    assert access.sent[0].agent_id == "agent-1"


@pytest.mark.parametrize(
    "payload",
    [
        body(client_request_id=None),
        body(client_request_id="x" * 129),
        body(text="x" * 10_001),
        body(text="   "),
        body(data={"a": 1}),
        body(files=[]),
    ],
)
async def test_send_rejects_invalid_requests_with_422(payload):
    app, access = make_app()
    async with client_for(app) as client:
        response = await client.post(SEND, json=payload)

    assert response.status_code == 422
    assert access.sent == []


async def test_follow_up_send_needs_no_client_label():
    app, access = make_app()
    async with client_for(app) as client:
        response = await client.post(
            SEND, json=body(session_id="sess-1", client_label=None)
        )

    assert response.status_code == 200
    assert access.sent[0].session_id == "sess-1"


@pytest.mark.parametrize(
    ("code", "status"),
    [
        ("invalid_request", 422),
        ("session_not_found", 404),
        ("agent_not_found", 404),
        ("subnet_not_found", 404),
        ("not_found", 404),
        ("forbidden", 403),
        ("session_closed", 409),
        ("request_conflict", 409),
        ("agent_unavailable", 409),
        ("request_rejected", 400),
        ("execution_error", 500),
    ],
)
async def test_send_maps_session_errors(code, status):
    app, access = make_app()
    access.error = AppError("refused", code=code)
    async with client_for(app) as client:
        response = await client.post(SEND, json=body())

    assert response.status_code == status
    assert response.json()["detail"] == {
        "code": code,
        "message": "refused",
        "client_request_id": "cr-1",
    }


async def test_check_close_list_and_record():
    app, _ = make_app()
    async with client_for(app) as client:
        check = await client.get("/api/v1/sessions/sess-1")
        record = await client.get("/api/v1/sessions/sess-1/record")
        listing = await client.get("/api/v1/sessions")
        close = await client.post("/api/v1/sessions/sess-1/close")
        owner_close = await client.post("/api/v1/sessions/sess-1/record/close")

    assert check.status_code == 200
    client_view = check.json()
    assert client_view["state"] == "waiting_on_owner"
    assert set(client_view) == {
        "session_id",
        "state",
        "reason",
        "agents",
        "created_at",
        "updated_at",
        "history",
    }
    assert set(client_view["history"][0]) == {
        "client_request_id",
        "step_id",
        "text",
        "sent_at",
        "agent_id",
        "agent_name",
        "state",
        "reason",
        "reply",
        "replied_at",
    }
    assert record.json()["conversation_id"] == "conv-1"
    assert listing.json()["sessions"][0]["conversation_id"] == "conv-1"
    assert close.json() == {"session_id": "sess-1", "status": "closed"}
    assert owner_close.json() == {"session_id": "sess-1", "status": "closed"}
    assert listing.json()["sessions"][0]["client"] == {
        "client_id": "no_token",
        "name": "No token",
        "has_token": False,
    }


async def test_opening_without_a_label_reaches_the_session_check():
    # Whether client_label is needed depends on the token, so the route passes
    # it on and the session decides.
    app, access = make_app()
    async with client_for(app) as client:
        response = await client.post(SEND, json=body(client_label=None))
    assert response.status_code == 200
    assert access.sent[0].client_label is None


async def test_unknown_session_is_404_on_read_routes():
    app, access = make_app()
    access.error = AppError("Session not found", code="session_not_found")
    async with client_for(app) as client:
        check = await client.get("/api/v1/sessions/missing")
        close = await client.post("/api/v1/sessions/missing/close")
        record = await client.get("/api/v1/sessions/missing/record")
        owner_close = await client.post("/api/v1/sessions/missing/record/close")

    assert check.status_code == close.status_code == record.status_code == 404
    assert owner_close.status_code == 404
    assert check.json()["detail"]["session_id"] == "missing"


async def test_a_client_reads_one_step():
    app, _access = make_app()
    async with client_for(app) as client:
        response = await client.get("/api/v1/sessions/sess-1/steps/cr-1")

    assert response.status_code == 200
    assert response.json() == {
        "step_id": "cr-1",
        "text": "Plan a trip",
        "agent_id": "agent-1",
        "agent_name": "Travel",
        "state": "working",
        "reason": None,
        "reply": None,
        "sent_at": "2026-10-14T00:00:00Z",
        "replied_at": None,
    }


async def test_a_client_cancels_one_step():
    app, access = make_app()
    async with client_for(app) as client:
        response = await client.post("/api/v1/sessions/sess-1/steps/cr-1/cancel")

    assert response.status_code == 200
    assert response.json()["state"] == "failed"
    assert response.json()["reason"] == "canceled:client_canceled"
    assert access.canceled == [("sess-1", "cr-1")]


@pytest.mark.parametrize(
    ("code", "status"),
    [
        ("session_not_found", 404),
        ("step_not_found", 404),
        ("execution_error", 500),
    ],
)
async def test_step_routes_map_session_errors(code, status):
    app, access = make_app()
    access.error = AppError("refused", code=code)
    async with client_for(app) as client:
        read = await client.get("/api/v1/sessions/sess-1/steps/cr-9")
        cancel = await client.post("/api/v1/sessions/sess-1/steps/cr-9/cancel")

    for response in (read, cancel):
        assert response.status_code == status
        assert response.json()["detail"] == {
            "code": code,
            "message": "refused",
            "session_id": "sess-1",
            "step_id": "cr-9",
        }


async def test_a_step_whose_id_holds_a_slash_is_read_and_canceled():
    app, access = make_app()
    async with client_for(app) as client:
        read = await client.get("/api/v1/sessions/sess-1/steps/cr%2F1")
        cancel = await client.post("/api/v1/sessions/sess-1/steps/cr%2F1/cancel")

    assert read.status_code == 200
    assert read.json()["step_id"] == "cr/1"
    assert cancel.status_code == 200
    assert access.canceled == [("sess-1", "cr/1")]


async def test_owner_reads_the_session_steps():
    app, _access = make_app()
    async with client_for(app) as client:
        response = await client.get("/api/v1/sessions/sess-1/steps")

    assert response.status_code == 200
    [step] = response.json()["steps"]
    assert response.json()["session_id"] == "sess-1"
    assert step["step_id"] == "cr-1"
    assert step["chosen_by"] == "named"
    assert step["duration_ms"] == 1200
    assert step["questions"][0]["outcome"] == "answered"
    assert step["questions"][0]["answers"] == [{"label": None, "text": "Approve"}]


async def test_steps_of_an_unknown_session_are_not_found():
    app, access = make_app()
    access.error = AppError("Session not found", code="session_not_found")
    async with client_for(app) as client:
        response = await client.get("/api/v1/sessions/missing/steps")

    assert response.status_code == 404
    assert response.json()["detail"] == {
        "code": "session_not_found",
        "message": "Session not found",
        "session_id": "missing",
    }


async def test_anonymous_owner_requests_fail_with_401(monkeypatch):
    app, access = make_app()
    app.dependency_overrides.pop(get_owner_session_access)
    sign_out(app, monkeypatch)
    async with client_for(app) as client:
        responses = [
            await client.get("/api/v1/sessions"),
            await client.get("/api/v1/sessions/sess-1/record"),
            await client.get("/api/v1/sessions/sess-1/steps"),
            await client.post("/api/v1/sessions/sess-1/record/close"),
        ]

    assert [response.status_code for response in responses] == [401] * 4
    assert access.sent == []


def test_get_session_access_binds_client_owner_and_resolver():
    facade = object()
    deps = SimpleNamespace(
        session_facade=facade,
        agent_service=object(),
        agent_group_store=object(),
        agent_matcher=object(),
    )
    caller = ClientCaller(
        client=NO_TOKEN, owner=SessionOwner(user_id="owner-1", name="estate")
    )

    access = get_session_access(caller, deps)

    assert isinstance(access, BoundSessionAccess)
    assert access._owner.user_id == "owner-1"
    assert access._client == NO_TOKEN
    assert access._resolver._requesting_user_id == "owner-1"


def test_get_owner_session_access_binds_the_signed_in_owner():
    deps = SimpleNamespace(session_facade=object())
    owner = SessionOwner(user_id="owner-1", name="Ada")

    access = get_owner_session_access(owner, deps)

    assert isinstance(access, BoundOwnerSessionAccess)
    assert access._owner == owner


# -- Open ---------------------------------------------------------------------


async def test_open_returns_the_opened_session():
    app, access = make_app()
    async with client_for(app) as client:
        response = await client.post(
            OPEN,
            json={
                "client_request_id": "open-1",
                "client_label": "Buyer agent",
                "title": "Trip",
            },
        )

    assert response.status_code == 200, response.text
    assert response.json() == {
        "session_id": "sess-1",
        "client_request_id": "open-1",
        "status": "created",
        "state": "open",
        "created_at": "2026-10-14T00:00:00Z",
        "updated_at": "2026-10-14T00:00:00Z",
    }
    assert access.opened == [
        SessionOpenRequest(
            client_request_id="open-1", client_label="Buyer agent", title="Trip"
        )
    ]


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"client_request_id": ""},
        {"client_request_id": "x" * 129},
        {"client_request_id": "open-1", "agent_id": "agent-1"},
        {"client_request_id": "open-1", "title": "x" * 10_001},
        {"client_request_id": "open-1", "client_label": "x" * 121},
    ],
)
async def test_open_rejects_invalid_requests_with_422(payload):
    app, access = make_app()
    async with client_for(app) as client:
        response = await client.post(OPEN, json=payload)

    assert response.status_code == 422
    assert access.opened == []


@pytest.mark.parametrize(
    ("code", "status"),
    [
        ("invalid_request", 422),
        ("session_not_found", 404),
        ("clients_unavailable", 503),
    ],
)
async def test_open_maps_session_errors(code, status):
    app, access = make_app()
    access.error = AppError("refused", code=code)
    async with client_for(app) as client:
        response = await client.post(OPEN, json={"client_request_id": "open-1"})

    assert response.status_code == status
    assert response.json()["detail"] == {
        "code": code,
        "message": "refused",
        "client_request_id": "open-1",
    }


async def test_the_owner_list_stays_a_get_on_the_same_path():
    app, _access = make_app()
    async with client_for(app) as client:
        listed = await client.get(OPEN)

    assert listed.status_code == 200
    assert listed.json()["sessions"][0]["session_id"] == "sess-1"


# -- Request limits -----------------------------------------------------------


def sized_body(size: int) -> bytes:
    empty = json.dumps(body(text="")).encode()
    return json.dumps(body(text="x" * (size - len(empty)))).encode()


async def test_session_body_limit_is_64_kib():
    assert SESSION_MESSAGE_MAX_BYTES == 64 * 1024
    app, access = make_app()
    async with client_for(app) as client:
        response = await client.post(
            SEND,
            content=b"",
            headers={"Content-Length": str(SESSION_MESSAGE_MAX_BYTES + 1)},
        )
        streamed = await client.post(
            SEND,
            content=sized_body(SESSION_MESSAGE_MAX_BYTES + 1),
            headers={"Content-Type": "application/json"},
        )

    assert response.status_code == streamed.status_code == 413
    assert access.started.empty()


async def test_open_body_limit_is_64_kib():
    app, access = make_app()
    empty = json.dumps({"client_request_id": "open-1", "title": ""}).encode()
    size = SESSION_MESSAGE_MAX_BYTES + 1
    oversized = json.dumps(
        {"client_request_id": "open-1", "title": "x" * (size - len(empty))}
    ).encode()
    async with client_for(app) as client:
        declared = await client.post(
            OPEN, content=b"", headers={"Content-Length": str(size)}
        )
        streamed = await client.post(
            OPEN, content=oversized, headers={"Content-Type": "application/json"}
        )

    assert declared.status_code == streamed.status_code == 413
    assert access.started.empty()


async def test_session_send_concurrency_is_bounded():
    assert SESSION_MESSAGE_MAX_CONCURRENT == 4
    app, access = make_app()
    async with client_for(app) as client:
        access.release.clear()
        tasks = [
            asyncio.create_task(client.post(SEND, json=body(client_request_id=str(i))))
            for i in range(4)
        ]
        try:
            async with asyncio.timeout(5):
                entered = {await access.started.get() for _ in tasks}
                assert entered == {"0", "1", "2", "3"}
                overflow = await client.post(SEND, json=body(client_request_id="x"))
            assert overflow.status_code == 429
            # Reads are not admission-limited.
            check = await client.get("/api/v1/sessions/sess-1")
            assert check.status_code == 200
        finally:
            access.release.set()
            await asyncio.gather(*tasks, return_exceptions=True)
        assert [task.result().status_code for task in tasks] == [200] * 4


async def test_a_client_deletes_its_session():
    app, access = make_app()
    async with client_for(app) as client:
        response = await client.delete("/api/v1/sessions/sess-1")

    assert response.status_code == 200
    assert response.json() == {"session_id": "sess-1", "status": "deleted"}
    assert access.deleted == ["sess-1"]


@pytest.mark.parametrize(
    ("code", "status"),
    [("session_not_found", 404), ("session_delete_incomplete", 503)],
)
async def test_delete_errors_map_to_their_status(code, status):
    app, access = make_app()
    access.error = AppError("refused", code=code)
    async with client_for(app) as client:
        response = await client.delete("/api/v1/sessions/sess-1")

    assert response.status_code == status
    assert response.json()["detail"] == {
        "code": code,
        "message": "refused",
        "session_id": "sess-1",
    }


async def test_deleting_the_messages_path_is_a_delete_of_that_id():
    app, access = make_app()
    async with client_for(app) as client:
        response = await client.delete("/api/v1/sessions/messages")

    assert response.status_code == 200
    assert access.deleted == ["messages"]
