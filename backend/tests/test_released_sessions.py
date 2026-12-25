"""The copy of the Sessions that v0.2.19 to v0.4.10 stored, and their deletion.

Every test starts the app over a store that a released backend wrote
(``tests/_released_store.py``) and reads it through the routes.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from copy import deepcopy
from datetime import timedelta
from functools import partial
from typing import Any

import pytest
from bson import ObjectId
from pymongo.errors import AutoReconnect, OperationFailure

from common.observability.logging import StructuredFormatter
from container import ensure_step_path_indexes
from session import delete_released_sessions, migration
from tests._core_mongo import MONGO_KINDS, core_mongo
from tests._released_store import (
    CORE,
    MARKERS,
    OLD,
    RELEASES,
    SHARED,
    WRITES,
    Doc,
    ReleasedStore,
    Watched,
    add_chat,
    clear,
    copied,
    dump,
    utc,
)
from tests._step_rig import AGENT_ID, StepRig, open_stream

INTERRUPTED = {
    "code": "interrupted",
    "message": "Hybro stopped during the Agent call.",
}
NOT_COMPLETED = {
    "code": "internal_error",
    "message": "The run could not be completed.",
}
UNREADABLE = {
    "code": "record_unreadable",
    "message": "Hybro could not read this request.",
}
LONG = "x" * 32_001


@pytest.fixture(params=MONGO_KINDS)
async def mongo(request):
    async with core_mongo(request.param) as mongo:
        yield mongo


@pytest.fixture(params=RELEASES)
def store(request) -> ReleasedStore:
    return ReleasedStore(request.param)


@pytest.fixture
def start(make_rig, mongo):
    """Load a store and start the app over it."""

    async def run(store: ReleasedStore) -> StepRig:
        await store.load(mongo)
        return await make_rig(mongo=mongo)

    return run


# -- what the routes answer ------------------------------------------------------


def _error(fields: Doc) -> Doc:
    return {**fields, "agent_code": None, "agent_message": None}


def _failed(error: Doc) -> Doc:
    return {
        "state": "failed",
        "reason": error["code"],
        "error": _error(error),
        "reply": None,
        "replied_at": None,
    }


# Where the copy reads otherwise than the release, by Session. All other
# requests must read as the release answered them.
CHANGED: dict[str, Doc] = {
    # The reason is a code now.
    "failed": _failed(NOT_COMPLETED),
    "long": _failed(NOT_COMPLETED),
    # It had its reply before the close.
    "closed": {"state": "completed"},
    # Open at the upgrade.
    "waiting": _failed(INTERRUPTED),
    "killed": _failed(INTERRUPTED),
    # Its Run ended at the SIGTERM; the release still showed it at work.
    "terminated": _failed(NOT_COMPLETED),
}


def _expected(store: ReleasedStore, name: str) -> Doc:
    """``GET /sessions/{id}`` as the release answered it, with the differences."""
    answer = store.answers[name]
    history = []
    for entry in answer["history"]:
        entry = {"error": None, **entry, **CHANGED.get(name, {})}
        entry["step_id"] = entry["client_request_id"]
        history.append(entry | {"reply_files": [], "question": None})
    if name == "one_opens":
        # The other Session with a request "1" was copied first.
        message_id = store.session(name)["requests"][0]["user_message_id"]
        history[0] |= {"client_request_id": message_id, "step_id": message_id}
    closed = answer["state"] == "closed"
    return {
        "session_id": store.ids[name],
        "title": store.session(name)["title"],
        "state": "closed" if closed else history[-1]["state"],
        "reason": None if closed else history[-1]["reason"],
        "agents": answer["agents"],
        "created_at": answer["created_at"],
        "updated_at": store.session(name)["last_activity_at"],
        "history": history,
    }


def _same(got: Any, expected: Any) -> None:
    """Equal, and times within a second."""
    if isinstance(expected, dict):
        assert got.keys() == expected.keys()
        for key, value in expected.items():
            if key.endswith("_at") and value is not None:
                assert abs(utc(got[key]) - utc(value)) < timedelta(seconds=1), key
            else:
                _same(got[key], value)
    elif isinstance(expected, list):
        assert len(got) == len(expected)
        for one, other in zip(got, expected, strict=True):
            _same(one, other)
    else:
        assert got == expected


async def _get(client, path: str) -> Any:
    response = await client.get(path)
    assert response.status_code == 200, (path, response.text)
    return response.json()


async def _stream(rig: StepRig, session_id: str, steps: int, *, closed: bool):
    """The stream from the start: one frame for each Step, then the close."""
    reader = await open_stream(rig, session_id)
    events = [await reader.event() for _ in range(steps + (2 if closed else 0))]
    await reader.close()
    if closed:
        *events, ended, last = events
        assert ended["event"] == "session_closed"
        assert ended["data"]["session_id"] == session_id
        assert (last["event"], last["data"]) == ("stream_end", {"reason": "closed"})
    assert [event["event"] for event in events] == ["step_state"] * steps
    return [event["data"] for event in events]


async def _reads_as_released(rig: StepRig, client, store: ReleasedStore, name: str):
    """Every reader shows the Session as the release did."""
    expected = _expected(store, name)
    session_id = store.ids[name]
    _same(await _get(client, f"/sessions/{session_id}"), expected)
    session = store.session(name)
    frames = await _stream(
        rig, session_id, len(expected["history"]), closed=session["status"] == "closed"
    )
    steps = (await _get(client, f"/sessions/{session_id}/steps"))["steps"]
    for entry, frame, step in zip(expected["history"], frames, steps, strict=True):
        for key in entry.keys() - {"question", "sent_at", "replied_at"}:
            assert frame[key] == entry[key], key
        assert frame["session_id"] == session_id
        assert utc(frame["at"]) == utc(step["finished_at"])
        assert (step["step_id"], step["prompt"], step["result"]) == (
            entry["step_id"],
            entry["text"],
            entry["reply"],
        )
        assert (step["agent_id"], step["agent_name"]) == (
            entry["agent_id"],
            entry["agent_name"],
        )
        assert (step["state"], step["reason"]) == (entry["state"], entry["reason"])
        assert (step["duration_ms"], step["questions"], step["files"]) == (None, [], [])
        assert step["client_id"] == "no_token"
    record = await _get(client, f"/sessions/{session_id}/record")
    assert record["state"] == expected["state"]
    assert (record["title"], record["client_label"]) == (
        session["title"],
        session["client_label"],
    )
    assert record["agents"] == expected["agents"]


def _lines(caplog, event: str) -> list[Any]:
    return [r for r in caplog.records if r.getMessage() == event]


def _request(store: ReleasedStore, name: str, index: int = 0, **changes: Any) -> Doc:
    """The body the client sent for this request."""
    entry = store.session(name)["requests"][index]
    message = store.message(name, index)
    body = {
        "client_request_id": entry["client_request_id"],
        "agent_id": store.agent_id,
        "text": message["message_content"]["message_text"],
    }
    if index == 0:
        body["client_label"] = store.client_label
    else:
        body["session_id"] = store.ids[name]
    return body | changes


async def _post(client, body: Doc) -> tuple[int, Any]:
    response = await client.post("/sessions/messages", json=body)
    content = response.json()
    if response.status_code != 200:
        return response.status_code, content["detail"]["code"]
    return 200, content


CONFLICT = (409, "request_conflict")


async def _new_request_runs(rig: StepRig, client, session_id: str) -> None:
    """A new request in the Session reaches the agent and ends."""
    sent = rig.stub.send_count
    response = await rig.send(client, f"new-{session_id}", session_id=session_id)
    assert response.status_code == 200, response.text
    step = await rig.ended(client, session_id, f"new-{session_id}")
    assert (step["state"], step["reply"]) == ("completed", "done")
    assert rig.stub.send_count == sent + 1
    history = (await _get(client, f"/sessions/{session_id}"))["history"]
    assert history[-1]["client_request_id"] == f"new-{session_id}"


async def test_every_reader_shows_what_the_release_answered(
    start, mongo, store, caplog
):
    caplog.set_level(logging.INFO)
    await store.load(mongo)
    old = await dump(mongo, *store.rows)
    rig = await start(store)
    async with rig.client() as client:
        for name in store.ids:
            await _reads_as_released(rig, client, store, name)
        listed = await _get(client, "/sessions")
        states = {
            name: (await _get(client, f"/sessions/{store.ids[name]}"))["state"]
            for name in store.ids
        }
    assert states["rejected"] == "rejected"
    assert states["closed"] == states["closed_waiting"] == "closed"
    by_activity = sorted(
        store.rows["sessions"],
        key=lambda row: (-utc(row["last_activity_at"]).timestamp(), row["session_id"]),
    )
    assert not listed["has_more"]
    assert [
        (row["session_id"], row["client_label"], row["title"], row["client"]["name"])
        for row in listed["sessions"]
    ] == [
        (row["session_id"], store.client_label, row["title"], "No token")
        for row in by_activity
    ]
    # Nothing was sent, no call was stored, and the old records are as before.
    assert rig.stub.requests == []
    assert (await dump(mongo, "core_agent_calls"))["core_agent_calls"] == []
    assert await dump(mongo, *store.rows) == old
    assert _lines(caplog, "released_session_unreadable") == []
    (line,) = _lines(caplog, "released_sessions_copied")
    assert (line.sessions, line.requests) == (14, 16)


async def test_each_event_names_its_request(start, mongo, store):
    await start(store)
    events = (await dump(mongo, "core_events"))["core_events"]
    for name, session_id in store.ids.items():
        of_session = sorted(
            (e for e in events if e["session_id"] == session_id),
            key=lambda e: e["seq"],
        )
        ids = [e["step_id"] for e in _expected(store, name)["history"]]
        closed = store.session(name)["status"] == "closed"
        assert [
            (e["seq"], e["record"], e["step_id"], e["client_request_id"])
            for e in of_session
        ] == [
            (1, "session", None, ids[0]),
            *((seq, "step", i, i) for seq, i in enumerate(ids, 2)),
            *([(len(ids) + 2, "session", None, None)] if closed else []),
        ]


async def test_a_stream_goes_on_with_a_new_send(start, store):
    rig = await start(store)
    session_id = store.ids["done"]
    async with rig.client() as client:
        reader = await open_stream(rig, session_id)
        old = [(await reader.event())["data"]["step_id"] for _ in range(2)]
        assert old == ["done-open", "done-2"]
        await _new_request_runs(rig, client, session_id)
        new = [(await reader.event())["data"] for _ in range(2)]
        assert [frame["state"] for frame in new] == ["working", "completed"]
        await reader.close()


# -- request ids -----------------------------------------------------------------


async def test_a_retry_gets_the_receipt_and_sends_nothing(start, store):
    rig = await start(store)
    async with rig.client() as client:
        for name, session_id in store.ids.items():
            if name == "one_opens":
                continue
            history = _expected(store, name)["history"]
            for index, entry in enumerate(history):
                status, receipt = await _post(client, _request(store, name, index))
                assert status == 200, receipt
                assert (receipt["session_id"], receipt["state"]) == (
                    session_id,
                    entry["state"],
                )
                assert receipt["status"] == ("created" if index == 0 else "accepted")
    assert rig.stub.requests == []


async def test_a_retry_may_name_the_session_and_a_later_request_must(start, store):
    rig = await start(store)
    session_id, other = store.ids["done"], store.ids["failed"]
    async with rig.client() as client:
        opening = _request(store, "done", 0)
        unnamed = await _post(client, opening)
        assert unnamed[0] == 200
        assert await _post(client, opening | {"session_id": session_id}) == unnamed
        assert await _post(client, opening | {"session_id": other}) == CONFLICT
        later = _request(store, "done", 1)
        assert (await _post(client, later))[0] == 200
        assert await _post(client, later | {"session_id": other}) == CONFLICT
        del later["session_id"]
        assert await _post(client, later) == CONFLICT
    assert rig.stub.requests == []


async def test_another_request_under_a_copied_id_is_refused(start, store):
    rig = await start(store)
    async with rig.client() as client:
        for index in (0, 1):
            for change in (
                {"text": "Something else"},
                {"subnet_id": "subnet-1"},
                {"agent_id": AGENT_ID},
            ):
                body = _request(store, "done", index, **change)
                assert await _post(client, body) == CONFLICT
    assert rig.stub.requests == []


async def test_the_same_id_in_two_sessions(start, mongo, store):
    rig = await start(store)
    async with rig.client() as client:
        status, receipt = await _post(client, _request(store, "one_later", 1))
        assert (status, receipt["session_id"]) == (200, store.ids["one_later"])
        assert await _post(client, _request(store, "one_opens")) == CONFLICT
        assert rig.stub.requests == []
        # The other one, under the id its client now reads, is the request that
        # opened its Session.
        message_id = store.session("one_opens")["requests"][0]["user_message_id"]
        body = _request(store, "one_opens", client_request_id=message_id)
        status, receipt = await _post(client, body)
        assert (status, receipt["status"]) == (200, "created")
        assert receipt["session_id"] == store.ids["one_opens"]
    assert rig.stub.requests == []


async def test_a_new_id_runs_in_an_open_session_only(start, store):
    rig = await start(store)
    rig.registry.add(store.agent_id)
    async with rig.client() as client:
        for name in ("done", "failed", "waiting", "killed"):
            await _new_request_runs(rig, client, store.ids[name])
        sent = rig.stub.send_count
        body = _request(store, "closed", client_request_id="new")
        del body["client_label"]
        body["session_id"] = store.ids["closed"]
        assert await _post(client, body) == (409, "session_closed")
        assert rig.stub.send_count == sent


@pytest.mark.parametrize("by", ["", "/record"], ids=["client", "owner"])
async def test_a_deleted_session_does_not_come_back(start, store, by):
    rig = await start(store)
    done, failed = store.ids["done"], store.ids["failed"]
    async with rig.client() as client:
        assert (await client.post(f"/sessions/{done}/close")).status_code == 200
        assert (await _get(client, f"/sessions/{done}"))["state"] == "closed"
        for session_id in (done, failed):
            deleted = await client.delete(f"/sessions/{session_id}{by}")
            assert deleted.status_code == 200, deleted.text
        await rig.restart()
        for session_id in (done, failed):
            assert (await client.get(f"/sessions/{session_id}")).status_code == 404
        listed = (await _get(client, "/sessions"))["sessions"]
    assert len(listed) == len(store.ids) - 2


# -- crash and rerun -------------------------------------------------------------


@pytest.fixture
def small_pages(monkeypatch):
    monkeypatch.setattr(migration, "SESSION_PAGE", 2)
    monkeypatch.setattr(migration, "REQUEST_PAGE", 2)


def _crash_store() -> ReleasedStore:
    """Three pages of requests, one unreadable; a closed Session; both with "1"."""
    store = ReleasedStore().keep("done", "closed", "one_later", "one_opens", "waiting")
    store.grow("done", 5)
    store.remove("room_user_messages", store.message("done", 2))
    return store


@pytest.mark.parametrize(
    "error",
    [AutoReconnect("lost"), OperationFailure("refused")],
    ids=["lost", "refused"],
)
async def test_a_start_after_a_failure_at_any_point(
    make_rig, mongo, small_pages, error, caplog
):
    """Every read, write and commit fails once, a commit also after it was stored:
    the start fails, and the next one copies what a start without a failure does."""
    store = await _crash_store().load(mongo)
    old = await dump(mongo, *store.rows)
    watched = Watched(mongo)
    rig = await make_rig(mongo=watched)
    expected = await copied(mongo)
    assert len(expected["core_sessions"]) == 5
    assert len(expected["core_steps"]) == 10

    async def start(fail_at: int | None = None) -> int:
        """Start the step path; how many operations it made."""
        from container import start_step_path

        rig.build()
        watched.begin(fail_at=fail_at, error=error)
        await start_step_path(rig.step_path, mongo=watched)
        await rig.step_path.approval.stop()
        return len(watched.calls)

    await clear(mongo)
    total = await start()
    assert await copied(mongo) == expected
    methods = {method for _name, method, *_ in watched.calls}
    assert {"find", "find_one", "commit", "committed", "update_one"} <= methods
    for fail_at in range(1, total + 1):
        await clear(mongo)
        with pytest.raises(type(error)):
            await start(fail_at)
        await start()
        assert await copied(mongo) == expected, watched.calls[fail_at - 1][:2]
    assert await dump(mongo, *store.rows) == old
    assert rig.stub.requests == []


async def test_the_new_code_already_has_the_request_id(make_rig, mongo, store):
    rig = await make_rig(mongo=mongo)
    async with rig.client() as client:
        response = await rig.send(client, "1", text="Of the new code")
        assert response.status_code == 200, response.text
        session_id = response.json()["session_id"]
        await rig.ended(client, session_id, "1")
        await rig.settle()
        await store.load(mongo)
        await rig.restart()
        for name, index in (("one_later", 1), ("one_opens", 0)):
            message_id = store.session(name)["requests"][index]["user_message_id"]
            got = await _get(client, f"/sessions/{store.ids[name]}")
            assert got["history"][index]["step_id"] == message_id
        mine = await _get(client, f"/sessions/{session_id}")
        assert [entry["text"] for entry in mine["history"]] == ["Of the new code"]
    assert rig.stub.send_count == 1


async def test_a_second_start_writes_nothing(make_rig, mongo, store, caplog):
    caplog.set_level(logging.INFO)
    await store.load(mongo)
    watched = Watched(mongo)
    rig = await make_rig(mongo=watched)
    first = await dump(mongo, *CORE, MARKERS)
    watched.begin()
    await rig.restart()
    assert await dump(mongo, *CORE, MARKERS) == first
    assert not {method for _name, method, *_ in watched.calls} & WRITES
    line = _lines(caplog, "released_sessions_copied")[-1]
    assert (line.sessions, line.requests) == (0, 0)


async def test_a_session_opened_after_going_back_is_copied(start, mongo, store):
    rig = await start(store)
    session_id = store.add_session("back")
    await store.load(mongo)
    await rig.restart()
    async with rig.client() as client:
        got = await _get(client, f"/sessions/{session_id}")
        assert [e["client_request_id"] for e in got["history"]] == ["back-open"]
        assert got["state"] == "completed"
        assert len((await _get(client, "/sessions"))["sessions"]) == len(store.ids)


# -- what is not copied ----------------------------------------------------------


async def test_sessions_that_are_not_copied(start, mongo, store, caplog):
    del store.session("done")["requests"]
    store.session("failed")["requests"] = []
    store.session("closed")["owner_user_id"] = "user_2clerk"
    rig = await start(store)
    async with rig.client() as client:
        listed = {
            r["session_id"] for r in (await _get(client, "/sessions"))["sessions"]
        }
        for name in ("done", "failed", "closed"):
            session_id = store.ids[name]
            assert session_id not in listed
            for path in ("", "/record", "/steps"):
                response = await client.get(f"/sessions/{session_id}{path}")
                assert response.status_code == 404
    assert len(listed) == len(store.ids) - 3
    rows = await dump(mongo, *CORE)
    skipped = {store.ids[name] for name in ("done", "failed", "closed")}
    assert not [
        row
        for name in CORE
        for row in rows[name]
        if row.get("session_id", row["_id"]) in skipped
    ]
    assert _lines(caplog, "released_session_unreadable") == []


async def test_a_fresh_database(make_rig, mongo, caplog):
    caplog.set_level(logging.INFO)
    await make_rig(mongo=mongo)
    rows = await dump(mongo, *CORE, MARKERS)
    assert not any(rows.values())
    (line,) = _lines(caplog, "released_sessions_copied")
    assert (line.sessions, line.requests) == (0, 0)


# -- what cannot be read ---------------------------------------------------------

BROKEN = 20  # The first request of the third page.


def _in(row: Callable[[ReleasedStore], Doc], path: str, value: Any):
    """An edit: set ``path`` of that row; ``KeyError`` as the value removes it."""

    def edit(store: ReleasedStore) -> None:
        target: Any = row(store)
        *parents, last = path.split(".")
        for key in parents:
            target = target[int(key) if key.isdigit() else key]
        if value is KeyError:
            del target[last]
        else:
            target[last] = value

    return edit


def _message(store: ReleasedStore) -> Doc:
    return store.message("done", BROKEN)


def _run(store: ReleasedStore) -> Doc:
    return store.run("done", BROKEN)


def _final(store: ReleasedStore) -> Doc:
    """The Run's final message."""
    run = _run(store)
    (final,) = [
        m
        for m in run["transcript"]
        if m.get("message_id") == run["proposed_final_message_id"]
    ]
    return final


