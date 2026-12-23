"""Session functional tests against the live stack and the bundled Travel Planner.

A client opens a session through ``POST /sessions/messages``; the agent asks
the client a question, which the Step shows as ``waiting_on_client`` with its
``question``; the client answers it through
``POST /sessions/{id}/questions/{question_id}/answer`` (or cancels the Step);
``GET /sessions/{id}`` reports the outcome. A Session has no room.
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


ANSWER = (
    "Kyoto, Japan, 3 days starting next Monday, budget $1500, "
    "mid-range hotels, interested in temples and food"
)


def _value(item: dict):
    """The prepared text where the item takes it, else its first choice."""
    kind = item["answer_kind"]
    if kind == "confirmation":
        return True
    if kind == "single_choice":
        if item["allow_other"]:
            return {"other": ANSWER}
        return {"choice": item["choices"][0]["value"]}
    if kind == "multi_choice":
        if item["allow_other"]:
            return {"choices": [], "other": ANSWER}
        return {"choices": [item["choices"][0]["value"]]}
    return ANSWER


async def _answer(
    client: httpx.AsyncClient, session_id: str, question: dict, *, text: bool = False
) -> dict:
    """Answer the agent's question, with its items or, also for a question
    that has items, with text; returns the body sent."""
    items = question["items"]
    if items and not text:
        body = {
            "items": [
                {"item_id": item["item_id"], "value": _value(item)} for item in items
            ]
        }
    else:
        body = {"text": ANSWER}
    response = await client.post(
        f"/sessions/{session_id}/questions/{question['question_id']}/answer",
        json=body,
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "accepted"
    return body


async def _record(client: httpx.AsyncClient, session_id: str) -> dict:
    response = await client.get(f"/sessions/{session_id}/record")
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.asyncio
async def test_session_client_answers_and_reads_completed(
    functional_client: httpx.AsyncClient,
    travel_planner_agent_id: str,
):
    client = functional_client
    first = await _send(client, travel_planner_agent_id)
    assert first["status"] == "created"
    assert first["state"] in {"waiting_on_client", "working", "completed"}
    assert first["created_at"].endswith("Z")
    assert "session_id" in first["message"]
    session_id = first["session_id"]

    answered = 0
    deadline = time.monotonic() + 120.0
    status = await _wait_for_state(client, session_id, {"waiting_on_client"} | TERMINAL)
    while status["state"] == "waiting_on_client" and time.monotonic() < deadline:
        step = status["history"][-1]
        assert step["agent_id"] == travel_planner_agent_id
        if step.get("question") is None:
            # Right after an answer the Step can read waiting with no question.
            await asyncio.sleep(1.0)
        else:
            await _answer(client, session_id, step["question"])
            answered += 1
            again = await client.post(
                f"/sessions/{session_id}/questions/"
                f"{step['question']['question_id']}/answer",
                json={"text": ANSWER},
            )
            assert again.status_code == 409, again.text
            assert again.json()["detail"]["code"] == "question_not_pending"
        status = await _wait_for_state(
            client, session_id, {"waiting_on_client"} | TERMINAL
        )

    assert status["state"] == "completed", status
    assert answered >= 1
    assert status["history"][-1]["reply"], status
    assert status["history"][-1]["text"]
    assert "conversation_id" not in status
    assert [agent["agent_id"] for agent in status["agents"]] == [
        travel_planner_agent_id
    ]

    # The owner list shows the session; it has no room.
    listing = await client.get("/sessions")
    assert session_id in {item["session_id"] for item in listing.json()["sessions"]}
    assert (await _record(client, session_id))["conversation_id"] is None
    steps = await client.get(f"/sessions/{session_id}/steps")
    assert steps.status_code == 200, steps.text
    (question, *_) = steps.json()["steps"][-1]["questions"]
    assert (question["asked_by"], question["answered_by"]) == ("agent", "client")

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
async def test_a_client_cancel_ends_the_step_its_question_waits_on(
    functional_client: httpx.AsyncClient,
    travel_planner_agent_id: str,
):
    client = functional_client
    first = await _send(client, travel_planner_agent_id)
    session_id = first["session_id"]
    status = await _wait_for_state(client, session_id, {"waiting_on_client"} | TERMINAL)
    assert status["state"] == "waiting_on_client", status

    response = await client.post(
        f"/sessions/{session_id}/steps/{first['step_id']}/cancel"
    )
    assert response.status_code == 200, response.text

    status = await _wait_for_state(client, session_id, TERMINAL)
    assert status["state"] == "failed", status
    assert status["reason"] == "canceled:client_canceled", status
    assert status["history"][-1]["reply"] is None
    await client.post(f"/sessions/{session_id}/close")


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
    assert retry["state"] in {"waiting_on_client", "working"} | TERMINAL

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

    # A file reads back until its session is deleted.
    added = await client.post(
        f"/sessions/{session_id}/files",
        files={"file": ("notes.txt", b"functional notes", "text/plain")},
    )
    assert added.status_code == 200, added.text
    file = added.json()
    assert (file["name"], file["size_bytes"]) == ("notes.txt", 16)
    content = f"/sessions/{session_id}/files/{file['file_id']}/content"
    read = await client.get(content)
    assert read.status_code == 200, read.text
    assert read.content == b"functional notes"

    deleted = await client.delete(f"/sessions/{session_id}")
    assert deleted.status_code == 200, deleted.text
    assert deleted.json() == {"session_id": session_id, "status": "deleted"}

    for path in (
        f"/sessions/{session_id}",
        f"/sessions/{session_id}/record",
        content,
    ):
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
    seen: list[dict] = []

    # No read limit: the stream is quiet between heartbeats.
    stream_timeout = httpx.Timeout(30.0, read=None)
    async with client.stream("GET", events_path, timeout=stream_timeout) as response:
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("text/event-stream")
        stream = _Events(response)
        receipt = await _send(client, travel_planner_agent_id, session_id=session_id)
        step_id = receipt["step_id"]
        _, data = await stream.step(step_id)
        assert data["state"] == "working", data
        waiting_id, data = await stream.step(step_id)
        assert data["state"] == "waiting_on_client", data
        # The frame carries the agent's question.
        question = data["question"]
        assert question["question_id"]
        seen.extend(stream.data)
    # Dropped after the waiting event; the client answers meanwhile.
    await _answer(client, session_id, question, text=True)

    async with client.stream(
        "GET",
        events_path,
        headers={"Last-Event-ID": str(waiting_id)},
        timeout=stream_timeout,
    ) as response:
        assert response.status_code == 200, response.text
        stream = _Events(response)
        first_id, data = await stream.step(step_id)
        # Only what followed the waiting event: the answer resumed the call.
        assert first_id is not None and first_id > waiting_id
        assert data["state"] == "working", data
        while data["state"] not in TERMINAL | {"denied"}:
            previous = data["state"]
            if previous == "waiting_on_client":
                await _answer(client, session_id, data["question"])
            _, data = await stream.step(step_id)
            if previous == "waiting_on_client":
                # Each answer resumes the call before anything else.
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

    # The client's answers are never in a frame; the reply and the agent's next
    # question are the agent's own text and may quote an answer.
    text = json.dumps(
        [{k: v for k, v in d.items() if k not in {"reply", "question"}} for d in seen]
    )
    assert ANSWER not in text
