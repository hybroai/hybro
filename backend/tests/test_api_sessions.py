"""Session HTTP routes: request validation, error mapping, auth, and limits."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest

from api_gateway.client_token import ClientCaller, get_caller_check
from api_gateway.dependencies import get_owner_session_access, get_session_access
from api_gateway.owner_session import get_current_user
from client import ClientService
from client.protocols import NO_TOKEN
from common.auth import ClerkUser
from common.errors import AppError
from main import (
    SESSION_FILE_MAX_BODY_BYTES,
    SESSION_FILE_MAX_CONCURRENT,
    SESSION_MESSAGE_MAX_BYTES,
    SESSION_MESSAGE_MAX_CONCURRENT,
    create_app,
)
from models.session import (
    SessionAgent,
    SessionClient,
    SessionClosed,
    SessionDeleted,
    SessionFile,
    SessionHistoryEntry,
    SessionListResponse,
    SessionMessageRequest,
    SessionMessageResponse,
    SessionOpened,
    SessionOpenRequest,
    SessionOwnerRecord,
    SessionQuestionAnswer,
    SessionQuestionAnswered,
    SessionQuestionPassedOn,
    SessionQuestionState,
    SessionStatus,
    SessionStep,
    SessionStepError,
    SessionStepItem,
    SessionStepQuestion,
    SessionSteps,
    SessionStepStatus,
    SessionSummary,
)
from session.access import BoundOwnerSessionAccess, BoundSessionAccess
from session.events import ClientFrame, StreamSlot, StreamSlots
from session.protocols import OwnerSessionAccess, SessionAccess, SessionOwner
from tests.fakes.account import sign_out
from tests.fakes.client import store_with_requirement

NOW = datetime(2026, 10, 14, tzinfo=UTC)
NO_TOKEN_CLIENT = SessionClient(client_id="no_token", name="No token", has_token=False)
SEND = "/api/v1/sessions/messages"
OPEN = "/api/v1/sessions"
STEPS = "/api/v1/sessions/sess-1/steps"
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


class FakeStream:
    """A followed stream: its frames, then the end of its iterator."""

    def __init__(self, frames: list[ClientFrame]) -> None:
        self._frames = frames
        self.client_id = "no_token"
        self.slot: StreamSlot | None = None
        self.closed = False

    def attach(self, slot: StreamSlot) -> None:
        self.slot = slot

    async def frames(self) -> AsyncIterator[ClientFrame]:
        try:
            for frame in self._frames:
                yield frame
        finally:
            self.closed = True


class AccessStub:
    def __init__(self) -> None:
        self.sent: list[SessionMessageRequest] = []
        self.answered: list[tuple[str, str, str]] = []
        self.passed_on: list[tuple[str, str]] = []
        self.answer_bodies: list[SessionQuestionAnswer] = []
        self.canceled: list[tuple[str, str]] = []
        self.opened: list[SessionOpenRequest] = []
        self.deleted: list[str] = []
        self.added: list[tuple[str, bytes, str, str | None]] = []
        self.followed: list[tuple[str, int, object]] = []
        self.listed: list[list[str] | None] = []
        self.step_reads: list[tuple[str, int | None, str | None]] = []
        self.frames: list[ClientFrame] = [
            ClientFrame("stream_end", {"reason": "closed"})
        ]
        self.error: AppError | None = None
        self.step_values: dict = {}
        self.started: asyncio.Queue[str] = asyncio.Queue()
        self.release = asyncio.Event()
        self.release.set()
        # Holds adds only, so a send can run while adds are held.
        self.release_files = asyncio.Event()
        self.release_files.set()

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

    async def add_file(
        self,
        session_id: str,
        *,
        content: bytes,
        file_name: str,
        content_type: str | None,
    ) -> SessionFile:
        self.started.put_nowait(file_name)
        await self.release_files.wait()
        self._raise()
        self.added.append((session_id, content, file_name, content_type))
        return SessionFile(
            file_id="f" * 32,
            name=file_name,
            mime_type=content_type or "application/octet-stream",
            size_bytes=len(content),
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
        return self._step(step_id, **self.step_values)

    async def follow(self, session_id: str, *, after: int, still_current):
        self._raise()
        self.followed.append((session_id, after, still_current))
        return FakeStream(self.frames)

    async def pass_on(self, session_id: str, question_id: str):
        self._raise()
        self.passed_on.append((session_id, question_id))
        return SessionQuestionPassedOn(
            session_id=session_id,
            step_id="cr-1",
            question_id=question_id,
            client_request_id="cr-1",
        )

    async def reply(self, session_id: str, question_id: str, request):
        self._raise()
        raise NotImplementedError("tests/test_api_session_reply.py covers reply")

    async def cancel_step(self, session_id: str, step_id: str) -> SessionStepStatus:
        self._raise()
        self.canceled.append((session_id, step_id))
        return self._step(step_id, state="failed", reason="canceled:client_canceled")

    async def answer(
        self, session_id: str, question_id: str, request: SessionQuestionAnswer
    ) -> SessionQuestionAnswered:
        self._raise()
        self.answered.append((session_id, question_id, request.answer))
        self.answer_bodies.append(request)
        return SessionQuestionAnswered(
            session_id=session_id,
            question_id=question_id,
            answer=request.answer,
            items_answered=(len(request.items) if request.items is not None else None),
        )

    async def list_sessions(
        self, *, client_ids: list[str] | None = None
    ) -> SessionListResponse:
        self.listed.append(client_ids)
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

    async def get_steps(
        self,
        session_id: str,
        *,
        limit: int | None = None,
        since: str | None = None,
    ) -> SessionSteps:
        self._raise()
        self.step_reads.append((session_id, limit, since))
        return SessionSteps(session_id=session_id, steps=[STEP], total_steps=1)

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


def no_token_allowed():
    """A registry with the switch off: the pools' token check admits tokenless
    requests, and the overridden access stands in for the rest."""
    return ClientService(store_with_requirement(required=False), auth_mode="mock")


def make_app():
    access = AccessStub()
    app = create_app()
    app.state.client_registry = no_token_allowed()
    app.dependency_overrides[get_session_access] = lambda: access
    app.dependency_overrides[get_owner_session_access] = lambda: access
    app.dependency_overrides[get_caller_check] = lambda: _always_current
    app.dependency_overrides[get_current_user] = lambda: ClerkUser(
        user_id="owner", session_id="s", claims={}
    )
    return app, access


async def _always_current() -> bool:
    return True


def client_for(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://hybro.test",
    )


async def make_real_app(agent_questions: str = "client"):
    """The route over the real Session facade and its in-memory stores."""
    from session.access import BoundSessionAccess
    from tests.test_session_client_questions import Grants
    from tests.test_session_facade import CI, OWNER, make_harness

    harness = make_harness(grants=Grants(True))
    await harness.send(client=CI, agent_questions=agent_questions)
    access = BoundSessionAccess(
        harness.facade, owner=OWNER, client=CI, resolver=harness.resolver
    )
    app = create_app()
    app.state.client_registry = no_token_allowed()
    app.dependency_overrides[get_session_access] = lambda: access
    app.dependency_overrides[get_caller_check] = lambda: _always_current
    app.dependency_overrides[get_current_user] = lambda: ClerkUser(
        user_id="owner", session_id="s", claims={}
    )
    return app, harness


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
        # files: at most 10, no repeats, the store's id form, and only on a
        # send to an existing session.
        body(session_id="sess-1", files=[f"{n:032x}" for n in range(11)]),
        body(session_id="sess-1", files=["a" * 32, "a" * 32]),
        body(session_id="sess-1", files=["A" * 32]),
        body(session_id="sess-1", files=["a" * 31]),
        body(session_id="sess-1", files=["../" + "a" * 29]),
        body(files=["a" * 32]),
        # skill_id: 1 to 256 characters, not blank.
        body(skill_id=""),
        body(skill_id="   "),
        body(skill_id="x" * 257),
        body(skill_id=7),
        # time_limit_seconds: a JSON integer from 1 to 315360000.
        body(time_limit_seconds=0),
        body(time_limit_seconds=-1),
        body(time_limit_seconds=315_360_001),
        body(time_limit_seconds=120.5),
        body(time_limit_seconds=120.0),
        body(time_limit_seconds="120"),
        body(time_limit_seconds=True),
    ],
)
async def test_send_rejects_invalid_requests_with_422(payload):
    app, access = make_app()
    async with client_for(app) as client:
        response = await client.post(SEND, json=payload)

    assert response.status_code == 422
    assert access.sent == []


@pytest.mark.parametrize("files", [None, [], ["b" * 32, "a" * 32]])
async def test_a_send_carries_its_files_in_order(files):
    app, access = make_app()
    async with client_for(app) as client:
        response = await client.post(
            SEND, json=body(session_id="sess-1", client_label=None, files=files)
        )

    assert response.status_code == 200
    assert access.sent[0].files == files


@pytest.mark.parametrize(
    ("session_id", "skill_id"),
    [
        (None, "hotels"),
        ("sess-1", "hotels"),
        ("sess-1", " hotels "),
        ("sess-1", "x" * 256),
        ("sess-1", None),
    ],
)
async def test_a_send_carries_its_skill_as_written(session_id, skill_id):
    app, access = make_app()
    async with client_for(app) as client:
        response = await client.post(
            SEND, json=body(session_id=session_id, skill_id=skill_id)
        )

    assert response.status_code == 200
    assert access.sent[0].skill_id == skill_id


@pytest.mark.parametrize("session_id", [None, "sess-1"])
@pytest.mark.parametrize("time_limit_seconds", [1, 120, 315_360_000, None])
async def test_a_send_carries_its_time_limit(session_id, time_limit_seconds):
    app, access = make_app()
    async with client_for(app) as client:
        response = await client.post(
            SEND,
            json=body(session_id=session_id, time_limit_seconds=time_limit_seconds),
        )

    assert response.status_code == 200
    assert access.sent[0].time_limit_seconds == time_limit_seconds


async def test_a_null_time_limit_is_the_same_as_none():
    app, access = make_app()
    async with client_for(app) as client:
        response = await client.post(SEND, json={**body(), "time_limit_seconds": None})

    assert response.status_code == 200
    assert access.sent[0].time_limit_seconds is None


async def test_an_opening_send_with_no_files_is_accepted():
    app, access = make_app()
    async with client_for(app) as client:
        response = await client.post(SEND, json=body(files=[]))

    assert response.status_code == 200
    assert access.sent[0].session_id is None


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
        ("file_not_found", 404),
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
        "agent_questions",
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
        "reply_files",
        "error",
    }
    assert client_view["history"][0]["reply_files"] == []
    assert client_view["history"][0]["error"] is None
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
        owner_delete = await client.delete("/api/v1/sessions/missing/record")

    assert check.status_code == close.status_code == record.status_code == 404
    assert owner_close.status_code == owner_delete.status_code == 404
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
        "reply_files": [],
        "error": None,
    }


async def test_a_step_carries_its_reply_files_and_its_error():
    app, access = make_app()
    access.step_values = {
        "state": "failed",
        "reason": "The run could not be completed.",
        "reply_files": [
            SessionFile(
                file_id="a" * 32,
                name="chart-data.csv",
                mime_type="text/csv",
                size_bytes=12,
            )
        ],
        "error": SessionStepError(
            code="agent_failed", agent_code="quota", agent_message="No quota."
        ),
    }
    async with client_for(app) as client:
        response = await client.get("/api/v1/sessions/sess-1/steps/cr-1")

    assert response.status_code == 200
    body = response.json()
    assert body["reply_files"] == [
        {
            "file_id": "a" * 32,
            "name": "chart-data.csv",
            "mime_type": "text/csv",
            "size_bytes": 12,
        }
    ]
    assert body["error"] == {
        "code": "agent_failed",
        "message": None,
        "agent_code": "quota",
        "agent_message": "No quota.",
    }
    assert body["reason"] == "The run could not be completed."


async def test_the_step_reads_carry_the_question_states():
    app, access = make_app()
    access.step_values = {
        "question_states": [
            SessionQuestionState(
                question_id="inter-1",
                round=1,
                asked_by="system",
                status="answered",
                decision="reject",
                answered_by="owner",
                seq=7,
                at=NOW,
            ),
            SessionQuestionState(
                question_id="inter-2",
                round=0,
                asked_by="agent",
                status="passing_on",
            ),
        ],
        "question_states_partial": True,
    }
    async with client_for(app) as client:
        read = await client.get("/api/v1/sessions/sess-1/steps/cr-1")
    access.step_values = {}
    async with client_for(app) as client:
        cancel = await client.post("/api/v1/sessions/sess-1/steps/cr-1/cancel")

    assert read.status_code == 200
    body = read.json()
    assert body["question_states"] == [
        {
            "question_id": "inter-1",
            "round": 1,
            "asked_by": "system",
            "status": "answered",
            "decision": "reject",
            "answered_by": "owner",
            "seq": 7,
            "at": "2026-10-14T00:00:00Z",
        },
        {
            "question_id": "inter-2",
            "round": 0,
            "asked_by": "agent",
            "status": "passing_on",
            "seq": None,
            "at": None,
        },
    ]
    assert body["question_states_partial"] is True
    # Left out when empty and when false.
    assert "question_states" not in cancel.json()
    assert "question_states_partial" not in cancel.json()


def test_the_step_routes_document_the_question_states():
    app, _access = make_app()

    paths = app.openapi()["paths"]
    read = paths["/api/v1/sessions/{session_id}/steps/{step_id}"]["get"]
    cancel = paths["/api/v1/sessions/{session_id}/steps/{step_id}/cancel"]["post"]
    pass_on = paths["/api/v1/sessions/{session_id}/questions/{question_id}/pass-on"][
        "post"
    ]

    assert "question_states" in read["description"]
    assert "`decision`" in read["description"]
    assert "question_states" in cancel["description"]
    assert "120 seconds" in pass_on["description"]
    schema = app.openapi()["components"]["schemas"]["SessionStepStatus"]
    assert "question_states" in schema["properties"]
    assert "never carries the owner's decisions" not in schema["description"]


async def test_an_unavailable_result_read_is_503_on_the_step_reads():
    app, access = make_app()
    access.error = AppError(
        "The step results could not be read; retry shortly.",
        code="results_unavailable",
    )
    async with client_for(app) as client:
        check = await client.get("/api/v1/sessions/sess-1")
        step = await client.get("/api/v1/sessions/sess-1/steps/cr-1")
        cancel = await client.post("/api/v1/sessions/sess-1/steps/cr-1/cancel")

    assert check.status_code == step.status_code == cancel.status_code == 503
    assert step.json()["detail"]["code"] == "results_unavailable"


def test_the_step_reads_document_the_result_read_503():
    app, _access = make_app()

    paths = app.openapi()["paths"]
    for path, method in (
        ("/api/v1/sessions/{session_id}", "get"),
        ("/api/v1/sessions/{session_id}/steps/{step_id}", "get"),
        ("/api/v1/sessions/{session_id}/steps/{step_id}/cancel", "post"),
    ):
        description = paths[path][method]["responses"]["503"]["description"]
        assert "results_unavailable" in description
        assert "Clients or the owner are unavailable" in description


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
            await client.delete("/api/v1/sessions/sess-1/record"),
        ]

    assert [response.status_code for response in responses] == [401] * 5
    assert access.sent == []


def test_get_session_access_binds_client_owner_and_resolver():
    facade = object()
    deps = SimpleNamespace(
        session_facade=facade,
        agent_service=object(),
        agent_group_store=object(),
        agent_matcher=object(),
        agent_exclusion_reader=object(),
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
        "agent_questions": "owner",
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
        {"client_request_id": "open-1", "agent_questions": "both"},
    ],
)
async def test_open_rejects_invalid_requests_with_422(payload):
    app, access = make_app()
    async with client_for(app) as client:
        response = await client.post(OPEN, json=payload)

    assert response.status_code == 422
    assert access.opened == []


async def test_a_bad_opt_in_names_the_field():
    app, access = make_app()
    async with client_for(app) as client:
        response = await client.post(
            OPEN, json={"client_request_id": "open-1", "agent_questions": "both"}
        )

    assert response.status_code == 422
    [error] = response.json()["detail"]
    assert error["loc"] == ["body", "agent_questions"]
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


async def test_the_owner_list_takes_repeated_client_ids():
    app, access = make_app()
    async with client_for(app) as client:
        filtered = await client.get(
            OPEN,
            params=[("client_id", "client_" + "a" * 24), ("client_id", "no_token")],
        )
        unfiltered = await client.get(OPEN)
        allowed = await client.get(OPEN, params={"client_id": "a.b:c-d_" + "x" * 120})

    assert filtered.status_code == unfiltered.status_code == 200
    assert allowed.status_code == 200
    assert access.listed == [
        ["client_" + "a" * 24, "no_token"],
        None,
        ["a.b:c-d_" + "x" * 120],
    ]
    assert set(filtered.json()) == {"sessions", "has_more"}
    assert filtered.json()["has_more"] is False


@pytest.mark.parametrize(
    "params",
    [
        [("client_id", f"client_{n}") for n in range(101)],
        [("client_id", "")],
        [("client_id", "client/../x")],
        [("client_id", "x" * 129)],
        [("client_id", "no_token"), ("client_id", "a b")],
    ],
    ids=["101 values", "empty", "slash", "129 characters", "space"],
)
async def test_a_bad_client_id_is_a_coded_422_without_the_input(params):
    app, access = make_app()
    async with client_for(app) as client:
        response = await client.get(OPEN, params=params)

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "invalid_request"
    assert detail["fields"] == ["client_id"]
    assert "client/" not in response.text and "a b" not in response.text
    assert "client_100" not in response.text
    assert access.listed == []


def test_the_owner_list_documents_the_client_filter():
    app, _access = make_app()

    openapi = app.openapi()
    route = openapi["paths"]["/api/v1/sessions"]["get"]
    [parameter] = route["parameters"]
    schema = parameter["schema"]["anyOf"][0]

    assert parameter["name"] == "client_id"
    assert parameter["in"] == "query"
    assert parameter["required"] is False
    assert schema["type"] == "array"
    assert schema["maxItems"] == 100
    assert schema["items"]["pattern"] == "^[A-Za-z0-9._:-]{1,128}$"
    assert route["responses"]["422"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/SessionInvalidRequest"
    }
    assert "no_token" in route["description"]
    assert "has_more" in route["description"]
    listing = openapi["components"]["schemas"]["SessionListResponse"]
    assert listing["properties"]["has_more"]["default"] is False


async def test_the_owner_steps_take_limit_or_since():
    app, access = make_app()
    async with client_for(app) as client:
        newest = await client.get(STEPS, params={"limit": 1})
        most = await client.get(STEPS, params={"limit": 200})
        since = await client.get(STEPS, params={"since": "cr/1"})
        every = await client.get(STEPS)

    assert [r.status_code for r in (newest, most, since, every)] == [200] * 4
    assert access.step_reads == [
        ("sess-1", 1, None),
        ("sess-1", 200, None),
        ("sess-1", None, "cr/1"),
        ("sess-1", None, None),
    ]
    assert set(every.json()) == {"session_id", "steps", "total_steps"}
    assert every.json()["total_steps"] == 1


@pytest.mark.parametrize(
    ("params", "fields"),
    [
        ({"limit": 0}, ["limit"]),
        ({"limit": 201}, ["limit"]),
        ({"limit": "many"}, ["limit"]),
        ({"since": ""}, ["since"]),
        ({"since": "s" * 257}, ["since"]),
        ({"limit": 5, "since": "cr-1"}, ["limit", "since"]),
    ],
    ids=["0", "201", "not an integer", "empty since", "long since", "both"],
)
async def test_a_bad_steps_query_is_a_coded_422_without_the_input(params, fields):
    app, access = make_app()
    async with client_for(app) as client:
        response = await client.get(STEPS, params=params)

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "invalid_request"
    assert detail["fields"] == fields
    assert "many" not in response.text and "sss" not in response.text
    assert "cr-1" not in response.text
    assert access.step_reads == []


async def test_a_long_session_id_on_the_steps_route_is_a_coded_422():
    app, access = make_app()
    async with client_for(app) as client:
        response = await client.get(f"/api/v1/sessions/{'x' * 257}/steps")

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_request"
    assert response.json()["detail"]["fields"] == ["session_id"]
    assert "xxx" not in response.text
    assert access.step_reads == []


async def test_a_since_that_is_no_step_is_step_not_found():
    app, access = make_app()
    access.error = AppError("Step not found", code="step_not_found")
    async with client_for(app) as client:
        response = await client.get(STEPS, params={"since": "cr-9"})

    assert response.status_code == 404
    assert response.json()["detail"] == {
        "code": "step_not_found",
        "message": "Step not found",
        "session_id": "sess-1",
        "step_id": "cr-9",
    }


async def test_a_since_on_a_session_not_found_names_no_step():
    app, access = make_app()
    access.error = AppError("Session not found", code="session_not_found")
    async with client_for(app) as client:
        response = await client.get(STEPS, params={"since": "cr-9"})

    assert response.status_code == 404
    assert response.json()["detail"] == {
        "code": "session_not_found",
        "message": "Session not found",
        "session_id": "sess-1",
    }


def test_the_owner_steps_document_limit_since_and_total_steps():
    app, _access = make_app()

    openapi = app.openapi()
    route = openapi["paths"]["/api/v1/sessions/{session_id}/steps"]["get"]
    parameters = {parameter["name"]: parameter for parameter in route["parameters"]}
    limit = parameters["limit"]["schema"]["anyOf"][0]
    since = parameters["since"]["schema"]["anyOf"][0]

    assert parameters["limit"]["in"] == parameters["since"]["in"] == "query"
    assert parameters["limit"]["required"] is parameters["since"]["required"] is False
    assert (limit["type"], limit["minimum"], limit["maximum"]) == ("integer", 1, 200)
    assert (since["minLength"], since["maxLength"]) == (1, 256)
    assert route["responses"]["422"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/SessionInvalidRequest"
    }
    assert route["responses"]["404"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/SessionErrorResponse"
    }
    for word in ("limit", "since", "total_steps", "step_not_found"):
        assert word in route["description"]
    steps = openapi["components"]["schemas"]["SessionSteps"]
    assert steps["properties"]["total_steps"]["default"] == 0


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
    assert SESSION_MESSAGE_MAX_CONCURRENT == 16
    app, access = make_app()
    async with client_for(app) as client:
        access.release.clear()
        tasks = [
            asyncio.create_task(client.post(SEND, json=body(client_request_id=str(i))))
            for i in range(16)
        ]
        try:
            async with asyncio.timeout(5):
                entered = {await access.started.get() for _ in tasks}
                assert entered == {str(i) for i in range(16)}
                overflow = await client.post(SEND, json=body(client_request_id="x"))
            assert overflow.status_code == 429
            assert overflow.headers["retry-after"] == "1"
            assert overflow.json() == {"detail": "Too many concurrent requests"}
            # Reads are not admission-limited.
            check = await client.get("/api/v1/sessions/sess-1")
            assert check.status_code == 200
        finally:
            access.release.set()
            await asyncio.gather(*tasks, return_exceptions=True)
        assert [task.result().status_code for task in tasks] == [200] * 16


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


async def test_the_owner_deletes_a_session():
    app, access = make_app()
    async with client_for(app) as client:
        response = await client.delete("/api/v1/sessions/sess-1/record")

    assert response.status_code == 200
    assert response.json() == {"session_id": "sess-1", "status": "deleted"}
    assert access.deleted == ["sess-1"]


@pytest.mark.parametrize(
    ("code", "status"),
    [("session_not_found", 404), ("session_delete_incomplete", 503)],
)
async def test_owner_delete_errors_map_to_their_status(code, status):
    app, access = make_app()
    access.error = AppError("refused", code=code)
    async with client_for(app) as client:
        response = await client.delete("/api/v1/sessions/sess-1/record")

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


# -- The event stream -------------------------------------------------------------

EVENTS = "/api/v1/sessions/sess-1/events"
STEP_EVENT = {
    "session_id": "sess-1",
    "step_id": "cr-1",
    "client_request_id": "cr-1",
    "state": "working",
    "reason": None,
    "at": "2026-10-14T00:00:00Z",
}


async def test_the_event_stream_sends_sse_frames():
    app, access = make_app()
    access.frames = [
        ClientFrame("step_state", STEP_EVENT, 3),
        ClientFrame(None),
        ClientFrame("session_closed", {"session_id": "sess-1"}),
        ClientFrame("stream_end", {"reason": "closed"}),
    ]
    async with client_for(app) as client:
        response = await client.get(EVENTS)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache, no-transform"
    assert response.headers["x-accel-buffering"] == "no"
    assert response.text == (
        "retry: 3000\n\n"
        "id: 3\nevent: step_state\ndata: " + json.dumps(STEP_EVENT) + "\n\n"
        ": keep-alive\n\n"
        'event: session_closed\ndata: {"session_id": "sess-1"}\n\n'
        'event: stream_end\ndata: {"reason": "closed"}\n\n'
    )
    [(session_id, after, check)] = access.followed
    assert (session_id, after, check) == ("sess-1", 0, _always_current)
    assert app.state.session_event_slots.open_streams == 0


@pytest.mark.parametrize(
    ("query", "headers", "expected"),
    [
        ("?after=7", {}, 7),
        ("", {"Last-Event-ID": "9"}, 9),
        # The SSE reconnect keeps the first URL and adds the header.
        ("?after=7", {"Last-Event-ID": "9"}, 9),
        (f"?after={2**63 - 1}", {}, 2**63 - 1),
        ("", {"Last-Event-ID": str(2**63 - 1)}, 2**63 - 1),
        ("?after=4", {"Last-Event-ID": ""}, 4),
    ],
)
async def test_the_cursor_comes_from_after_or_last_event_id(query, headers, expected):
    app, access = make_app()
    async with client_for(app) as client:
        response = await client.get(EVENTS + query, headers=headers)

    assert response.status_code == 200
    assert access.followed[0][1] == expected


@pytest.mark.parametrize(
    ("query", "headers", "field"),
    [
        ("?after=-1", {}, "after"),
        (f"?after={2**63}", {}, "after"),
        ("?after=SECRETabc", {}, "after"),
        ("", {"Last-Event-ID": "-1"}, "Last-Event-ID"),
        ("", {"Last-Event-ID": str(2**63)}, "Last-Event-ID"),
        ("", {"Last-Event-ID": "SECRETabc"}, "Last-Event-ID"),
        # Past int()'s 4300-digit limit: still a 422, not a 500.
        ("", {"Last-Event-ID": "9" * 5000}, "Last-Event-ID"),
        ("", {"Last-Event-ID": " 3"}, "Last-Event-ID"),
        # A bad header is refused even with a good query.
        ("?after=1", {"Last-Event-ID": "SECRET"}, "Last-Event-ID"),
    ],
)
async def test_a_bad_cursor_is_422_naming_the_field_without_echoing_it(
    query, headers, field
):
    app, access = make_app()
    async with client_for(app) as client:
        response = await client.get(EVENTS + query, headers=headers)

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "invalid_request"
    assert detail["fields"] == [field]
    assert "SECRET" not in response.text and str(2**63) not in response.text
    assert access.followed == []


@pytest.mark.parametrize(
    ("code", "status"),
    [("session_not_found", 404), ("cursor_ahead", 409)],
)
async def test_the_event_stream_maps_session_errors(code, status):
    app, access = make_app()
    access.error = AppError("refused", code=code)
    async with client_for(app) as client:
        response = await client.get(EVENTS + "?after=5")

    assert response.status_code == status
    assert response.json()["detail"] == {
        "code": code,
        "message": "refused",
        "session_id": "sess-1",
    }
    assert app.state.session_event_slots.open_streams == 0


async def test_a_full_instance_refuses_a_stream_with_429(caplog):
    app, access = make_app()
    app.state.session_event_slots = StreamSlots(per_session=4, per_instance=1)
    held = app.state.session_event_slots.acquire("sess-other")
    async with client_for(app) as client:
        with caplog.at_level("WARNING"):
            refused = await client.get(EVENTS)
        assert held is not None
        held.release()
        admitted = await client.get(EVENTS)

    assert refused.status_code == 429
    assert refused.headers["retry-after"] == "5"
    assert refused.json()["detail"]["code"] == "stream_limit"
    assert admitted.status_code == 200
    [log] = [
        r for r in caplog.records if r.getMessage() == "session_events_stream_refused"
    ]
    assert (log.reason, log.client_id) == ("stream_limit", "no_token")


def test_the_stream_limits_are_four_per_session_and_256_per_instance():
    from main import SESSION_EVENTS_MAX_PER_SESSION, SESSION_EVENTS_MAX_STREAMS

    assert (SESSION_EVENTS_MAX_PER_SESSION, SESSION_EVENTS_MAX_STREAMS) == (4, 256)
    slots = create_app().state.session_event_slots
    assert (slots.per_session, slots.per_instance) == (4, 256)


async def test_a_stream_holds_its_slot_until_it_ends():
    app, access = make_app()
    seen: list[int] = []

    class Watching(FakeStream):
        async def frames(self):
            seen.append(app.state.session_event_slots.open_streams)
            async for frame in super().frames():
                yield frame

    async def follow(session_id, *, after, still_current):
        stream = Watching([ClientFrame("stream_end", {"reason": "closed"})])
        access.followed.append((session_id, after, still_current))
        access.last_stream = stream
        return stream

    access.follow = follow
    async with client_for(app) as client:
        response = await client.get(EVENTS)

    assert response.status_code == 200
    assert seen == [1]
    assert access.last_stream.slot is not None
    assert access.last_stream.slot.released
    assert app.state.session_event_slots.open_streams == 0


@pytest.mark.parametrize("spec_version", ["2.3", "2.4"])
async def test_a_disconnect_releases_the_slot_and_closes_the_stream(spec_version):
    from starlette.requests import ClientDisconnect

    from api_gateway.routes.session_routes import SessionEventsResponse

    slots = StreamSlots(per_session=4, per_instance=4)
    slot = slots.acquire("sess-1")
    assert slot is not None
    closed = asyncio.Event()

    async def endless():
        try:
            while True:
                yield ClientFrame(None)
                await asyncio.sleep(0)
        finally:
            closed.set()

    stream = FakeStream([])
    stream.frames = endless
    response = SessionEventsResponse(stream, slot)
    sent: list[dict] = []
    disconnected = asyncio.Event()

    async def receive():
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if disconnected.is_set():
            # ASGI 2.4: the server reports a gone client on the write.
            raise OSError("gone")
        sent.append(message)
        if len(sent) >= 3:
            disconnected.set()

    scope = {"type": "http", "asgi": {"spec_version": spec_version}}
    async with asyncio.timeout(5):
        try:
            await response(scope, receive, send)
        except ClientDisconnect:
            pass

    assert slot.released
    assert slots.open_streams == 0
    assert closed.is_set()


async def test_without_the_slots_the_stream_is_unavailable():
    app, access = make_app()
    del app.state.session_event_slots
    async with client_for(app) as client:
        response = await client.get(EVENTS)

    assert response.status_code == 503
    assert access.followed == []


async def test_the_route_streams_a_real_sessions_log():
    from tests.test_session_event_stream import opened, run
    from tests.test_session_facade import CLIENT, OWNER, STARTED, settled

    h = await opened()
    await run(h, STARTED)
    await run(h, settled("completed"))
    await h.facade.close("sess-1", owner=OWNER, client=CLIENT)
    app, _ = make_app()
    app.dependency_overrides[get_session_access] = lambda: BoundSessionAccess(
        h.facade, owner=OWNER, client=CLIENT, resolver=None
    )
    async with client_for(app) as client:
        response = await client.get(EVENTS, headers={"Last-Event-ID": "1"})

    assert response.status_code == 200
    blocks = response.text.split("\n\n")
    assert blocks[0] == "retry: 3000"
    assert blocks[1].startswith("id: 2\nevent: step_state\ndata: ")
    assert json.loads(blocks[1].split("data: ", 1)[1])["state"] == "completed"
    assert blocks[2].startswith("event: session_closed\ndata: ")
    assert blocks[3] == 'event: stream_end\ndata: {"reason": "closed"}'
    assert blocks[4:] == [""]
    assert app.state.session_event_slots.open_streams == 0


async def test_the_route_refuses_another_clients_session_and_a_cursor_ahead():
    from tests.test_session_event_stream import opened, run
    from tests.test_session_facade import CI, CLIENT, OWNER, STARTED

    h = await opened()
    await run(h, STARTED)
    app, _ = make_app()
    caller = {"client": CI}
    app.dependency_overrides[get_session_access] = lambda: BoundSessionAccess(
        h.facade, owner=OWNER, client=caller["client"], resolver=None
    )
    async with client_for(app) as client:
        other = await client.get(EVENTS)
        caller["client"] = CLIENT
        ahead = await client.get(EVENTS, headers={"Last-Event-ID": str(2**63 - 1)})

    assert other.status_code == 404
    assert other.json()["detail"]["code"] == "session_not_found"
    assert ahead.status_code == 409
    assert ahead.json()["detail"]["code"] == "cursor_ahead"
    assert app.state.session_event_slots.open_streams == 0


# -- Pass on ------------------------------------------------------------------


async def test_pass_on_returns_the_receipt():
    app, access = make_app()
    async with client_for(app) as client:
        response = await client.post(
            "/api/v1/sessions/sess-1/questions/inter-1/pass-on"
        )

    assert response.status_code == 200
    assert response.json() == {
        "session_id": "sess-1",
        "step_id": "cr-1",
        "question_id": "inter-1",
        "client_request_id": "cr-1",
        "status": "passed_on",
    }
    assert access.passed_on == [("sess-1", "inter-1")]


@pytest.mark.parametrize(
    ("code", "status"),
    [
        ("question_not_found", 404),
        ("questions_not_held", 409),
        ("question_not_held", 409),
        ("question_not_pending", 409),
        ("question_busy", 409),
        ("pass_on_pending", 503),
        ("pass_on_unavailable", 503),
        ("clients_unavailable", 503),
        ("pass_on_failed", 502),
    ],
)
async def test_pass_on_maps_session_errors(code, status):
    app, access = make_app()
    access.error = AppError("refused", code=code)
    async with client_for(app) as client:
        response = await client.post(
            "/api/v1/sessions/sess-1/questions/inter-1/pass-on"
        )

    assert response.status_code == status
    assert response.json()["detail"] == {
        "code": code,
        "message": "refused",
        "session_id": "sess-1",
        "question_id": "inter-1",
    }


async def test_pass_on_body_limit_is_64_kib():
    from main import SESSION_MESSAGE_MAX_BYTES

    app, access = make_app()
    async with client_for(app) as client:
        response = await client.post(
            "/api/v1/sessions/sess-1/questions/inter-1/pass-on",
            content=b"x" * (SESSION_MESSAGE_MAX_BYTES + 1),
            headers={"Content-Type": "application/json"},
        )

    assert response.status_code == 413
    assert access.passed_on == []


async def test_answer_body_limit_is_32_mib():
    from main import SESSION_ANSWER_MAX_BYTES

    assert SESSION_ANSWER_MAX_BYTES == 32 * 1024 * 1024


async def test_answer_accepts_the_person_mark():
    app, access = make_app()
    async with client_for(app) as client:
        response = await client.post(
            "/api/v1/sessions/sess-1/questions/inter-1/answer",
            json={"answer": "approve", "by_person": True},
        )

    assert response.status_code == 200
    assert access.answer_bodies[0].by_person is True


async def test_a_second_pass_on_while_the_first_is_running_reads_busy():
    import asyncio

    class BusyAccess(AccessStub):
        def __init__(self) -> None:
            super().__init__()
            self.first_started = asyncio.Event()
            self.release = asyncio.Event()
            self.calls = 0

        async def pass_on(self, session_id: str, question_id: str):
            self.calls += 1
            if self.calls == 1:
                self.first_started.set()
                await self.release.wait()
            else:
                raise AppError("executing", code="question_busy")
            return SessionQuestionPassedOn(
                session_id=session_id,
                step_id="cr-1",
                question_id=question_id,
                client_request_id="cr-1",
            )

    app, _access = make_app()
    access = BusyAccess()
    app.dependency_overrides[get_session_access] = lambda: access
    async with client_for(app) as client:
        first = asyncio.create_task(
            client.post("/api/v1/sessions/sess-1/questions/inter-1/pass-on")
        )
        await access.first_started.wait()
        second = await client.post("/api/v1/sessions/sess-1/questions/inter-1/pass-on")
        access.release.set()
        first_response = await first

    assert first_response.status_code == 200
    assert second.status_code == 409
    assert second.json()["detail"]["code"] == "question_busy"


async def test_a_pass_on_store_outage_maps_to_503():
    app, access = make_app()
    access.error = AppError("store down", code="pass_on_unavailable")
    async with client_for(app) as client:
        response = await client.post(
            "/api/v1/sessions/sess-1/questions/inter-1/pass-on"
        )

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "pass_on_unavailable"


async def test_pass_on_pending_maps_to_503():
    app, access = make_app()
    access.error = AppError("still publishing", code="pass_on_pending")
    async with client_for(app) as client:
        response = await client.post(
            "/api/v1/sessions/sess-1/questions/inter-1/pass-on"
        )

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "pass_on_pending"


def test_the_pass_on_503_documents_the_client_store():
    app, _access = make_app()

    description = app.openapi()["paths"][
        "/api/v1/sessions/{session_id}/questions/{question_id}/pass-on"
    ]["post"]["responses"]["503"]["description"]

    assert "client store" in description


class HeldAccess(AccessStub):
    """Holds each pass-on until ``release_pass_ons`` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.held: asyncio.Queue[str] = asyncio.Queue()
        self.release_pass_ons = asyncio.Event()

    async def pass_on(self, session_id: str, question_id: str):
        self.held.put_nowait(question_id)
        await self.release_pass_ons.wait()
        return await super().pass_on(session_id, question_id)