def _no_message(store: ReleasedStore) -> None:
    store.remove("room_user_messages", _message(store))


def _agent_scope(scope: Any) -> Callable[[ReleasedStore], None]:
    return _in(_message, "extend_info", {"agent_scope": scope})


MESSAGE_EDITS = {
    "no message": _no_message,
    "no text": _in(_message, "message_content.message_text", KeyError),
    "null text": _in(_message, "message_content.message_text", None),
    "no content": _in(_message, "message_content", KeyError),
    "content is a text": _in(_message, "message_content", "Plan"),
    "number text": _in(_message, "message_content.message_text", 7),
    "bytes text": _in(_message, "message_content.message_text", b"Plan"),
    "long text": _in(_message, "message_content.message_text", LONG),
    "no agent field": _in(_message, "extend_info", {}),
    "no extend_info": _in(_message, "extend_info", KeyError),
    "number agent": _in(_message, "extend_info.candidate_agent_ids", [7]),
    "agents are a text": _in(_message, "extend_info.candidate_agent_ids", "agent"),
    "empty agent_scope": _agent_scope({"agent_ids": []}),
    "agent_scope is a text": _agent_scope("agent"),
}
RUN_EDITS = {
    "status": _in(_run, "status", 7),
    "transcript": _in(_run, "transcript", "text"),
    "no transcript": _in(_run, "transcript", KeyError),
    "ISO updated_at": _in(_run, "updated_at", "2026-12-20T10:00:00Z"),
    "number updated_at": _in(_run, "updated_at", 1797917161),
    "tool_batches": _in(_run, "tool_batches", "text"),
    "batch entries": _in(_run, "tool_batches.0.entries", 7),
    "no final id": _in(_run, "proposed_final_message_id", None),
    "no final message": _in(_run, "proposed_final_message_id", "gone"),
    "bytes reply": _in(_final, "content.0.text", b"Reply"),
    "long reply": _in(_final, "content.0.text", LONG),
    "reply without a time": _in(_final, "created_at", KeyError),
}


