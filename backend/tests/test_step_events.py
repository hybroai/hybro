"""The client's event stream of a Session: frames, resume, limits and ends."""

from __future__ import annotations

import asyncio

import pytest

from tests._step_rig import open_stream, streaming_stub


@pytest.fixture(autouse=True)
def _fast_keep_alive(monkeypatch):
    from session import stream

    monkeypatch.setattr(stream, "KEEP_ALIVE_SECONDS", 0.05)


async def _events_until_ended(reader, step_ids: set[str]) -> list[dict]:
    events = []
    ended: set[str] = set()
    while ended != step_ids:
        event = await reader.event()
        assert event is not None, events
        events.append(event)
        if event["event"] == "step_state" and event["data"]["state"] != "working":
            ended.add(event["data"]["step_id"])
    return events


async def test_the_stream_sends_step_frames_and_keep_alives(make_rig):
    gate = asyncio.Event()
    rig = await make_rig(stub=streaming_stub(gate=gate))
    async with rig.client() as client:
        session_id = (await rig.send(client, "req-1")).json()["session_id"]
        reader = await open_stream(rig, session_id)
        assert reader.status == 200
        assert reader.headers["content-type"].startswith("text/event-stream")
        assert reader.headers["cache-control"] == "no-cache, no-transform"
        assert reader.headers["x-accel-buffering"] == "no"
        assert await reader.block() == "retry: 3000"
        working = await reader.event()
        assert working["event"] == "step_state"
        assert working["data"]["state"] == "working"
        assert working["data"]["step_id"] == working["data"]["client_request_id"]
        assert working["data"]["session_id"] == session_id
        assert working["data"]["at"].endswith("Z")
        assert await reader.block() == ": keep-alive"
        gate.set()
        ended = await reader.event()
        assert ended["id"] > working["id"]
        step = await rig.step(client, session_id, "req-1")
        data = ended["data"]
        for field in ("text", "agent_id", "agent_name", "state", "reason", "reply"):
            assert data[field] == step[field], field
        assert data["sent_at"] == step["sent_at"]
        assert data["replied_at"] == step["replied_at"]
        await reader.close()


