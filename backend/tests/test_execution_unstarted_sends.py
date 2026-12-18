"""The sweep that fails accepted sends whose Run never started."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from common.dto import ProcessingStatusEvent, RunEventNotification
from common.dto.turn_lifecycle import RunStartedPayload
from delivery.config import DEFAULT_TERMINAL_PROCESSING_STATUSES
from delivery.room_events import MongoRoomEventStore, _room_event_doc
from delivery.translator import to_sse_frame
from execution.events import START_FAILED_DETAILS
from execution.repository.user_message_runs import UserMessageRunReader
from execution.unstarted_sends import UnstartedSendSweep

NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)


def _accepted(
    message_id: str,
    *,
    age: timedelta,
    conversation_id: str = "conv-1",
) -> dict[str, Any]:
    return {
        "room_event_id": f"evt-{message_id}",
        "conversation_id": conversation_id,
        "ts": (NOW - age).isoformat(),
        "payload_public": {
            "status": "processing",
            "message_id": message_id,
            "related_message_id": f"root-{message_id}",
            "client_request_id": f"cr-{message_id}",
        },
    }


class FakeSendLog:
    def __init__(self, records: list[dict[str, Any]]) -> None:
        self.records = sorted(records, key=lambda r: (r["ts"], r["room_event_id"]))
        self.statuses: dict[tuple[str, str], set[str]] = {}
        self.pages: list[tuple[str, str] | None] = []
        # Sends whose turn logged a ``run_started`` frame, and each question.
        self.run_started: set[tuple[str, str]] = set()
        self.run_started_calls: list[tuple[str, str]] = []

    async def list_accepted_sends(self, *, oldest, newest, after=None, limit=200):
        self.pages.append(after)
        page = [
            r
            for r in self.records
            if oldest.isoformat() <= r["ts"] <= newest.isoformat()
            and (after is None or (r["ts"], r["room_event_id"]) > after)
        ]
        return page[:limit]

    async def has_status(self, conversation_id, message_id, statuses) -> bool:
        logged = self.statuses.get((conversation_id, message_id), set())
        return bool(logged & set(statuses))

    async def has_run_started(self, conversation_id, message_id) -> bool:
        self.run_started_calls.append((conversation_id, message_id))
        return (conversation_id, message_id) in self.run_started


class FakeRuns:
    def __init__(self, with_run: set[str] | None = None) -> None:
        self.with_run = with_run or set()
        self.error: Exception | None = None

    async def has_run(self, conversation_id: str, user_message_id: str) -> bool:
        if self.error is not None and user_message_id == "msg-broken":
            raise self.error
        return user_message_id in self.with_run


class FakeHolds:
    """The Steps whose wait for the owner is not finished, by message."""

    def __init__(self, unfinished: set[str] | None = None) -> None:
        self.unfinished = unfinished or set()
        self.asked: list[str] = []
        self.error: Exception | None = None

    async def has_unfinished_hold(self, user_message_id: str) -> bool:
        self.asked.append(user_message_id)
        if self.error is not None:
            raise self.error
        return user_message_id in self.unfinished


class FakePublisher:
    def __init__(self) -> None:
        self.events: list[ProcessingStatusEvent] = []

    async def emit(self, event) -> bool:
        self.events.append(event)
        return True


class PassThroughResolver:
    async def resolve_client_request_id(self, message_id, client_request_id):
        return client_request_id


def _sweep(
    log: FakeSendLog,
    runs: FakeRuns | None = None,
    *,
    pending: set[str] | None = None,
    page_size: int = 200,
    holds: FakeHolds | None = None,
) -> tuple[UnstartedSendSweep, FakePublisher]:
    publisher = FakePublisher()
    sweep = UnstartedSendSweep(
        sends=log,
        runs=runs or FakeRuns(),
        holds=holds or FakeHolds(),
        event_publisher=publisher,
        client_request_id_resolver=PassThroughResolver(),
        is_orchestration_pending=lambda message_id: message_id in (pending or set()),
        terminal_statuses=DEFAULT_TERMINAL_PROCESSING_STATUSES,
        page_size=page_size,
        now=lambda: NOW,
    )
    return sweep, publisher


@pytest.mark.asyncio
async def test_send_without_run_or_terminal_status_is_failed():
    log = FakeSendLog([_accepted("msg-1", age=timedelta(minutes=30))])
    sweep, publisher = _sweep(log)

    assert await sweep.sweep() == 1

    [event] = publisher.events
    assert event.conversation_id == "conv-1"
    assert event.message_id == "msg-1"
    assert event.status == "failed"
    assert event.related_message_id == "root-msg-1"
    assert event.client_request_id == "cr-msg-1"
    assert event.details == {"message": START_FAILED_DETAILS}


@pytest.mark.asyncio
async def test_a_waiting_step_is_left_alone():
    """The owner may answer after hours, and an ending logs its own status."""
    log = FakeSendLog(
        [
            _accepted("msg-waiting", age=timedelta(minutes=30)),
            _accepted("msg-done", age=timedelta(minutes=30)),
            _accepted("msg-lost", age=timedelta(minutes=30)),
        ]
    )
    log.statuses[("conv-1", "msg-done")] = {"completed"}
    holds = FakeHolds({"msg-waiting"})
    sweep, publisher = _sweep(log, holds=holds)

    assert await sweep.sweep() == 1

    assert [event.message_id for event in publisher.events] == ["msg-lost"]
    # Last, so only a send that would otherwise fail pays for the read.
    assert sorted(holds.asked) == ["msg-lost", "msg-waiting"]


@pytest.mark.asyncio
async def test_a_send_whose_wait_cannot_be_read_is_not_failed(caplog):
    holds = FakeHolds()
    holds.error = RuntimeError("store down")
    sweep, publisher = _sweep(
        FakeSendLog([_accepted("msg-1", age=timedelta(minutes=30))]), holds=holds
    )

    assert await sweep.sweep() == 0

    assert publisher.events == []
    assert "unstarted_send_check_failed" in [r.getMessage() for r in caplog.records]


@pytest.mark.asyncio
async def test_sends_with_a_run_or_terminal_status_are_left_alone():
    log = FakeSendLog(
        [
            _accepted("msg-run", age=timedelta(minutes=30)),
            _accepted("msg-done", age=timedelta(minutes=30)),
            _accepted("msg-failed", age=timedelta(minutes=30)),
        ]
    )
    log.statuses[("conv-1", "msg-done")] = {"completed"}
    # A send already failed, by a start failure or an earlier sweep.
    log.statuses[("conv-1", "msg-failed")] = {"failed"}
    sweep, publisher = _sweep(log, FakeRuns(with_run={"msg-run"}))

    assert await sweep.sweep() == 0
    assert publisher.events == []


@pytest.mark.asyncio
async def test_window_skips_recent_and_day_old_sends():
    log = FakeSendLog(
        [
            _accepted("msg-recent", age=timedelta(minutes=5)),
            _accepted("msg-old", age=timedelta(days=1, minutes=1)),
            _accepted("msg-due", age=timedelta(hours=3)),
        ]
    )
    sweep, publisher = _sweep(log)

    assert await sweep.sweep() == 1
    assert [event.message_id for event in publisher.events] == ["msg-due"]


@pytest.mark.asyncio
async def test_send_still_orchestrating_in_this_process_is_skipped():
    log = FakeSendLog([_accepted("msg-1", age=timedelta(minutes=30))])
    sweep, publisher = _sweep(log, pending={"msg-1"})

    assert await sweep.sweep() == 0
    assert publisher.events == []


@pytest.mark.asyncio
async def test_sweep_pages_through_every_send_in_the_window():
    log = FakeSendLog(
        [_accepted(f"msg-{i}", age=timedelta(minutes=20 + i)) for i in range(5)]
    )
    sweep, publisher = _sweep(log, page_size=2)

    assert await sweep.sweep() == 5
    assert len(publisher.events) == 5
    # Pages of 2, 2 and 1; each later page starts after the last record.
    assert len(log.pages) == 3
    assert log.pages[0] is None


@pytest.mark.asyncio
async def test_failed_check_does_not_stop_the_sweep():
    log = FakeSendLog(
        [
            _accepted("msg-broken", age=timedelta(minutes=40)),
            _accepted("msg-1", age=timedelta(minutes=30)),
        ]
    )
    runs = FakeRuns()
    runs.error = RuntimeError("run store unavailable")
    sweep, publisher = _sweep(log, runs)

    assert await sweep.sweep() == 1
    assert [event.message_id for event in publisher.events] == ["msg-1"]


@pytest.mark.asyncio
async def test_a_send_whose_turn_logged_run_started_is_left_alone():
    log = FakeSendLog([_accepted("msg-1", age=timedelta(minutes=30))])
    log.run_started.add(("conv-1", "msg-1"))
    sweep, publisher = _sweep(log)

    assert await sweep.sweep() == 0
    assert publisher.events == []


@pytest.mark.asyncio
async def test_a_run_started_for_another_message_does_not_save_a_send():
    log = FakeSendLog(
        [
            _accepted("msg-1", age=timedelta(minutes=30)),
            _accepted("msg-2", age=timedelta(minutes=30), conversation_id="conv-2"),
        ]
    )
    log.run_started.add(("conv-1", "msg-other"))
    log.run_started.add(("conv-1", "msg-2"))
    sweep, publisher = _sweep(log)

    assert await sweep.sweep() == 2
    assert sorted(event.message_id for event in publisher.events) == [
        "msg-1",
        "msg-2",
    ]


@pytest.mark.asyncio
async def test_run_started_is_asked_last_and_only_for_a_send_that_would_fail():
    unstarted = _accepted("msg-1", age=timedelta(minutes=30))
    log = FakeSendLog(
        [
            unstarted,
            _accepted("msg-run", age=timedelta(minutes=30)),
            _accepted("msg-done", age=timedelta(minutes=30)),
            _accepted("msg-pending", age=timedelta(minutes=30)),
        ]
    )
    log.statuses[("conv-1", "msg-done")] = {"completed"}
    sweep, _ = _sweep(log, FakeRuns(with_run={"msg-run"}), pending={"msg-pending"})

    await sweep.sweep()

    assert log.run_started_calls == [("conv-1", "msg-1")]


@pytest.mark.asyncio
async def test_a_failed_run_started_check_skips_the_send_until_the_next_sweep():
    log = FakeSendLog([_accepted("msg-1", age=timedelta(minutes=30))])

    async def broken(conversation_id, message_id):
        raise RuntimeError("room events unavailable")

    log.has_run_started = broken
    sweep, publisher = _sweep(log)

    assert await sweep.sweep() == 0
    assert publisher.events == []


class _RecordingCollection:
    def __init__(self, result: Any = None) -> None:
        self.result = result
        self.calls: list[tuple[str, dict, dict]] = []

    async def find(self, query, **kwargs):
        self.calls.append(("find", query, kwargs))
        return self.result or []

    async def find_one(self, query, **kwargs):
        self.calls.append(("find_one", query, kwargs))
        return self.result

    async def create_index(self, keys, **kwargs):
        self.calls.append(("create_index", {"keys": keys}, kwargs))


class _RecordingMongo:
    def __init__(self, result: Any = None) -> None:
        self.collections: dict[str, _RecordingCollection] = {}
        self.result = result

    def collection(self, name: str) -> _RecordingCollection:
        return self.collections.setdefault(name, _RecordingCollection(self.result))


@pytest.mark.asyncio
async def test_store_lists_accepted_sends_by_time_after_the_cursor():
    mongo = _RecordingMongo(
        result=[
            {
                "_id": "evt-1",
                "room_id": "conv-1",
                "ts": "2026-11-18T11:00:00+00:00",
                "payload_public": {"status": "processing", "message_id": "msg-1"},
            }
        ]
    )
    store = MongoRoomEventStore(mongo=mongo)

    records = await store.list_accepted_sends(
        oldest=NOW - timedelta(days=1),
        newest=NOW,
        after=("2026-11-18T10:00:00+00:00", "evt-0"),
        limit=50,
    )

    [(_, query, kwargs)] = mongo.collections["room_events"].calls
    assert query == {
        "kind": "processing_status",
        "payload_public.status": "processing",
        "ts": {
            "$gte": (NOW - timedelta(days=1)).isoformat(),
            "$lte": NOW.isoformat(),
        },
        "$or": [
            {"ts": {"$gt": "2026-11-18T10:00:00+00:00"}},
            {"ts": "2026-11-18T10:00:00+00:00", "_id": {"$gt": "evt-0"}},
        ],
    }
    assert kwargs == {"sort": [("ts", 1), ("_id", 1)], "limit": 50}
    assert records == [
        {
            "room_event_id": "evt-1",
            "conversation_id": "conv-1",
            "ts": "2026-11-18T11:00:00+00:00",
            "payload_public": {"status": "processing", "message_id": "msg-1"},
        }
    ]


@pytest.mark.asyncio
async def test_store_checks_a_message_status_within_its_room():
    mongo = _RecordingMongo(result={"_id": "terminal"})
    store = MongoRoomEventStore(mongo=mongo)

    assert await store.has_status("conv-1", "msg-1", ["failed"]) is True
    [(_, query, _kwargs)] = mongo.collections["room_events"].calls
    assert query == {
        "room_id": "conv-1",
        "kind": "processing_status",
        "payload_public.message_id": "msg-1",
        "payload_public.status": {"$in": ["failed"]},
    }


def _run_started_query(conversation_id: str, message_id: str) -> dict:
    return {
        "room_id": conversation_id,
        "kind": "run_event",
        "payload_public.type": "run_started",
        "payload_public.payload.user_message_id": message_id,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("found", [{"_id": "evt-started"}, None])
async def test_store_looks_for_run_started_of_the_send_in_its_room(found):
    mongo = _RecordingMongo(result=found)
    store = MongoRoomEventStore(mongo=mongo)

    assert await store.has_run_started("conv-1", "msg-1") is (found is not None)
    [(op, query, kwargs)] = mongo.collections["room_events"].calls
    assert op == "find_one"
    assert query == _run_started_query("conv-1", "msg-1")
    assert kwargs == {"projection": {"_id": 1}}


def _matches(doc: dict[str, Any], query: dict[str, Any]) -> bool:
    """Equality on dotted paths, the only operator the query uses."""
    for path, condition in query.items():
        assert not isinstance(condition, dict), condition
        value: Any = doc
        for part in path.split("."):
            value = value.get(part) if isinstance(value, dict) else None
        if value != condition:
            return False
    return True


def _run_started_doc(started_at: datetime) -> dict[str, Any]:
    """The ``room_events`` document the publisher writes for ``run_started``."""
    event = RunEventNotification(
        conversation_id="conv-1",
        event_id="evt-run-1",
        run_id="turn-1",
        seq=0,
        run_event_type="run_started",
        payload=RunStartedPayload(
            hybro_turn_id="turn-1",
            user_message_id="msg-1",
            started_at=started_at,
            mode="passthrough",
        ),
        correlation_id="turn-1",
    )
    frame = to_sse_frame(event, timestamp=started_at)
    return _room_event_doc(
        _id="evt-1",
        conversation_id=event.conversation_id,
        kind=frame["type"],
        payload_public=dict(frame["data"]),
        event_id=event.event_id,
        parent_event_id=None,
        run_id=event.run_id,
        persist_state="settled",
        ts=started_at,
    )


class _MatchingCollection:
    """A ``room_events`` collection whose ``find_one`` evaluates the query."""

    def __init__(self, docs: list[dict[str, Any]]) -> None:
        self.docs = docs
        self.found: list[dict[str, Any] | None] = []

    async def find_one(self, query, **kwargs):
        doc = next((doc for doc in self.docs if _matches(doc, query)), None)
        self.found.append(doc)
        return doc


class _MatchingMongo:
    def __init__(self, docs: list[dict[str, Any]]) -> None:
        self.events = _MatchingCollection(docs)

    def collection(self, name: str) -> Any:
        return self.events if name == "room_events" else _RecordingCollection()


class _StoreBackedSendLog(FakeSendLog):
    """Asks the real store's ``run_started`` query over stored documents."""

    def __init__(self, records, docs) -> None:
        super().__init__(records)
        mongo = _MatchingMongo(docs)
        self.store_events = mongo.events
        self.store = MongoRoomEventStore(mongo=mongo)

    async def has_run_started(self, *args, **kwargs) -> bool:
        return await self.store.has_run_started(*args, **kwargs)