async def _unreadable_request(
    start, caplog, edit: Callable[[ReleasedStore], None], *, message_read: bool
) -> None:
    store = ReleasedStore().grow("done", 25)
    body = _request(store, "done", BROKEN)
    prompt = body["text"]
    session = store.session("done")
    entry = session["requests"][BROKEN]
    edit(store)
    rig = await start(store)
    (line,) = _lines(caplog, "released_session_unreadable")
    assert line.levelno == logging.ERROR
    assert (line.session_id, line.stored_id, line.requests) == (
        session["session_id"],
        str(session["_id"]),
        1,
    )
    path = f"/sessions/{session['session_id']}"
    async with rig.client() as client:
        for name in store.ids.keys() - {"done"}:
            await _reads_as_released(rig, client, store, name)
        got = await _get(client, path)
        history = got["history"]
        assert [e["client_request_id"] for e in history] == [
            r["client_request_id"] for r in session["requests"]
        ]
        broken = history.pop(BROKEN)
        assert {e["state"] for e in history} == {"completed"}
        assert all(e["reply"] and e["text"] for e in history)
        assert broken == {
            "client_request_id": entry["client_request_id"],
            "step_id": entry["client_request_id"],
            "text": prompt if message_read else "",
            "sent_at": broken["sent_at"],
            "agent_id": store.agent_id if message_read else None,
            "agent_name": "Travel agent" if message_read else None,
            **_failed(UNREADABLE),
            "reply_files": [],
            "question": None,
        }
        assert utc(broken["sent_at"]) == utc(entry["sent_at"])
        # A Step without an agent adds none.
        assert [a["agent_id"] for a in got["agents"]] == [store.agent_id]
        record = await _get(client, f"{path}/record")
        assert [a["agent_id"] for a in record["agents"]] == [store.agent_id]
        listed = (await _get(client, "/sessions"))["sessions"]
        assert len(listed) == len(store.ids)
        steps = (await _get(client, f"{path}/steps"))["steps"]
        assert utc(steps[BROKEN]["finished_at"]) == utc(entry["sent_at"])
        await _get(client, f"{path}/steps/{entry['client_request_id']}")
        frames = await _stream(rig, session["session_id"], 25, closed=False)
        assert frames[BROKEN]["error"] == _error(UNREADABLE)
        # It never runs again.
        status, answer = await _post(client, body)
        if message_read:
            assert (status, answer["state"]) == (200, "failed")
        else:
            assert (status, answer) == CONFLICT
        assert rig.stub.requests == []
        await _new_request_runs(rig, client, session["session_id"])


