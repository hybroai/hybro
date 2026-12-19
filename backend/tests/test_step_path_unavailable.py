"""Until the new step path lands, every ``/sessions`` route answers 503.

The app is the real one with its middleware. The kept middleware still
answers first: 413 over the body limits and, with a client token required,
401 without a valid one. The rooms' ``/hitl`` routes serve only the chat
orchestrator's cards; an id it does not hold is 404.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import main
from api_gateway.owner_session import get_current_user
from client import ClientService
from common.auth import ClerkUser
from main import (
    SESSION_ANSWER_MAX_BYTES,
    SESSION_FILE_MAX_BODY_BYTES,
    SESSION_MESSAGE_MAX_BYTES,
    SESSION_REPLY_MAX_BYTES,
)
from tests.conftest import FakeChatOrchestrator
from tests.fakes.client import store_with_requirement

API = "/api/v1"
HOST = "hybro.test"
UNAVAILABLE = {
    "detail": {
        "code": "step_path_unavailable",
        "message": "Steps are unavailable in this build.",
    }
}
METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"]
PATHS = [
    "/sessions",
    "/sessions/messages",
    "/sessions/sess-1",
    "/sessions/sess-1/record",
    "/sessions/sess-1/record/close",
    "/sessions/sess-1/steps",
    "/sessions/sess-1/steps/step-1/cancel",
    "/sessions/sess-1/events",
    "/sessions/sess-1/files",
    "/sessions/sess-1/questions/q-1/answer",
    "/sessions/sess-1/questions/q-1/pass-on",
    "/sessions/sess-1/questions/q-1/reply",
    "/sessions/a/b/c/d/e/f",
]
# The paths a client-token pool guards, and the method it guards.
TOKEN_PATHS = [
    "/sessions/messages",
    "/sessions/sess-1/files",
    "/sessions/sess-1/questions/q-1/pass-on",
    "/sessions/sess-1/questions/q-1/reply",
]


def make_app(*, token_required: bool = False):
    app = main.create_app()
    clients = ClientService(
        store_with_requirement(required=token_required), auth_mode="mock"
    )
    app.state.client_registry = clients
    return app, clients


def client_for(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url=f"http://{HOST}",
        headers={"Origin": f"http://{HOST}"},
    )


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("method", METHODS)
async def test_every_sessions_route_answers_503(method, path):
    app, _ = make_app()
    async with client_for(app) as client:
        response = await client.request(method, f"{API}{path}", json={"a": 1})

    assert response.status_code == 503, response.text
    assert response.json() == UNAVAILABLE


@pytest.mark.parametrize("path", ["/sessions", "/sessions/sess-1/steps"])
@pytest.mark.parametrize("method", ["HEAD", "OPTIONS"])
async def test_head_and_options_answer_503_too(method, path):
    app, _ = make_app()
    async with client_for(app) as client:
        response = await client.request(method, f"{API}{path}")

    assert response.status_code == 503, response.text
    if method == "OPTIONS":
        assert response.json() == UNAVAILABLE


async def test_the_503_needs_no_sign_in_and_reads_no_service():
    """Signed out, with no service bound on ``app.state``."""
    app, _ = make_app()
    async with client_for(app) as client:
        owner_list = await client.get(f"{API}/sessions")
        record = await client.get(f"{API}/sessions/sess-1/record")

    assert owner_list.status_code == record.status_code == 503
    assert owner_list.json() == record.json() == UNAVAILABLE


def test_the_catch_all_routes_are_not_in_the_schema():
    app, _ = make_app()
    paths = app.openapi()["paths"]

    assert not [path for path in paths if path.startswith(f"{API}/sessions")]


@pytest.mark.parametrize(
    ("path", "limit"),
    [
        ("/sessions/messages", SESSION_MESSAGE_MAX_BYTES),
        ("/sessions", SESSION_MESSAGE_MAX_BYTES),
        ("/sessions/sess-1/questions/q-1/pass-on", SESSION_MESSAGE_MAX_BYTES),
        ("/sessions/sess-1/questions/q-1/answer", SESSION_ANSWER_MAX_BYTES),
        ("/sessions/sess-1/questions/q-1/reply", SESSION_REPLY_MAX_BYTES),
        ("/sessions/sess-1/files", SESSION_FILE_MAX_BODY_BYTES),
    ],
)
async def test_the_body_limits_still_answer_413(path, limit):
    app, _ = make_app()
    async with client_for(app) as client:
        over = await client.post(
            f"{API}{path}", content=b"", headers={"Content-Length": str(limit + 1)}
        )
        within = await client.post(
            f"{API}{path}", content=b"", headers={"Content-Length": "0"}
        )

    assert over.status_code == 413
    assert within.status_code == 503


@pytest.mark.parametrize("path", TOKEN_PATHS)
async def test_a_required_token_is_still_checked_first(path):
    app, clients = make_app(token_required=True)
    created = await clients.create("CI bot")
    async with client_for(app) as client:
        tokenless = await client.post(f"{API}{path}")
        bogus = await client.post(
            f"{API}{path}", headers={"Authorization": "Bearer hybro_client_bogus"}
        )
        valid = await client.post(
            f"{API}{path}", headers={"Authorization": f"Bearer {created.token}"}
        )

    assert tokenless.status_code == bogus.status_code == 401
    assert tokenless.json()["detail"]["code"] == "client_token_required"
    assert bogus.json()["detail"]["code"] == "unknown_client_token"
    assert valid.status_code == 503
    assert valid.json() == UNAVAILABLE


# -- The rooms' HITL routes ------------------------------------------------------

ROOM = "room-1"
HELD = "card-1"


class _Port(FakeChatOrchestrator):
    def __init__(self) -> None:
        super().__init__()
        self.answers: list[str] = []
        self.cancels: list[str] = []

    async def holds_question(self, room_id, interaction_id):
        return (room_id, interaction_id) == (ROOM, HELD)

    async def answer_question(
        self, room_id, interaction_id, answers, client_request_id
    ):
        self.answers.append(interaction_id)
        return {
            "status": "accepted",
            "request_id": "chat-request",
            "interaction_id": interaction_id,
            "client_request_id": "turn-request",
        }

    async def cancel_question(
        self,
        room_id,
        interaction_id,
        expected_interaction_version,
        client_request_id,
        *,
        requested_by_user_id,
    ):
        self.cancels.append(interaction_id)
        return {
            "status": "canceled",
            "interaction_id": interaction_id,
            "interaction_version": expected_interaction_version + 1,
        }

    async def pending_questions(self, room_id):
        return [{"request_id": "chat-card", "interaction_id": HELD, "secret": "x"}]


def hitl_app():
    app, _ = make_app()
    owners = MagicMock()
    owners.get_room_owner = AsyncMock(return_value="owner")
    # No HITL manager is bound: an id the chat does not hold reaches none.
    app.state.api_gateway_deps = SimpleNamespace(room_ownership_reader=owners)
    port = _Port()
    app.state.chat_orchestrator = port
    app.dependency_overrides[get_current_user] = lambda: ClerkUser(
        user_id="owner", session_id="s", claims={}
    )
    return app, port


ANSWER = {
    "answers": [{"request_id": "q-1", "user_input": "yes"}],
    "client_request_id": "c-1",
}


def _answer(interaction_id: str) -> dict:
    return {**ANSWER, "interaction_id": interaction_id}


def _cancel(interaction_id: str) -> dict:
    return {
        "interaction_id": interaction_id,
        "expected_interaction_version": 1,
        "client_request_id": "c-1",
    }


async def test_an_answer_to_an_id_the_chat_does_not_hold_is_404():
    app, port = hitl_app()
    async with client_for(app) as client:
        response = await client.post(
            f"{API}/rooms/{ROOM}/hitl/respond-batch", json=_answer("old-card")
        )
        held = await client.post(
            f"{API}/rooms/{ROOM}/hitl/respond-batch", json=_answer(HELD)
        )

    assert response.status_code == 404, response.text
    assert response.json() == {"detail": "HITL interaction not found"}
    assert held.status_code == 200
    assert port.answers == [HELD]


async def test_a_cancel_of_an_id_the_chat_does_not_hold_is_404():
    app, port = hitl_app()
    async with client_for(app) as client:
        response = await client.post(
            f"{API}/rooms/{ROOM}/hitl/interactions/old-card/cancel",
            json=_cancel("old-card"),
        )
        held = await client.post(
            f"{API}/rooms/{ROOM}/hitl/interactions/{HELD}/cancel", json=_cancel(HELD)
        )

    assert response.status_code == 404, response.text
    assert response.json() == {"detail": "HITL interaction not found"}
    assert held.status_code == 200
    assert port.cancels == [HELD]


async def test_the_pending_list_is_the_chat_cards():
    app, _ = hitl_app()
    async with client_for(app) as client:
        response = await client.get(f"{API}/rooms/{ROOM}/hitl/pending")

    assert response.status_code == 200, response.text
    assert response.json() == {
        "requests": [{"request_id": "chat-card", "interaction_id": HELD}]
    }