@pytest.mark.asyncio
async def test_a_processing_row_logged_after_run_started_does_not_fail_the_turn():
    # The send's processing row, then run_started, then the turn's own later
    # processing rows (after run_started, and after run_resumed when a question
    # is answered). Each is a separate accepted-send record for the same
    # message; none of them may fail the started turn.
    started_at = NOW - timedelta(minutes=29)
    log = _StoreBackedSendLog(
        [
            _accepted("msg-1", age=timedelta(minutes=30)),
            {
                **_accepted("msg-1", age=timedelta(minutes=28)),
                "room_event_id": "evt-msg-1-after-start",
            },
            {
                **_accepted("msg-1", age=timedelta(minutes=15)),
                "room_event_id": "evt-msg-1-after-resume",
            },
        ],
        [_run_started_doc(started_at)],
    )
    sweep, publisher = _sweep(log)

    assert await sweep.sweep() == 0
    assert publisher.events == []
    # Each row was saved by the stored frame, not by a failed check.
    assert log.store_events.found == [log.store_events.docs[0]] * 3


@pytest.mark.asyncio
async def test_the_run_started_query_matches_the_frame_the_publisher_stores():
    doc = _run_started_doc(datetime(2026, 11, 18, 11, 31, tzinfo=UTC))
    mongo = _RecordingMongo()
    await MongoRoomEventStore(mongo=mongo).has_run_started("conv-1", "msg-1")
    [(_, query, _kwargs)] = mongo.collections["room_events"].calls

    assert _matches(doc, query)
    # The same frame does not count for another message or another room.
    assert not _matches(doc, _run_started_query("conv-1", "msg-2"))
    assert not _matches(doc, _run_started_query("conv-2", "msg-1"))