@pytest.mark.parametrize("edit", MESSAGE_EDITS.values(), ids=MESSAGE_EDITS)
async def test_a_message_that_cannot_be_read(start, caplog, edit):
    await _unreadable_request(start, caplog, edit, message_read=False)


@pytest.mark.parametrize("edit", RUN_EDITS.values(), ids=RUN_EDITS)
async def test_a_run_that_cannot_be_read(start, caplog, edit):
    await _unreadable_request(start, caplog, edit, message_read=True)


async def test_each_page_with_unreadable_requests_is_logged_once(start, caplog):
    store = ReleasedStore().grow("done", 25)
    for index in (0, 3, 21):
        store.remove("room_user_messages", store.message("done", index))
    await start(store)
    lines = _lines(caplog, "released_session_unreadable")
    assert [line.requests for line in lines] == [2, 1]


def _result(store: ReleasedStore, name: str) -> Doc:
    return store.run(name)["tool_batches"][0]["entries"][0]["buffered_terminal_result"]


NOTICE = {
    "kind": "session_notice",
    "notice_id": "n",
    "code": "c",
    "content": "a notice, not a message",
}
HEALTHY = {
    "long tool text": _in(
        partial(_result, name="failed"),
        "content",
        [{"kind": "text", "text": LONG}],
    ),
    "long tool error": _in(partial(_result, name="failed"), "error_message", LONG),
    "only a data part": _in(
        partial(_result, name="failed"), "content", [{"kind": "data", "data": {}}]
    ),
    "a notice in the transcript": lambda store: store.run("failed")[
        "transcript"
    ].append(NOTICE),
}