async def test_frames_of_several_steps_interleave_with_rising_ids(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = (await rig.send(client, "a")).json()["session_id"]
        await rig.send(client, "b", session_id=session_id)
        await rig.send(client, "c", session_id=session_id)
        await rig.settle()
        reader = await open_stream(rig, session_id, query="after=0")
        events = await _events_until_ended(reader, {"a", "b", "c"})
        ids = [event["id"] for event in events]
        assert ids == sorted(ids) and len(set(ids)) == len(ids)
        assert {e["data"]["step_id"] for e in events} == {"a", "b", "c"}
        await reader.close()


async def test_a_replay_over_several_pages_sends_every_step_event(
    make_rig, monkeypatch
):
    from session import stream

    monkeypatch.setattr(stream, "READ_PAGE", 2)
    rig = await make_rig()
    async with rig.client() as client:
        session_id = (await rig.send(client, "s-0")).json()["session_id"]
        for n in range(1, 5):
            await rig.send(client, f"s-{n}", session_id=session_id)
        await rig.settle()
        reader = await open_stream(rig, session_id)
        events = await _events_until_ended(reader, {f"s-{n}" for n in range(5)})
        assert len(events) == 10
        await reader.close()


async def test_resume_sends_only_later_events_and_equals_the_live_run(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = (await rig.send(client, "a")).json()["session_id"]
        live = await open_stream(rig, session_id)
        await rig.send(client, "b", session_id=session_id)
        live_events = await _events_until_ended(live, {"a", "b"})
        await live.close()

        replay = await open_stream(rig, session_id, query="after=0")
        assert await _events_until_ended(replay, {"a", "b"}) == live_events
        await replay.close()

        cursor = live_events[1]["id"]
        later = await open_stream(rig, session_id, query=f"after={cursor}")
        rest = await _events_until_ended(
            later, {e["data"]["step_id"] for e in live_events[2:]}
        )
        assert rest == live_events[2:]
        await later.close()

        # The header wins over a stale ``after``.
        resumed = await open_stream(
            rig, session_id, query="after=0", headers={"Last-Event-ID": str(cursor)}
        )
        assert (await resumed.event())["id"] == live_events[2]["id"]
        await resumed.close()
        # An empty header is no id.
        empty = await open_stream(rig, session_id, headers={"Last-Event-ID": " "})
        assert (await empty.event())["id"] == live_events[0]["id"]
        await empty.close()


async def test_hidden_events_are_never_sent(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = (await rig.send(client, "a")).json()["session_id"]
        await rig.settle()
        log = await rig.mongo.collection("core_events").find({})
        assert {row["record"] for row in log} == {"session", "step", "call"}
        step_seqs = sorted(row["seq"] for row in log if row["record"] == "step")
        reader = await open_stream(rig, session_id)
        events = await _events_until_ended(reader, {"a"})
        assert [e["id"] for e in events] == step_seqs
        await reader.close()


@pytest.mark.parametrize(
    ("query", "headers", "field"),
    [
        ("after=-1", {}, "after"),
        ("after=x", {}, "after"),
        ("", {"Last-Event-ID": "12a"}, "Last-Event-ID"),
        ("", {"Last-Event-ID": "9" * 20}, "Last-Event-ID"),
        ("", {"Last-Event-ID": str(2**63)}, "Last-Event-ID"),
    ],
)
async def test_a_bad_cursor_is_422(make_rig, query, headers, field):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = (await rig.send(client, "a")).json()["session_id"]
        reader = await open_stream(rig, session_id, query=query, headers=headers)
        assert reader.status == 422
        body = await reader.json()
        assert body["detail"]["fields"] == [field]


async def test_an_ahead_cursor_is_409(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = (await rig.send(client, "a")).json()["session_id"]
        await rig.settle()
        reader = await open_stream(rig, session_id, query="after=999")
        assert reader.status == 409
        assert (await reader.json())["detail"]["code"] == "cursor_ahead"


async def test_another_clients_session_is_not_found(make_rig):
    rig = await make_rig()
    robot = await rig.clients.create("Robot")
    async with rig.client() as client:
        session_id = (await rig.send(client, "a")).json()["session_id"]
    reader = await open_stream(rig, session_id, token=robot.token)
    assert reader.status == 404
    assert (await reader.json())["detail"]["code"] == "session_not_found"


async def test_a_revoked_token_ends_the_stream_unauthorized(make_rig):
    rig = await make_rig()
    robot = await rig.clients.create("Robot")
    async with rig.client(token=robot.token) as client:
        session_id = (await rig.send(client, "a")).json()["session_id"]
        await rig.settle()
    reader = await open_stream(rig, session_id, token=robot.token)
    await _events_until_ended(reader, {"a"})
    await rig.clients.revoke(robot.client_id)
    end = await reader.event()
    assert end == {"event": "stream_end", "data": {"reason": "unauthorized"}}
    assert await reader.block() is None
    await reader.close()


async def test_the_257th_stream_is_refused_and_a_disconnect_frees_a_slot(
    make_rig, caplog
):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = (await rig.send(client, "a")).json()["session_id"]
        await rig.settle()
    readers = [await open_stream(rig, session_id) for _ in range(256)]
    refused = await open_stream(rig, session_id)
    assert refused.status == 429
    assert refused.headers["retry-after"] == "5"
    assert (await refused.json())["detail"]["code"] == "stream_limit"
    assert "session_events_stream_refused" in caplog.text
    await readers[0].close()
    admitted = await open_stream(rig, session_id)
    assert admitted.status == 200
    await admitted.close()
    for reader in readers[1:]:
        await reader.close()


async def test_shutdown_ends_the_stream_with_restart(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = (await rig.send(client, "a")).json()["session_id"]
        await rig.settle()
    reader = await open_stream(rig, session_id)
    await _events_until_ended(reader, {"a"})
    await rig.step_path.events.close()
    assert await reader.event() == {
        "event": "stream_end",
        "data": {"reason": "restart"},
    }
    assert await reader.block() is None
    await reader.close()


async def test_every_event_of_a_step_carries_its_request_id(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        await rig.send(client, "req-9")
        await rig.settle()
    log = await rig.mongo.collection("core_events").find({})
    assert {row["record"] for row in log} == {"session", "step", "call"}
    assert {row["client_request_id"] for row in log} == {"req-9"}
    assert {row["step_id"] for row in log if row["record"] != "session"} == {"req-9"}


async def test_an_opens_event_carries_its_request_id(make_rig):
    rig = await make_rig()
    async with rig.client() as client:
        response = await client.post(
            "/sessions", json={"client_request_id": "open-9", "client_label": "t"}
        )
    assert response.status_code == 200, response.text
    log = await rig.mongo.collection("core_events").find({})
    assert [(row["record"], row["client_request_id"]) for row in log] == [
        ("session", "open-9")
    ]


async def test_a_closed_stream_releases_its_waiter_at_once(make_rig):
    """The disconnect path: the stream's generator is closed mid-wait."""
    from session import stream as stream_module

    rig = await make_rig()
    async with rig.client() as client:
        session_id = (await rig.send(client, "a")).json()["session_id"]
        await rig.settle()
    events = rig.step_path.events
    stream = stream_module.StepEventStream(
        events=events,
        slots=stream_module.StreamSlots(),
        session_id=session_id,
        client_id="no_token",
        after=0,
        still_current=lambda: _true(),
    )
    frames = stream.frames()
    first = await anext(frames)
    assert first.event == stream_module.STEP_STATE
    assert events._waiters.get(session_id)
    await frames.aclose()
    assert not events._waiters.get(session_id)


async def _true() -> bool:
    return True


def test_a_page_of_events_is_small():
    """An ended Step's Event carries its whole reply."""
    from session import stream as stream_module

    assert stream_module.READ_PAGE <= 20