async def test_pass_ons_are_limited_to_sixteen_at_once():
    app, _access = make_app()
    access = HeldAccess()
    app.dependency_overrides[get_session_access] = lambda: access
    async with client_for(app) as client:
        tasks = [
            asyncio.create_task(
                client.post(f"/api/v1/sessions/sess-1/questions/q-{i}/pass-on")
            )
            for i in range(16)
        ]
        try:
            async with asyncio.timeout(5):
                entered = {await access.held.get() for _ in tasks}
                assert entered == {f"q-{i}" for i in range(16)}
                overflow = await client.post(
                    "/api/v1/sessions/sess-1/questions/q-x/pass-on"
                )
            assert overflow.status_code == 429
            assert overflow.headers["retry-after"] == "1"
            assert overflow.json() == {"detail": "Too many concurrent requests"}
        finally:
            access.release_pass_ons.set()
            await asyncio.gather(*tasks, return_exceptions=True)
        assert [task.result().status_code for task in tasks] == [200] * 16


async def test_a_pass_on_without_a_valid_token_is_refused_not_429():
    app, _access = make_app()
    clients = ClientService(store_with_requirement(required=True), auth_mode="mock")
    app.state.client_registry = clients
    created = await clients.create("CI bot")
    access = HeldAccess()
    app.dependency_overrides[get_session_access] = lambda: access
    token = {"Authorization": f"Bearer {created.token}"}
    async with client_for(app) as client:
        tasks = [
            asyncio.create_task(
                client.post(
                    f"/api/v1/sessions/sess-1/questions/q-{i}/pass-on", headers=token
                )
            )
            for i in range(16)
        ]
        try:
            async with asyncio.timeout(5):
                entered = {await access.held.get() for _ in tasks}
                assert entered == {f"q-{i}" for i in range(16)}
                tokenless = await client.post(
                    "/api/v1/sessions/sess-1/questions/q-x/pass-on"
                )
                bogus = await client.post(
                    "/api/v1/sessions/sess-1/questions/q-x/pass-on",
                    headers={"Authorization": "Bearer hybro_client_bogus"},
                )
            assert tokenless.status_code == bogus.status_code == 401
            assert tokenless.json()["detail"]["code"] == "client_token_required"
            assert bogus.json()["detail"]["code"] == "unknown_client_token"
        finally:
            access.release_pass_ons.set()
            await asyncio.gather(*tasks, return_exceptions=True)
        assert [task.result().status_code for task in tasks] == [200] * 16