@pytest.mark.parametrize("edit", HEALTHY.values(), ids=HEALTHY)
async def test_a_failed_run_is_read_whatever_its_agent_sent(start, caplog, edit):
    store = ReleasedStore()
    edit(store)
    rig = await start(store)
    async with rig.client() as client:
        await _reads_as_released(rig, client, store, "failed")
    assert _lines(caplog, "released_session_unreadable") == []


async def test_a_final_reply_among_other_parts(start, caplog):
    """Only the text parts of the final message are the reply."""
    store = ReleasedStore()
    run = store.run("done")
    run["transcript"].insert(0, NOTICE)
    (final,) = [
        m
        for m in run["transcript"]
        if m.get("message_id") == run["proposed_final_message_id"]
    ]
    final["content"].insert(0, {"kind": "data", "data": {"a": 1}})
    rig = await start(store)
    async with rig.client() as client:
        await _reads_as_released(rig, client, store, "done")
    assert _lines(caplog, "released_session_unreadable") == []


@pytest.mark.parametrize(
    "agents", [KeyError, "text", ["agent"], "number", {"other-agent": "Other"}], ids=str
)
async def test_a_room_without_the_agents_name(start, caplog, agents):
    store = ReleasedStore()
    if agents == "number":
        agents = {store.agent_id: 7}
    _in(lambda s: s.room("done"), "room_agent_set", agents)(store)
    rig = await start(store)
    async with rig.client() as client:
        got = await _get(client, f"/sessions/{store.ids['done']}")
    expected = _expected(store, "done")
    for entry in (*expected["history"], *expected["agents"]):
        entry["agent_name" if "agent_name" in entry else "name"] = None
    _same(got, expected)
    assert _lines(caplog, "released_session_unreadable") == []


def _twice(field: str) -> Callable[[ReleasedStore], None]:
    def edit(store: ReleasedStore) -> None:
        requests = store.session("done")["requests"]
        requests[21][field] = requests[2][field]

    return edit


def _done(store: ReleasedStore) -> Doc:
    return store.session("done")


SESSION_EDITS = {
    "no opened_at": _in(_done, "opened_at", KeyError),
    "text opened_at": _in(_done, "opened_at", "2026-12-20T10:00:00Z"),
    "unknown status": _in(_done, "status", "paused"),
    "requests is a text": _in(_done, "requests", "text"),
    "requests is null": _in(_done, "requests", None),
    "last request without a time": _in(_done, "requests.24.sent_at", KeyError),
    "request id twice": _twice("client_request_id"),
    "message id twice": _twice("user_message_id"),
}


@pytest.mark.parametrize("edit", SESSION_EDITS.values(), ids=SESSION_EDITS)
async def test_a_session_record_that_cannot_be_read(start, mongo, caplog, edit):
    store = ReleasedStore().grow("done", 25)
    edit(store)
    session = store.session("done")
    rig = await start(store)
    (line,) = _lines(caplog, "released_session_unreadable")
    assert (line.session_id, line.stored_id, line.requests) == (
        session["session_id"],
        str(session["_id"]),
        None,
    )
    rows = await dump(mongo, *CORE, MARKERS)
    assert session["session_id"] not in str({name: rows[name] for name in CORE})
    (marker,) = rows[MARKERS]
    assert marker["last_id"] == max(row["_id"] for row in store.rows["sessions"])
    async with rig.client() as client:
        response = await client.get(f"/sessions/{session['session_id']}")
        assert response.status_code == 404
        for name in store.ids.keys() - {"done"}:
            await _reads_as_released(rig, client, store, name)
        await rig.restart()
        assert len(_lines(caplog, "released_session_unreadable")) == 1


async def test_a_session_whose_id_cannot_be_read(start, mongo, caplog):
    store = ReleasedStore().keep("done", "failed")
    store.session("done")["session_id"] = {"$no": "text"}
    await start(store)
    (line,) = _lines(caplog, "released_session_unreadable")
    assert (line.session_id, line.requests) == ("invalid", None)
    rows = (await dump(mongo, "core_sessions"))["core_sessions"]
    assert [row["session_id"] for row in rows] == [store.ids["failed"]]


# -- the rows of the mapping that no fixture has ---------------------------------


def _no_run(store: ReleasedStore) -> None:
    store.remove("orchestrator_runs", store.run("spaces"))