@pytest.mark.asyncio
async def test_store_indexes_accepted_sends_by_time():
    mongo = _RecordingMongo()
    await MongoRoomEventStore(mongo=mongo).ensure_indexes()

    calls = mongo.collections["room_events"].calls
    assert (
        "create_index",
        {"keys": [("ts", 1), ("_id", 1)]},
        {
            "name": "processing_status_ts",
            "partialFilterExpression": {
                "kind": "processing_status",
                "payload_public.status": "processing",
            },
        },
    ) in calls


@pytest.mark.asyncio
async def test_run_reader_looks_up_by_room_and_user_message():
    mongo = _RecordingMongo(result=None)

    assert await UserMessageRunReader(mongo).has_run("conv-1", "msg-1") is False
    [(_, query, kwargs)] = mongo.collections["orchestrator_runs"].calls
    assert query == {"room_id": "conv-1", "request.user_message_id": "msg-1"}
    assert kwargs == {"projection": {"_id": 1}}


@pytest.mark.asyncio
async def test_checker_runs_the_sweep_even_when_hitl_reconciliation_fails():
    from jobs.stale_task_checker import StaleHITLDeps, StaleTaskChecker

    swept: list[bool] = []

    async def failing_reconcile() -> None:
        raise RuntimeError("hitl store unavailable")

    async def sweep() -> int:
        swept.append(True)
        return 0

    checker = StaleTaskChecker()
    checker.set_hitl_deps(
        StaleHITLDeps(reconcile_lifecycle=failing_reconcile, fail_unstarted_sends=sweep)
    )

    assert await checker.check_stale_tasks() is False
    assert swept == [True]
