"""Session functional tests against the live stack and the bundled Travel Planner.

A client opens a session through ``POST /sessions/messages``; the agent asks
the owner through a typed interaction; the owner answers (or rejects) through
the existing HITL routes on the session's conversation; ``GET /sessions/{id}``
reports the outcome. Chat history excludes the session container and chat
write routes refuse it, while chat read routes still serve it.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid

import httpx
import pytest

pytestmark = [pytest.mark.functional]

TERMINAL = {"completed", "rejected", "failed", "closed"}


async def _send(client: httpx.AsyncClient, agent_id: str, **values) -> dict:
    body = {
        "agent_id": agent_id,
        "text": "Generate a travel plan",
        "client_request_id": str(uuid.uuid4()),
        "client_label": "Functional client",
        **values,
    }
    response = await client.post("/sessions/messages", json=body)
    assert response.status_code == 200, response.text
    return response.json()


async def _conversation_id(client: httpx.AsyncClient, session_id: str) -> str:
    response = await client.get(f"/sessions/{session_id}/record")
    assert response.status_code == 200, response.text
    conversation_id = response.json()["conversation_id"]
    assert conversation_id
    return conversation_id


async def _pending(client: httpx.AsyncClient, conversation_id: str) -> list[dict]:
    response = await client.get(f"/rooms/{conversation_id}/hitl/pending")
    assert response.status_code == 200, response.text
    return response.json().get("requests", [])


async def _wait_for_state(
    client: httpx.AsyncClient,
    session_id: str,
    states: set[str],
    *,
    timeout: float = 90.0,
) -> dict:
    deadline = time.monotonic() + timeout
    status: dict = {}
    while time.monotonic() < deadline:
        response = await client.get(f"/sessions/{session_id}")
        assert response.status_code == 200, response.text
        status = response.json()
        if status["state"] in states:
            return status
        await asyncio.sleep(1.0)
    raise AssertionError(f"session did not reach {states}: {status}")


async def _wait_for_pending(
    client: httpx.AsyncClient, conversation_id: str
) -> list[dict]:
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        pending = await _pending(client, conversation_id)
        if pending:
            return pending
        await asyncio.sleep(0.5)
    raise AssertionError("no pending approval appeared")


@pytest.mark.asyncio
async def test_session_owner_answers_and_client_reads_completed(
    functional_client: httpx.AsyncClient,
    travel_planner_agent_id: str,
):
    client = functional_client
    first = await _send(client, travel_planner_agent_id)
    assert first["status"] == "created"
    assert first["state"] in {"waiting_on_owner", "working", "completed"}
    assert first["created_at"].endswith("Z")
    assert "session_id" in first["message"]
    session_id = first["session_id"]
    conversation_id = await _conversation_id(client, session_id)

    # One complete answer keeps the run to a single approval round.
    answers = iter(
        [
            "Kyoto, Japan, 3 days starting next Monday, budget $1500, "
            "mid-range hotels, interested in temples and food",
        ]
    )
    answered = 0
    deadline = time.monotonic() + 120.0
    status = await _wait_for_state(client, session_id, {"waiting_on_owner"} | TERMINAL)
    while status["state"] == "waiting_on_owner" and time.monotonic() < deadline:
        assert status["history"][-1]["agent_id"] == travel_planner_agent_id
        # The client view never carries the owner's question.
        pending = await _wait_for_pending(client, conversation_id)
        interaction_id = pending[0]["interaction_id"]
        # Answer every question of the interaction together: a listed choice
        # when the agent offered some, else the prepared text.
        questions = [r for r in pending if r["interaction_id"] == interaction_id]
        for request in questions:
            assert request["prompt"] not in str(status)
        response = await client.post(
            f"/rooms/{conversation_id}/hitl/respond-batch",
            json={
                "interaction_id": interaction_id,
                "answers": [
                    {
                        "request_id": request["request_id"],
                        "user_input": (request.get("choices") or [None])[0]
                        or next(answers, "Yes, proceed"),
                    }
                    for request in questions
                ],
                "client_request_id": questions[0].get("client_request_id")
                or first["client_request_id"],
            },
        )
        assert response.status_code == 200, response.text
        answered += 1
        status = await _wait_for_state(
            client, session_id, {"waiting_on_owner"} | TERMINAL
        )

    assert status["state"] == "completed", status
    assert answered >= 1
    assert status["history"][-1]["reply"], status
    assert status["history"][-1]["text"]
    assert "conversation_id" not in status
    assert [agent["agent_id"] for agent in status["agents"]] == [
        travel_planner_agent_id
    ]

    # The owner list shows the session; chat history does not.
    listing = await client.get("/sessions")
    assert session_id in {item["session_id"] for item in listing.json()["sessions"]}
    history = await client.get("/rooms")
    assert history.status_code == 200
    assert conversation_id not in {
        item["conversation_id"] for item in history.json()["items"]
    }

    # Chat read routes still serve the container; chat writes are refused.
    messages = await client.get(f"/rooms/{conversation_id}/messages")
    assert messages.status_code == 200
    chat_send = await client.post(
        f"/rooms/{conversation_id}/messages",
        json={
            "client_request_id": str(uuid.uuid4()),
            "mode": "direct",
            "message": {"message_content": {"message_text": "hello"}},
            "agent_scope": {"source": "room_default"},
        },
    )
    assert chat_send.status_code == 409
    rename = await client.patch(f"/rooms/{conversation_id}", json={"title": "Renamed"})
    assert rename.status_code == 409

    closed = await client.post(f"/sessions/{session_id}/close")
    assert closed.json() == {"session_id": session_id, "status": "closed"}
    refused = await client.post(
        "/sessions/messages",
        json={
            "session_id": session_id,
            "agent_id": travel_planner_agent_id,
            "text": "One more thing",
            "client_request_id": str(uuid.uuid4()),
        },
    )
    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "session_closed"


@pytest.mark.asyncio
async def test_session_owner_reject_reports_rejected(
    functional_client: httpx.AsyncClient,
    travel_planner_agent_id: str,
):
    client = functional_client
    first = await _send(client, travel_planner_agent_id)
    session_id = first["session_id"]
    conversation_id = await _conversation_id(client, session_id)
    status = await _wait_for_state(client, session_id, {"waiting_on_owner"} | TERMINAL)
    assert status["state"] == "waiting_on_owner", status

    request = (await _wait_for_pending(client, conversation_id))[0]
    response = await client.post(
        f"/rooms/{conversation_id}/hitl/interactions/{request['interaction_id']}/cancel",
        json={
            "interaction_id": request["interaction_id"],
            "expected_interaction_version": request["interaction_version"],
            "client_request_id": str(uuid.uuid4()),
        },
    )
    assert response.status_code == 200, response.text

    status = await _wait_for_state(client, session_id, TERMINAL)
    assert status["state"] == "rejected", status
    assert status["history"][-1]["reply"] is None


@pytest.mark.asyncio
async def test_session_send_retry_returns_the_same_outcome(
    functional_client: httpx.AsyncClient,
    travel_planner_agent_id: str,
):
    client = functional_client
    request_id = str(uuid.uuid4())
    first = await _send(client, travel_planner_agent_id, client_request_id=request_id)
    retry = await _send(
        client,
        travel_planner_agent_id,
        client_request_id=request_id,
        session_id=first["session_id"],
    )

    assert retry["session_id"] == first["session_id"]
    assert retry["status"] == "created"
    assert retry["state"] in {"waiting_on_owner", "working"} | TERMINAL

    # Steps of one session run at once: a second step is accepted.
    second = await _send(
        client,
        travel_planner_agent_id,
        session_id=first["session_id"],
        text="A second question",
    )
    assert second["status"] == "accepted"
    assert second["step_id"] == second["client_request_id"]
    check = await client.get(f"/sessions/{first['session_id']}")
    assert check.status_code == 200, check.text
    assert len(check.json()["history"]) == 2
    await client.post(f"/sessions/{first['session_id']}/close")


@pytest.mark.asyncio
async def test_a_session_opened_without_a_step_reads_open_then_runs_its_step(
    functional_client: httpx.AsyncClient,
    travel_planner_agent_id: str,
):
    client = functional_client
    body = {
        "client_request_id": str(uuid.uuid4()),
        "client_label": "Functional client",
        "title": "Functional open",
    }
    response = await client.post("/sessions", json=body)
    assert response.status_code == 200, response.text
    opened = response.json()
    assert opened["status"] == "created"
    assert opened["state"] == "open"
    retried = await client.post("/sessions", json=body)
    assert retried.status_code == 200, retried.text
    assert retried.json() == opened
    session_id = opened["session_id"]

    status = await client.get(f"/sessions/{session_id}")
    assert status.status_code == 200, status.text
    assert status.json()["state"] == "open"
    assert status.json()["history"] == []

    receipt = await _send(client, travel_planner_agent_id, session_id=session_id)
    assert receipt["status"] == "accepted"
    record = await client.get(f"/sessions/{session_id}/record")
    assert record.json()["title"] == "Functional open"
    await client.post(f"/sessions/{session_id}/close")


async def test_a_deleted_session_is_gone_from_every_read(
    functional_client: httpx.AsyncClient,
):
    client = functional_client
    response = await client.post(
        "/sessions",
        json={
            "client_request_id": str(uuid.uuid4()),
            "client_label": "Functional client",
            "title": "Functional delete",
        },
    )
    assert response.status_code == 200, response.text
    session_id = response.json()["session_id"]

    deleted = await client.delete(f"/sessions/{session_id}")
    assert deleted.status_code == 200, deleted.text
    assert deleted.json() == {"session_id": session_id, "status": "deleted"}

    for path in (f"/sessions/{session_id}", f"/sessions/{session_id}/record"):
        gone = await client.get(path)
        assert gone.status_code == 404, gone.text
    again = await client.delete(f"/sessions/{session_id}")
    assert again.status_code == 404, again.text
    listed = await client.get("/sessions")
    assert session_id not in {s["session_id"] for s in listed.json()["sessions"]}


# -- The session's event stream -------------------------------------------------


class _Events:
    """The SSE events of one connection: (id, event, data) per event."""

    def __init__(self, response: httpx.Response) -> None:
        self._lines = response.aiter_lines()
        self.data: list[dict] = []

    async def next(self, *, timeout: float = 120.0) -> tuple[int | None, str, dict]:
        async with asyncio.timeout(timeout):
            event_id: int | None = None
            event = ""
            data = ""
            async for line in self._lines:
                if line.startswith("id: "):
                    event_id = int(line[4:])
                elif line.startswith("event: "):
                    event = line[7:]
                elif line.startswith("data: "):
                    data = line[6:]
                elif line == "" and event:
                    self.data.append(json.loads(data))
                    return event_id, event, self.data[-1]
        raise AssertionError("the stream ended before its next event")

    async def step(self, step_id: str) -> tuple[int | None, dict]:
        """The next event, which must be a state of ``step_id``."""
        event_id, event, data = await self.next()
        assert event == "step_state", (event, data)
        assert data["step_id"] == step_id
        assert data["client_request_id"] == step_id
        return event_id, data


async def _answer(client: httpx.AsyncClient, conversation_id: str, step_id: str):
    """Answer the waiting interaction; returns what the owner saw and said."""
    pending = await _wait_for_pending(client, conversation_id)
    interaction_id = pending[0]["interaction_id"]
    questions = [r for r in pending if r["interaction_id"] == interaction_id]
    answers = [
        (request.get("choices") or [None])[0]
        or "Kyoto, Japan, 3 days starting next Monday, budget $1500, "
        "mid-range hotels, interested in temples and food"
        for request in questions
    ]
    response = await client.post(
        f"/rooms/{conversation_id}/hitl/respond-batch",
        json={
            "interaction_id": interaction_id,
            "answers": [
                {"request_id": request["request_id"], "user_input": answer}
                for request, answer in zip(questions, answers, strict=True)
            ],
            "client_request_id": questions[0].get("client_request_id") or step_id,
        },
    )
    assert response.status_code == 200, response.text
    return [request["prompt"] for request in questions], answers


@pytest.mark.asyncio
async def test_a_client_follows_its_session_events_and_resumes_by_id(
    functional_client: httpx.AsyncClient,
    travel_planner_agent_id: str,
):
    client = functional_client
    opened = await client.post(
        "/sessions",
        json={
            "client_request_id": str(uuid.uuid4()),
            "client_label": "Functional client",
            "title": "Functional events",
        },
    )
    assert opened.status_code == 200, opened.text
    session_id = opened.json()["session_id"]
    events_path = f"/sessions/{session_id}/events"
    hidden: list[str] = []
    seen: list[dict] = []

    # No read limit: the stream is quiet between heartbeats.
    stream_timeout = httpx.Timeout(30.0, read=None)
    async with client.stream("GET", events_path, timeout=stream_timeout) as response:
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("text/event-stream")
        stream = _Events(response)
        receipt = await _send(client, travel_planner_agent_id, session_id=session_id)
        step_id = receipt["step_id"]
        conversation_id = await _conversation_id(client, session_id)
        _, data = await stream.step(step_id)
        assert data["state"] == "working", data
        waiting_id, data = await stream.step(step_id)
        assert data["state"] == "waiting_on_owner", data
        seen.extend(stream.data)
    # Dropped after the waiting event; the owner answers meanwhile.
    prompts, answers = await _answer(client, conversation_id, step_id)
    hidden.extend(prompts + answers)

    async with client.stream(
        "GET",
        events_path,
        headers={"Last-Event-ID": str(waiting_id)},
        timeout=stream_timeout,
    ) as response:
        assert response.status_code == 200, response.text
        stream = _Events(response)
        first_id, data = await stream.step(step_id)
        # Only what followed the waiting event: the answer resumed the Run.
        assert first_id is not None and first_id > waiting_id
        assert data["state"] == "working", data
        while data["state"] not in TERMINAL | {"denied"}:
            previous = data["state"]
            if previous == "waiting_on_owner":
                prompts, answers = await _answer(client, conversation_id, step_id)
                hidden.extend(prompts + answers)
            _, data = await stream.step(step_id)
            if previous == "waiting_on_owner":
                # Each answered round resumes before anything else.
                assert data["state"] == "working", data
        assert data["state"] == "completed", data
        assert data["reply"]
        assert data["agent_id"] == travel_planner_agent_id

        closed = await client.post(f"/sessions/{session_id}/close")
        assert closed.status_code == 200, closed.text
        event_id, event, data = await stream.next()
        assert (event_id, event) == (None, "session_closed")
        assert data["session_id"] == session_id
        event_id, event, data = await stream.next()
        assert (event_id, event, data) == (None, "stream_end", {"reason": "closed"})
        seen.extend(stream.data)

    # The owner's questions and answers never reach the client; the reply
    # is the agent's own text and may quote an answer.
    text = json.dumps([{k: v for k, v in d.items() if k != "reply"} for d in seen])
    for value in hidden:
        assert value not in text
