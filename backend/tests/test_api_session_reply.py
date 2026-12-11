"""The reply route: its receipt, its quiet 422, its limits and its codes
(plan 4.2, test 1)."""

from __future__ import annotations

import asyncio
import json

import pytest

from api_gateway.dependencies import get_session_access
from client.service import ClientService
from common.errors import AppError
from models.session import SessionQuestionReplied, SessionQuestionReply
from tests.test_api_sessions import (
    AccessStub,
    client_for,
    make_app,
    store_with_requirement,
)

pytestmark = pytest.mark.asyncio

REPLY = "/api/v1/sessions/sess-1/questions/inter-1/reply"
SECRET = "do-not-echo-482113"


class ReplyAccess(AccessStub):
    def __init__(self) -> None:
        super().__init__()
        self.replies: list[tuple[str, str, SessionQuestionReply]] = []
        self.held: asyncio.Queue[str] = asyncio.Queue()
        self.release_replies = asyncio.Event()
        self.release_replies.set()

    async def reply(
        self, session_id: str, question_id: str, request: SessionQuestionReply
    ) -> SessionQuestionReplied:
        self.held.put_nowait(question_id)
        await self.release_replies.wait()
        self._raise()
        self.replies.append((session_id, question_id, request))
        return SessionQuestionReplied(
            session_id=session_id,
            step_id="cr-1",
            question_id=question_id,
            reply_id=request.reply_id,
            client_request_id="cr-1",
        )


def _app():
    app, _stub = make_app()
    access = ReplyAccess()
    app.dependency_overrides[get_session_access] = lambda: access
    return app, access


async def test_a_reply_returns_202_and_the_receipt():
    app, access = _app()
    async with client_for(app) as client:
        response = await client.post(
            REPLY, json={"reply_id": "r-1", "text": "Paris, if it is cheaper."}
        )

    assert response.status_code == 202
    assert response.json() == {
        "session_id": "sess-1",
        "step_id": "cr-1",
        "question_id": "inter-1",
        "reply_id": "r-1",
        "client_request_id": "cr-1",
        "status": "replied",
    }
    [(_session, _question, body)] = access.replies
    assert body.text == "Paris, if it is cheaper."


@pytest.mark.parametrize(
    ("payload", "field"),
    [
        ({"text": SECRET}, "reply_id"),
        ({"reply_id": "r-1", "text": "   "}, "text"),
        ({"reply_id": "r-1", "text": SECRET + "x" * 10_000}, "text"),
        ({"reply_id": "r-1", "text": 7}, "text"),
        ({"reply_id": "r-1", "text": SECRET, SECRET: "x"}, "body"),
        ({"reply_id": "", "text": SECRET}, "reply_id"),
    ],
    ids=["no-reply-id", "blank", "too-long", "not-text", "extra-field", "empty-id"],
)
async def test_an_invalid_body_names_the_field_and_never_echoes_it(payload, field):
    app, access = _app()
    async with client_for(app) as client:
        response = await client.post(REPLY, json=payload)

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "invalid_request"
    assert detail["fields"] == [field]
    assert SECRET not in response.text
    assert access.replies == []


async def test_a_body_that_is_not_json_names_the_body():
    app, _access = _app()
    async with client_for(app) as client:
        response = await client.post(
            REPLY,
            content=b"{" + SECRET.encode(),
            headers={"Content-Type": "application/json"},
        )

    assert response.status_code == 422
    assert response.json()["detail"]["fields"] == ["body"]
    assert SECRET not in response.text


async def test_the_body_limit_is_128_kib():
    from main import SESSION_REPLY_MAX_BYTES

    assert SESSION_REPLY_MAX_BYTES == 128 * 1024
    app, access = _app()
    async with client_for(app) as client:
        response = await client.post(
            REPLY,
            content=json.dumps(
                {"reply_id": "r-1", "text": "x" * (SESSION_REPLY_MAX_BYTES + 1)}
            ).encode(),
            headers={"Content-Type": "application/json"},
        )

    assert response.status_code == 413
    assert access.replies == []


@pytest.mark.parametrize(
    ("code", "status"),
    [
        ("session_not_found", 404),
        ("question_not_found", 404),
        ("session_closed", 409),
        ("questions_not_held", 409),
        ("question_not_held", 409),
        ("request_conflict", 409),
        ("question_busy", 409),
        ("question_not_pending", 409),
        ("reply_limit_reached", 409),
        ("answer_not_granted", 403),
        ("clients_unavailable", 503),
        ("reply_unavailable", 503),
    ],
)
async def test_each_session_error_maps_to_its_status(code, status):
    app, access = _app()
    access.error = AppError("refused", code=code)
    async with client_for(app) as client:
        response = await client.post(REPLY, json={"reply_id": "r-1", "text": "Hi"})

    assert response.status_code == status
    assert response.json()["detail"] == {
        "code": code,
        "message": "refused",
        "session_id": "sess-1",
        "question_id": "inter-1",
    }


async def test_replies_are_limited_to_sixteen_at_once():
    app, access = _app()
    access.release_replies.clear()
    async with client_for(app) as client:
        tasks = [
            asyncio.create_task(
                client.post(
                    f"/api/v1/sessions/sess-1/questions/q-{i}/reply",
                    json={"reply_id": f"r-{i}", "text": "Hi"},
                )
            )
            for i in range(16)
        ]
        try:
            async with asyncio.timeout(5):
                entered = {await access.held.get() for _ in tasks}
                assert entered == {f"q-{i}" for i in range(16)}
                overflow = await client.post(
                    "/api/v1/sessions/sess-1/questions/q-x/reply",
                    json={"reply_id": "r-x", "text": "Hi"},
                )
            assert overflow.status_code == 429
        finally:
            access.release_replies.set()
            await asyncio.gather(*tasks, return_exceptions=True)
        assert [task.result().status_code for task in tasks] == [202] * 16


async def test_a_reply_without_a_valid_token_is_refused_before_the_pool():
    app, _stub = make_app()
    clients = ClientService(store_with_requirement(required=True), auth_mode="mock")
    app.state.client_registry = clients
    created = await clients.create("CI bot")
    access = ReplyAccess()
    access.release_replies.clear()
    app.dependency_overrides[get_session_access] = lambda: access
    token = {"Authorization": f"Bearer {created.token}"}
    async with client_for(app) as client:
        tasks = [
            asyncio.create_task(
                client.post(
                    f"/api/v1/sessions/sess-1/questions/q-{i}/reply",
                    json={"reply_id": f"r-{i}", "text": "Hi"},
                    headers=token,
                )
            )
            for i in range(16)
        ]
        try:
            async with asyncio.timeout(5):
                {await access.held.get() for _ in tasks}
                tokenless = await client.post(
                    "/api/v1/sessions/sess-1/questions/q-x/reply",
                    json={"reply_id": "r-x", "text": "Hi"},
                )
            assert tokenless.status_code == 401
        finally:
            access.release_replies.set()
            await asyncio.gather(*tasks, return_exceptions=True)


async def test_the_route_documents_its_receipt_and_codes():
    app, _access = _app()

    operation = app.openapi()["paths"][
        "/api/v1/sessions/{session_id}/questions/{question_id}/reply"
    ]["post"]

    responses = operation["responses"]
    assert "202" in responses
    assert "reply_limit_reached" in responses["409"]["description"]
    assert "reply_unavailable" in responses["503"]["description"]
    assert "at most once" in " ".join(operation["description"].split())