def _never_ran(info: Doc) -> Callable[[ReleasedStore], None]:
    """A request recorded with the first write of its message alone."""

    def edit(store: ReleasedStore) -> None:
        _no_run(store)
        scope = {"kind": "agents", "agent_ids": [store.agent_id]}
        store.message("spaces")["extend_info"] = {"agent_scope": scope, **info}

    return edit


def _status(status: str, **fields: Any) -> Callable[[ReleasedStore], None]:
    return lambda store: store.run("spaces").update(status=status, **fields)


def _rejected(code: str) -> Callable[[ReleasedStore], None]:
    def edit(store: ReleasedStore) -> None:
        _status("canceled", cancellation_cause="user_requested")(store)
        _result(store, "spaces")["error_message"] = code

    return edit


def _final_text(*texts: str) -> Callable[[ReleasedStore], None]:
    def edit(store: ReleasedStore) -> None:
        run = store.run("spaces")
        for message in run["transcript"]:
            if message.get("message_id") == run["proposed_final_message_id"]:
                message["content"] = [{"kind": "text", "text": t} for t in texts]

    return edit


NOT_STARTED = {"state": "failed", "reason": "run_not_started"}
MAPPING: dict[str, tuple[Callable[[ReleasedStore], None], Doc]] = {
    "budget": (
        _status("budget_exhausted"),
        {"state": "failed", "reason": "budget_exhausted"},
    ),
    "canceled": (
        _status("canceled", cancellation_cause="user_requested"),
        {"state": "failed", "reason": "canceled:user_requested", "error": None},
    ),
    "shutdown": (
        _status("canceled", cancellation_cause="shutdown"),
        {"state": "failed", "reason": "canceled:shutdown", "error": None},
    ),
    "queued": (_status("queued"), {"state": "failed", "reason": "interrupted"}),
    "no Run": (_no_run, NOT_STARTED),
    "agent_scope alone": (_never_ran({}), NOT_STARTED),
    "empty candidates": (_never_ran({"candidate_agent_ids": []}), NOT_STARTED),
    "null candidates": (_never_ran({"candidate_agent_ids": None}), NOT_STARTED),
    "rejected": (
        _rejected("canonical_hitl_canceled"),
        {"state": "rejected", "reason": None, "error": None},
    ),
    "empty reply": (
        _final_text(" \n"),
        {"state": "completed", "reason": None, "reply": None},
    ),
    "no reply part": (
        _final_text(),
        {"state": "completed", "reason": None, "reply": None},
    ),
    "two parts": (
        _final_text(" One, ", "two.\n"),
        {"state": "completed", "reason": None, "reply": "One, two."},
    ),
}


@pytest.mark.parametrize(("edit", "expected"), MAPPING.values(), ids=MAPPING)
async def test_a_run_no_fixture_has(start, caplog, edit, expected):
    store = ReleasedStore().keep("spaces")
    body = _request(store, "spaces")
    edit(store)
    rig = await start(store)
    async with rig.client() as client:
        read = await _get(client, f"/sessions/{store.ids['spaces']}")
        (entry,) = read["history"]
        # Also of a request that never ran, whose agent v0.4.10 did not list.
        assert [agent["agent_id"] for agent in read["agents"]] == [store.agent_id]
        assert {key: entry[key] for key in expected} == expected
        assert (entry["text"], entry["agent_id"]) == (body["text"], store.agent_id)
        assert entry["agent_name"] == "Travel agent"
        if expected["state"] != "completed":
            assert entry["reply"] is None
        status, receipt = await _post(client, body)
        assert (status, receipt["state"]) == (200, expected["state"])
    assert rig.stub.requests == []
    assert _lines(caplog, "released_session_unreadable") == []


async def test_when_a_copied_step_ended(start, mongo):
    store = ReleasedStore()
    _no_run(store)
    await start(store)
    rows = await dump(mongo, "core_steps", "core_events")
    ended = {row["step_id"]: utc(row["finished_at"]) for row in rows["core_steps"]}
    run = store.run("done")
    (final,) = [
        m
        for m in run["transcript"]
        if m.get("message_id") == run["proposed_final_message_id"]
    ]
    assert ended["done-open"] == utc(final["created_at"])
    assert ended["failed-open"] == utc(store.run("failed")["updated_at"])
    assert ended["rejected-open"] == utc(store.run("rejected")["updated_at"])
    assert ended["spaces-open"] == utc(
        store.session("spaces")["requests"][0]["sent_at"]
    )
    copied_at = ended["killed-open"]
    assert copied_at.microsecond % 1000 == 0
    (event,) = [e for e in rows["core_events"] if e["step_id"] == "killed-open"]
    assert abs(copied_at - utc(event["at"])) < timedelta(seconds=5)
    assert utc(event["data"]["at"]) == copied_at


@pytest.mark.parametrize("status", ["canceled", "running"])
async def test_the_last_request_of_a_closed_session(start, status):
    store = ReleasedStore()
    for index in (0, 1):
        store.run("done", index).update(
            status=status, cancellation_cause="user_requested"
        )
        result = store.run("done", index)["tool_batches"][0]["entries"][0]
        result["buffered_terminal_result"]["error_message"] = "hitl_canceled"
    _done(store).update(status="closed", closed_at=_done(store)["last_activity_at"])
    rig = await start(store)
    async with rig.client() as client:
        got = await _get(client, f"/sessions/{store.ids['done']}")
    first = "rejected" if status == "canceled" else "failed"
    assert [entry["state"] for entry in got["history"]] == [first, "closed"]
    assert [entry["error"] for entry in got["history"]][1] is None


# -- logs ------------------------------------------------------------------------


async def test_no_log_holds_what_was_said(start, caplog):
    caplog.set_level(logging.INFO)
    store = ReleasedStore()
    store.remove("room_user_messages", store.message("done", 1))
    store.run("spaces")["transcript"] = "a hushhush transcript"
    store.run("file")["status"] = ["a hushhush status"]
    for name, session_id in (("failed", "My hushhush trip"), ("answered", "two words")):
        store.session(name)["session_id"] = store.ids[name] = session_id
        store.session(name)["status"] = "a hushhush word"
    said = {"hushhush", "two words", "Kyoto", store.client_label, "Travel agent"}
    for row in store.rows["room_user_messages"]:
        said.add(row["message_content"]["message_text"].strip())
    for row in store.rows["sessions"]:
        said.add(row["title"])
    for answer in store.answers.values():
        said |= {entry["reply"] for entry in answer["history"] if entry["reply"]}
    await start(store)
    lines = _lines(caplog, "released_session_unreadable")
    assert len(lines) == 5
    assert [line.session_id for line in lines].count("invalid") == 2
    formatter = StructuredFormatter(output_format="json", environment="test")
    output = "\n".join(
        [caplog.text]
        + [formatter.format(record) for record in caplog.records]
        + [
            json.dumps(vars(record), default=str)
            for record in caplog.records
            if "released" in record.getMessage()
        ]
    )
    assert not [text for text in said if text in output]