def test_the_pass_on_route_documents_its_limits():
    app, _access = make_app()

    responses = app.openapi()["paths"][
        "/api/v1/sessions/{session_id}/questions/{question_id}/pass-on"
    ]["post"]["responses"]

    assert {"413", "429"} <= set(responses)
    assert "Retry-After" in responses["429"]["description"]


# -- Adding a file --------------------------------------------------------------

FILES = "/api/v1/sessions/sess-1/files"


async def test_add_a_file_returns_it():
    app, access = make_app()
    async with client_for(app) as client:
        response = await client.post(
            FILES, files={"file": ("report.pdf", b"%PDF-1.7", "application/pdf")}
        )

    assert response.status_code == 200
    assert response.json() == {
        "file_id": "f" * 32,
        "name": "report.pdf",
        "mime_type": "application/pdf",
        "size_bytes": 8,
    }
    assert access.added == [("sess-1", b"%PDF-1.7", "report.pdf", "application/pdf")]


async def test_a_file_without_a_part_is_422():
    app, access = make_app()
    async with client_for(app) as client:
        response = await client.post(FILES, files={"other": ("a.txt", b"x")})

    assert response.status_code == 422
    assert access.added == []


async def test_a_file_over_5_mib_in_a_body_under_6_mib_is_file_too_large():
    app, access = make_app()
    content = b"x" * (5 * 1024 * 1024 + 1)
    async with client_for(app) as client:
        response = await client.post(
            FILES, files={"file": ("big.bin", content, "application/octet-stream")}
        )

    assert response.status_code == 413
    assert response.json()["detail"] == {
        "code": "file_too_large",
        "message": "The file is larger than 5 MiB.",
        "session_id": "sess-1",
    }
    assert access.added == []
    assert access.started.empty()


