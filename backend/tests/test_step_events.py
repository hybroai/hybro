"""The client's event stream of a Session: frames, resume, limits and ends."""

from __future__ import annotations

import asyncio

import pytest

from tests._step_rig import HeldAgent, open_stream, streaming_stub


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
        session_closed=False,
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


# -- how a closed and a deleted Session's streams end ------------------------------


def _end(reason: str) -> dict:
    return {"event": "stream_end", "data": {"reason": reason}}


async def _rest(reader) -> list[dict]:
    """Every event until the body ends."""
    events = []
    async with asyncio.timeout(5):
        while (event := await reader.event()) is not None:
            events.append(event)
    return events


async def test_a_close_ends_the_stream_after_the_steps_frames(make_rig):
    agent = HeldAgent()
    rig = await make_rig(stub=agent.stub, transport=agent.transport)
    async with rig.client() as client:
        session_id = (await rig.send(client, "a")).json()["session_id"]
        await rig.send(client, "b", session_id=session_id)
        reader = await open_stream(rig, session_id)
        working = [await reader.event() for _ in range(2)]
        await client.post(f"/sessions/{session_id}/close")
        *steps, closed, end = await _rest(reader)
        assert [(e["event"], e["data"]["step_id"]) for e in steps] == [
            ("step_state", "a"),
            ("step_state", "b"),
        ]
        assert {e["data"]["state"] for e in steps} == {"closed"}
        ids = [e["id"] for e in working + steps]
        assert ids == sorted(set(ids))
        record = (await client.get(f"/sessions/{session_id}/record")).json()
        assert closed == {
            "event": "session_closed",
            "data": {"session_id": session_id, "closed_at": record["closed_at"]},
        }
        assert end == _end("closed")
        await reader.close()


async def test_a_stream_of_a_closed_session_replays_and_ends(make_rig, monkeypatch):
    from session import stream

    monkeypatch.setattr(stream, "READ_PAGE", 2)
    rig = await make_rig()
    async with rig.client() as client:
        session_id = (await rig.send(client, "s-0")).json()["session_id"]
        for n in range(1, 4):
            await rig.send(client, f"s-{n}", session_id=session_id)
        await rig.settle()
        await client.post(f"/sessions/{session_id}/close")

        full = await _rest(await open_stream(rig, session_id))
        assert [e["event"] for e in full] == [
            *["step_state"] * 8,
            "session_closed",
            "stream_end",
        ]
        assert full[-1] == _end("closed")

        cursor = full[2]["id"]
        resumed = await open_stream(
            rig, session_id, headers={"Last-Event-ID": str(cursor)}
        )
        assert await _rest(resumed) == full[3:]

        # From the last id the client received, and from the log's end.
        last = await open_stream(rig, session_id, query=f"after={full[7]['id']}")
        assert await _rest(last) == full[8:]
        counter = await rig.mongo.collection("core_event_seq").find_one({})
        past = await open_stream(rig, session_id, query=f"after={counter['seq']}")
        assert await _rest(past) == [_end("closed")]


async def test_a_close_between_the_two_reads_of_a_follow_ends_the_stream(make_rig):
    """The client gets the ``closed`` Event, and the stream ends after it."""
    rig = await make_rig()
    events = rig.step_path.events
    last_seq = events.last_seq
    async with rig.client() as client:
        session_id = await rig.open(client)

        async def then_closed(read_id: str) -> int:
            events.last_seq = last_seq
            seq = await last_seq(read_id)
            assert (await client.post(f"/sessions/{session_id}/close")).is_success
            return seq

        events.last_seq = then_closed
        reader = await open_stream(rig, session_id)
        ended = await _rest(reader)
        assert [e["event"] for e in ended] == ["session_closed", "stream_end"]
        assert ended[-1] == _end("closed")


async def test_a_follow_reads_the_last_seq_before_the_session(make_rig):
    """The other order would miss a close between them, for a cursor at the
    log's end."""
    rig = await make_rig()
    order: list[str] = []
    events = rig.step_path.events
    sessions = rig.step_path.sessions._sessions
    last_seq, get = events.last_seq, sessions.get

    async def reading_seq(session_id):
        order.append("last_seq")
        return await last_seq(session_id)

    async def reading_session(session_id):
        order.append("session")
        return await get(session_id)

    async with rig.client() as client:
        session_id = await rig.open(client)
        events.last_seq, sessions.get = reading_seq, reading_session
        reader = await open_stream(rig, session_id)
        assert order[:2] == ["last_seq", "session"]
        await reader.close()


@pytest.mark.parametrize("by", ["", "/record"], ids=["client", "owner"])
async def test_a_delete_ends_the_stream_and_frees_its_slot(make_rig, by):
    rig = await make_rig()
    async with rig.client() as client:
        session_id = (await rig.send(client, "a")).json()["session_id"]
        await rig.settle()
        reader = await open_stream(rig, session_id)
        await _events_until_ended(reader, {"a"})
        slots = rig.step_path.sessions._slots
        assert slots._open == 1
        assert (await client.delete(f"/sessions/{session_id}{by}")).is_success
        assert await _rest(reader) == [_end("deleted")]
        await reader.close()
        assert slots._open == 0


async def test_a_session_deleted_before_the_streams_first_read_ends_it(make_rig):
    from session import stream as stream_module

    rig = await make_rig()
    async with rig.client() as client:
        session_id = await rig.open(client)
        stream = stream_module.StepEventStream(
            events=rig.step_path.events,
            slots=stream_module.StreamSlots(),
            session_id=session_id,
            client_id="no_token",
            after=0,
            session_closed=False,
            still_current=lambda: _true(),
        )
        assert (await client.delete(f"/sessions/{session_id}")).is_success
    async with asyncio.timeout(5):
        frames = [frame async for frame in stream.frames()]
    assert [(f.event, f.data) for f in frames] == [
        ("stream_end", {"reason": "deleted"})
    ]