# -- pages -----------------------------------------------------------------------

OLD_AND_COPIED = {
    "sessions",
    "rooms",
    "room_user_messages",
    "orchestrator_runs",
    "core_sessions",
    "core_steps",
}


async def test_the_copy_reads_in_pages(make_rig, mongo, small_pages):
    store = ReleasedStore().keep("failed", "done", "spaces", "file", "closed")
    store.grow("spaces", 3).grow("file", 4)
    await store.load(mongo)
    await ensure_step_path_indexes(mongo)
    watched = Watched(mongo)
    rig = await make_rig(mongo=watched)
    calls = [call for call in watched.calls if call[0] in OLD_AND_COPIED]
    finds = [kwargs for _name, method, _args, kwargs in calls if method == "find"]
    assert finds
    assert all(0 < kwargs.get("limit", 0) <= 2 for kwargs in finds)
    records = [name for name, method, *_ in calls if method == "find_one"]
    assert records.count("sessions") == len(store.ids)
    async with rig.client() as client:
        for name, session_id in store.ids.items():
            history = (await _get(client, f"/sessions/{session_id}"))["history"]
            assert [e["client_request_id"] for e in history] == [
                r["client_request_id"] for r in store.session(name)["requests"]
            ]
        assert len((await _get(client, "/sessions"))["sessions"]) == len(store.ids)


async def test_a_session_copied_before_its_marker_is_skipped(start, mongo, store):
    """The marker is stored after the page: a crash between the two."""
    rig = await start(store)
    first = await dump(mongo, *CORE)
    markers = mongo.collection(MARKERS)
    assert await markers.update_one(
        {"_id": migration.MARKER_ID}, {"$set": {"last_id": ObjectId("0" * 24)}}
    )
    await rig.restart()
    assert await dump(mongo, *CORE) == first
    assert deepcopy(first)["core_sessions"]


# -- the deletion ----------------------------------------------------------------

NOT_COPIED = "released_session_not_copied"
DELETED = "released_sessions_deleted"


async def _upgrade(rig: StepRig, mongo) -> None:
    """The next start: the copy, then the deletion."""
    await rig.restart()
    await delete_released_sessions(mongo)


async def _only_chat_is_left(mongo, chat: dict[str, list[Doc]]) -> None:
    left = await dump(mongo, *OLD, *chat)
    assert {name: left[name] for name in OLD} == {name: [] for name in OLD}
    assert {name: left[name] for name in chat} == chat


async def test_the_copied_sessions_and_the_chat_stay(start, mongo, store, caplog):
    caplog.set_level(logging.INFO)
    chat = await add_chat(mongo)
    rig = await start(store.fill())
    new = await dump(mongo, *CORE, MARKERS)
    before = await dump(mongo, *OLD, *SHARED)
    assert all(before.values())
    assert _lines(caplog, DELETED) == []
    await delete_released_sessions(mongo)
    await _only_chat_is_left(mongo, chat)
    assert await dump(mongo, *CORE, MARKERS) == new
    assert _lines(caplog, NOT_COPIED) == []
    (line,) = _lines(caplog, DELETED)
    assert (line.levelno, line.sessions) == (logging.INFO, 14)
    # Also after the next start.
    for _ in range(2):
        async with rig.client() as client:
            for name in store.ids:
                await _reads_as_released(rig, client, store, name)
        await _upgrade(rig, mongo)


async def test_the_deletion_touches_no_other_collection(make_rig, mongo, store):
    await store.fill().load(mongo)
    watched = Watched(mongo)
    await make_rig(mongo=watched)
    watched.begin()
    await delete_released_sessions(watched)
    calls = [(name, method) for name, method, *_ in watched.calls]
    assert not {method for _name, method in calls} & WRITES
    assert {name for name, method in calls if method == "delete_many"} == set(SHARED)
    dropped = [name for name, method in calls if method == "drop"]
    assert sorted(dropped) == sorted(OLD)
    # What is still there tells the next start what is left to do.
    assert dropped[-1] == "sessions"
    deleted = [name for name, method in calls if method == "delete_many"]
    assert deleted[-1] == "rooms"


def _uncopied(store: ReleasedStore) -> set[tuple[str, str]]:
    """Make four Sessions that the copy leaves out; the ids the log has for them."""
    store.session("done")["status"] = "paused"
    store.session("failed")["requests"] = []
    del store.session("spaces")["owner_user_id"]
    row = store.session("killed")
    row["session_id"] = {"$no": "text"}
    named = {
        (store.ids[name], str(store.session(name)["_id"]))
        for name in ("done", "failed", "spaces")
    }
    return named | {("invalid", str(row["_id"]))}


@pytest.mark.parametrize("by_0_5_0", [False, True], ids=["one start", "from 0.5.0"])
async def test_a_session_that_was_not_copied_is_named(
    start, mongo, store, caplog, by_0_5_0
):
    caplog.set_level(logging.INFO)
    chat = await add_chat(mongo)
    named = _uncopied(store)
    rig = await start(store.fill())
    if by_0_5_0:
        # The marker is past them: the copy of this start does not see them.
        caplog.clear()
        await rig.restart()
        assert _lines(caplog, "released_session_unreadable") == []
    await delete_released_sessions(mongo)
    lines = _lines(caplog, NOT_COPIED)
    assert len(lines) == 4
    assert {(line.session_id, line.stored_id) for line in lines} == named
    assert {line.levelno for line in lines} == {logging.ERROR}
    (line,) = _lines(caplog, DELETED)
    assert line.sessions == 14
    await _only_chat_is_left(mongo, chat)
    # An id and nothing that was said.
    formatter = StructuredFormatter(output_format="json", environment="test")
    output = "".join(formatter.format(record) for record in [*lines, line])
    assert store.client_label not in output
    assert not [
        row["title"] for row in store.rows["sessions"] if row["title"] in output
    ]