async def test_a_file_of_5_mib_is_accepted():
    app, access = make_app()
    content = b"x" * (5 * 1024 * 1024)
    async with client_for(app) as client:
        response = await client.post(
            FILES, files={"file": ("big.bin", content, "application/octet-stream")}
        )

    assert response.status_code == 200
    assert access.added[0][1] == content


async def test_a_body_over_6_mib_is_the_body_limit():
    assert SESSION_FILE_MAX_BODY_BYTES == 6 * 1024 * 1024
    app, access = make_app()
    async with client_for(app) as client:
        declared = await client.post(
            FILES,
            content=b"",
            headers={"Content-Length": str(SESSION_FILE_MAX_BODY_BYTES + 1)},
        )
        streamed = await client.post(
            FILES,
            files={"file": ("big.bin", b"x" * (SESSION_FILE_MAX_BODY_BYTES + 1))},
        )

    assert declared.status_code == streamed.status_code == 413
    assert streamed.json() == {"detail": "Payload too large"}
    assert access.started.empty()


async def test_adding_files_is_limited_to_four_at_once():
    assert SESSION_FILE_MAX_CONCURRENT == 4
    app, access = make_app()
    async with client_for(app) as client:
        access.release_files.clear()
        tasks = [
            asyncio.create_task(
                client.post(FILES, files={"file": (f"{i}.txt", b"x", "text/plain")})
            )
            for i in range(4)
        ]
        try:
            async with asyncio.timeout(5):
                entered = {await access.started.get() for _ in tasks}
                assert entered == {"0.txt", "1.txt", "2.txt", "3.txt"}
                overflow = await client.post(
                    "/api/v1/sessions/sess-2/files",
                    files={"file": ("x.txt", b"x", "text/plain")},
                )
            assert overflow.status_code == 429
            assert overflow.headers["retry-after"] == "1"
            # Sends have their own pool.
            sent = await client.post(SEND, json=body(client_request_id="s"))
            assert sent.status_code == 200
        finally:
            access.release_files.set()
            await asyncio.gather(*tasks, return_exceptions=True)
        assert [task.result().status_code for task in tasks] == [200] * 4


@pytest.mark.parametrize(
    ("code", "status"),
    [
        ("session_not_found", 404),
        ("session_closed", 409),
        ("file_too_large", 413),
        ("file_store_unavailable", 503),
    ],
)
async def test_add_a_file_maps_session_errors(code, status):
    app, access = make_app()
    access.error = AppError("refused", code=code)
    async with client_for(app) as client:
        response = await client.post(
            FILES, files={"file": ("a.txt", b"x", "text/plain")}
        )

    assert response.status_code == status
    assert response.json()["detail"] == {
        "code": code,
        "message": "refused",
        "session_id": "sess-1",
    }


def test_the_add_route_documents_its_limits_and_failures():
    app, _access = make_app()

    responses = app.openapi()["paths"]["/api/v1/sessions/{session_id}/files"]["post"][
        "responses"
    ]

    assert {"200", "401", "403", "404", "409", "413", "422", "429", "503"} <= set(
        responses
    )
    assert "file_too_large" in responses["413"]["description"]
    assert "Payload too large" in responses["413"]["description"]
    assert "file_store_unavailable" in responses["503"]["description"]
    assert "Clients or the owner" in responses["503"]["description"]