async def test_a_session_deleted_before_the_deletion(start, mongo, store, caplog):
    chat = await add_chat(mongo)
    rig = await start(store.fill())
    session_id = store.ids["done"]
    async with rig.client() as client:
        deleted = await client.delete(f"/sessions/{session_id}/record")
        assert deleted.status_code == 200, deleted.text
        assert len(await mongo.collection("sessions").find({})) == 14
        for _ in range(2):
            await _upgrade(rig, mongo)
            await _only_chat_is_left(mongo, chat)
            gone = await client.get(f"/sessions/{session_id}")
            assert gone.status_code == 404
    (line,) = _lines(caplog, NOT_COPIED)
    assert line.session_id == session_id


async def test_a_start_after_a_deletion_that_failed_at_any_point(
    make_rig, mongo, small_pages, caplog
):
    """Every read, delete and drop fails once: the start fails with nothing deleted
    that the log does not name, and the next start goes on."""
    caplog.set_level(logging.INFO)
    store = ReleasedStore().keep("done", "failed", "spaces", "killed", "closed")
    named = _uncopied(store)
    chat = await add_chat(mongo)
    await store.fill().load(mongo)
    watched = Watched(mongo)
    rig = await make_rig(mongo=watched)
    new = await dump(mongo, *CORE, MARKERS)
    old = await dump(mongo, *store.rows)

    def names() -> set[tuple[str, str]]:
        lines = _lines(caplog, NOT_COPIED)
        return {(line.session_id, line.stored_id) for line in lines}

    watched.begin()
    await delete_released_sessions(watched)
    total = len(watched.calls)
    assert total > len(OLD) + len(SHARED)
    for fail_at in range(1, total + 1):
        await store.load(mongo)
        assert await dump(mongo, *store.rows) == old
        caplog.clear()
        watched.begin(fail_at=fail_at, error=AutoReconnect("lost"))
        with pytest.raises(AutoReconnect):
            await delete_released_sessions(watched)
        if await dump(mongo, *store.rows) != old:
            assert names() == named
        assert _lines(caplog, DELETED) == []
        watched.begin()
        await _upgrade(rig, watched)
        assert names() == named
        (line,) = _lines(caplog, DELETED)
        assert line.sessions == 5
        await _only_chat_is_left(mongo, chat)
        assert await dump(mongo, *CORE, MARKERS) == new


async def test_a_second_deletion_does_nothing(start, mongo, store, caplog):
    caplog.set_level(logging.INFO)
    chat = await add_chat(mongo)
    rig = await start(store.fill())
    new = await dump(mongo, *CORE, MARKERS)
    await delete_released_sessions(mongo)
    caplog.clear()
    await _upgrade(rig, mongo)
    await _only_chat_is_left(mongo, chat)
    assert await dump(mongo, *CORE, MARKERS) == new
    assert _lines(caplog, NOT_COPIED) == _lines(caplog, DELETED) == []


async def test_the_deletion_on_a_new_install(make_rig, mongo, caplog):
    caplog.set_level(logging.INFO)
    await make_rig(mongo=mongo)
    await delete_released_sessions(mongo)
    rows = await dump(mongo, *OLD, *SHARED, *CORE, MARKERS)
    assert not any(rows.values())
    assert _lines(caplog, NOT_COPIED) == _lines(caplog, DELETED) == []


async def test_a_session_opened_after_the_deletion(start, mongo, store, caplog):
    """0.4.10 may run on this database: its new Session is copied, then deleted."""
    caplog.set_level(logging.INFO)
    chat = await add_chat(mongo)
    rig = await start(store)
    await delete_released_sessions(mongo)
    known = {id(row) for rows in store.rows.values() for row in rows}
    session_id = store.add_session("back")
    for name, rows in store.rows.items():
        rows[:] = [row for row in rows if id(row) not in known]
        assert len(rows) == (name not in {"room_agent_messages", "room_events"})
    await store.load(mongo)
    caplog.clear()
    await _upgrade(rig, mongo)
    await _only_chat_is_left(mongo, chat)
    async with rig.client() as client:
        got = await _get(client, f"/sessions/{session_id}")
        assert [e["client_request_id"] for e in got["history"]] == ["back-open"]
        assert len((await _get(client, "/sessions"))["sessions"]) == len(store.ids)
    assert _lines(caplog, NOT_COPIED) == []
    (line,) = _lines(caplog, DELETED)
    assert line.sessions == 1


async def test_the_deletion_reads_in_pages(make_rig, mongo, store, small_pages, caplog):
    chat = await add_chat(mongo)
    named = _uncopied(store)
    await store.fill().load(mongo)
    watched = Watched(mongo)
    await make_rig(mongo=watched)
    watched.begin()
    await delete_released_sessions(watched)
    await _only_chat_is_left(mongo, chat)
    lines = _lines(caplog, NOT_COPIED)
    assert len(lines) == 4
    assert {(line.session_id, line.stored_id) for line in lines} == named
    finds = [
        kwargs for _name, method, _args, kwargs in watched.calls if method == "find"
    ]
    # 14 Sessions, with one look at the records for each page, and 16 rooms.
    assert len(finds) >= 7 + 7 + 8
    assert all(0 < kwargs.get("limit", 0) <= 2 for kwargs in finds)


async def test_a_clerk_session_keeps_everything(start, mongo, store, caplog):
    """The old records of the other Sessions stay too, at every start."""
    caplog.set_level(logging.INFO)
    chat = await add_chat(mongo)
    store.session("closed")["owner_user_id"] = "user_2clerk"
    store.session("failed")["requests"] = []
    rig = await start(store.fill())
    everything = [*OLD, *chat, *CORE, MARKERS]
    before = await dump(mongo, *everything)
    assert len(before["sessions"]) == 14
    await delete_released_sessions(mongo)
    assert await dump(mongo, *everything) == before
    await _upgrade(rig, mongo)
    assert await dump(mongo, *everything) == before
    assert _lines(caplog, NOT_COPIED) == _lines(caplog, DELETED) == []
    async with rig.client() as client:
        for name in store.ids.keys() - {"closed", "failed"}:
            await _reads_as_released(rig, client, store, name)
