"""The event log's commit: one transaction per state change.

Each test runs on the fake Mongo and, marked ``integration``, on a throwaway
replica set named by ``HYBRO_TEST_MONGO_URL`` (under ``CI`` a missing URL
fails). The collections are test-only.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
from pymongo.errors import DuplicateKeyError

from events import Lost, MongoEventLog
from tests.fakes.mongo_collection import FakeMongo, transient_error

RECORDS = "core_test_records"


def _replica_url() -> str:
    url = os.environ.get("HYBRO_TEST_MONGO_URL")
    if not url:
        if os.environ.get("CI"):
            pytest.fail("HYBRO_TEST_MONGO_URL must name a replica-set MongoDB in CI")
        pytest.skip("set HYBRO_TEST_MONGO_URL to a throwaway replica-set MongoDB")
    return url


@pytest.fixture(
    params=["fake", pytest.param("replica_set", marks=pytest.mark.integration)]
)
async def mongo(request):
    if request.param == "fake":
        yield FakeMongo()
        return
    from dal.mongo.client import MongoDALImpl

    name = f"hybro_events_test_{uuid.uuid4().hex[:12]}"
    dal = MongoDALImpl(url=_replica_url(), db_name=name)
    await dal.connect()
    try:
        yield dal
    finally:
        await dal._client.drop_database(name)
        await dal.close()


@pytest.fixture
async def log(mongo):
    event_log = MongoEventLog(mongo)
    await event_log.ensure_indexes()
    await mongo.collection(RECORDS).create_index(
        [("record_id", 1)], unique=True, name="record_id_unique"
    )
    yield event_log
    await event_log.close()


def _is_fake(mongo) -> bool:
    return isinstance(mongo, FakeMongo)


async def _rows(mongo, name: str) -> list[dict]:
    return await mongo.collection(name).find({}, projection={"_id": 0})


async def test_a_commit_writes_its_records_and_events(mongo, log):
    async def write(change):
        await change.collection(RECORDS).insert_one({"record_id": "a", "state": "x"})
        return await change.event(
            record="test", record_id="a", state="x", data={"n": 1}
        )

    seq = await log.commit("s1", write)

    assert seq == 1
    assert await _rows(mongo, RECORDS) == [{"record_id": "a", "state": "x"}]
    events = await log.read("s1", after=0, limit=10)
    assert [(e.seq, e.record, e.record_id, e.state, e.data) for e in events] == [
        (1, "test", "a", "x", {"n": 1})
    ]
    assert events[0].at.tzinfo is not None
    assert await log.last_seq("s1") == 1


async def test_a_failed_commit_writes_nothing(mongo, log):
    class Boom(Exception):
        pass

    async def write(change):
        await change.collection(RECORDS).insert_one({"record_id": "a"})
        await change.event(record="test", record_id="a", state="x", data={})
        raise Boom

    with pytest.raises(Boom):
        await log.commit("s1", write)

    assert await _rows(mongo, RECORDS) == []
    assert await log.read("s1", after=0, limit=10) == []
    assert await log.last_seq("s1") == 0


async def test_a_lost_condition_writes_nothing_and_raises_lost(mongo, log):
    async def seed(change):
        await change.collection(RECORDS).insert_one({"record_id": "a", "state": "x"})
        await change.event(record="test", record_id="a", state="x", data={})

    await log.commit("s1", seed)

    async def write(change):
        await change.collection(RECORDS).insert_one({"record_id": "b"})
        await change.event(record="test", record_id="b", state="y", data={})
        await change.collection(RECORDS).find_one_and_update(
            {"record_id": "a", "state": "running"}, {"$set": {"state": "done"}}
        )

    with pytest.raises(Lost):
        await log.commit("s1", write)

    assert await _rows(mongo, RECORDS) == [{"record_id": "a", "state": "x"}]
    assert [e.seq for e in await log.read("s1", after=0, limit=10)] == [1]
    assert await log.last_seq("s1") == 1


async def test_a_unique_key_failure_rolls_back_the_other_writes(mongo, log):
    async def seed(change):
        await change.collection(RECORDS).insert_one({"record_id": "a"})
        await change.event(record="test", record_id="a", state="x", data={})

    await log.commit("s1", seed)

    async def write(change):
        await change.collection(RECORDS).insert_one({"record_id": "b"})
        await change.event(record="test", record_id="b", state="x", data={})
        await change.collection(RECORDS).insert_one({"record_id": "a"})

    with pytest.raises(DuplicateKeyError):
        await log.commit("s1", write)

    assert await _rows(mongo, RECORDS) == [{"record_id": "a"}]
    assert await log.last_seq("s1") == 1


async def test_seq_numbers_rise_without_gaps_under_concurrent_commits(mongo, log):
    async def write(change, index):
        first = await change.event(
            record="test", record_id=f"r{index}", state="x", data={}
        )
        second = await change.event(
            record="test", record_id=f"r{index}", state="y", data={}
        )
        assert second == first + 1
        return first

    firsts = await asyncio.gather(
        *(log.commit("s1", lambda change, i=i: write(change, i)) for i in range(12))
    )

    events = []
    after = 0
    while page := await log.read("s1", after=after, limit=5):
        events.extend(page)
        after = page[-1].seq
    assert [e.seq for e in events] == list(range(1, 25))
    assert sorted(firsts) == list(range(1, 25, 2))
    # A commit's events are next to each other: commits have one order.
    for event in events[::2]:
        following = events[event.seq]
        assert following.record_id == event.record_id


async def test_sessions_have_their_own_seq(mongo, log):
    async def write(change):
        return await change.event(record="test", record_id="a", state="x", data={})

    assert await log.commit("s1", write) == 1
    assert await log.commit("s2", write) == 1
    assert await log.commit("s1", write) == 2


async def test_a_rerun_attempt_gets_a_fresh_change(mongo, log):
    seen: list[object] = []

    if _is_fake(mongo):

        async def write(change):
            seen.append(change)
            await change.collection(RECORDS).insert_one({"record_id": "a"})
            return await change.event(record="test", record_id="a", state="x", data={})

        mongo.fail_next_commits = 1
        seq = await log.commit("s1", write)
        assert seq == 1
        assert len(seen) == 2 and seen[0] is not seen[1]
        assert await _rows(mongo, RECORDS) == [{"record_id": "a"}]
        assert [e.seq for e in await log.read("s1", after=0, limit=10)] == [1]
        return

    # On the replica set two open commits on one Session conflict on its
    # counter, and the second reruns until the first commits. The Session has
    # a counter already, as for every commit after the one that opens it: a
    # commit that creates a counter waits for the other instead of rerunning,
    # which would hold this test's first commit open for ever.
    await log.commit(
        "s1",
        lambda change: change.event(
            record="test", record_id="seed", state="x", data={}
        ),
    )
    first_holds = asyncio.Event()
    release = asyncio.Event()

    async def first(change):
        seq = await change.event(record="test", record_id="first", state="x", data={})
        first_holds.set()
        await release.wait()
        return seq

    async def second(change):
        seen.append(change)
        if len(seen) >= 2:
            release.set()
        await change.collection(RECORDS).insert_one({"record_id": "second"})
        return await change.event(record="test", record_id="second", state="x", data={})

    first_task = asyncio.create_task(log.commit("s1", first))
    await first_holds.wait()
    second_seq = await asyncio.wait_for(log.commit("s1", second), 30)
    first_seq = await first_task

    assert (first_seq, second_seq) == (2, 3)
    assert len(seen) >= 2 and len({id(change) for change in seen}) == len(seen)
    assert await _rows(mongo, RECORDS) == [{"record_id": "second"}]
    assert [e.record_id for e in await log.read("s1", after=0, limit=10)] == [
        "seed",
        "first",
        "second",
    ]


async def test_an_event_less_commit_still_writes_the_counter(mongo, log):
    async def nothing(change):
        await change.collection(RECORDS).insert_one({"record_id": "a"})

    await log.commit("s1", nothing)
    counter = await mongo.collection("core_event_seq").find_one({"_id": "s1"})
    assert counter["seq"] == 0 and counter["writes"] == 1
    assert await log.last_seq("s1") == 0


async def test_a_commit_that_fails_at_commit_writes_nothing_and_wakes_no_one(
    mongo, log
):
    if not _is_fake(mongo):
        pytest.skip("the fake scripts a failed commit")

    class CommitFailed(Exception):
        pass

    async def write(change):
        await change.collection(RECORDS).insert_one({"record_id": "a"})
        await change.event(record="test", record_id="a", state="x", data={})

    async with log.waiter("s1") as waiter:
        mongo.fail_commit = CommitFailed()
        with pytest.raises(CommitFailed):
            await log.commit("s1", write)
        assert await waiter.wait(0.05) is False

    assert await _rows(mongo, RECORDS) == []
    assert await log.read("s1", after=0, limit=10) == []


async def test_a_commit_wakes_a_registered_waiter(mongo, log):
    async def write(change):
        await change.event(record="test", record_id="a", state="x", data={})

    async with log.waiter("s1") as waiter:
        # A commit between the reader's read and its wait is not missed.
        await log.commit("s1", write)
        assert await waiter.wait(5) is True
        assert await waiter.wait(0.05) is False
        assert not waiter.closed

    async with log.waiter("s2") as other:
        await log.commit("s1", write)
        assert await other.wait(0.05) is False


async def test_close_frees_every_waiting_reader(mongo, log):
    async def wait_on(session_id):
        async with log.waiter(session_id) as waiter:
            woke = await waiter.wait(30)
            return woke, waiter.closed

    readers = [asyncio.create_task(wait_on(sid)) for sid in ("s1", "s1", "s2")]
    await asyncio.sleep(0.05)
    await log.close()

    results = await asyncio.wait_for(asyncio.gather(*readers), 5)
    assert results == [(True, True)] * 3
    async with log.waiter("s3") as late:
        assert late.closed
        assert await late.wait(30) is True


async def test_read_pages_in_seq_order(mongo, log):
    async def write(change):
        await change.event(record="test", record_id="a", state="x", data={})

    for _ in range(5):
        await log.commit("s1", write)

    assert [e.seq for e in await log.read("s1", after=1, limit=2)] == [2, 3]
    assert [e.seq for e in await log.read("s1", after=4, limit=10)] == [5]
    assert await log.read("s1", after=5, limit=10) == []


async def test_event_carries_its_step_and_request_id(mongo, log):
    async def write(change):
        await change.event(
            record="step",
            record_id="req-1",
            step_id="req-1",
            client_request_id="req-1",
            state="running",
            data={"state": "working"},
        )

    await log.commit("s1", write)

    (event,) = await log.read("s1", after=0, limit=1)
    assert (event.step_id, event.client_request_id) == ("req-1", "req-1")
    stored = await mongo.collection("core_events").find_one(
        {"session_id": "s1", "seq": 1}
    )
    assert stored["client_request_id"] == "req-1"
    assert stored["record"] == "step"


# -- find and delete inside a commit -----------------------------------------


async def _seed(log, *record_ids: str, session_id: str = "s1") -> None:
    async def write(change):
        for record_id in record_ids:
            await change.collection(RECORDS).insert_one(
                {"record_id": record_id, "state": "running"}
            )
            await change.event(
                record="test", record_id=record_id, state="running", data={}
            )

    await log.commit(session_id, write)


async def _ids(mongo) -> list[str]:
    return sorted(row["record_id"] for row in await _rows(mongo, RECORDS))


async def test_find_sees_the_commits_own_writes(mongo, log):
    await _seed(log, "a", "b")

    async def write(change):
        records = change.collection(RECORDS)
        await records.insert_one({"record_id": "c", "state": "running"})
        await records.find_one_and_update(
            {"record_id": "a"}, {"$set": {"state": "done"}}
        )
        return await records.find(
            {"state": "running"}, projection={"_id": 0, "record_id": 1}
        )

    found = await log.commit("s1", write)

    assert sorted(row["record_id"] for row in found) == ["b", "c"]
    assert all(set(row) == {"record_id"} for row in found)


async def test_delete_many_deletes_every_match_and_counts_them(mongo, log):
    await _seed(log, "a", "b")

    async def write(change):
        records = change.collection(RECORDS)
        await records.insert_one({"record_id": "c", "state": "done"})
        deleted = await records.delete_many({"state": "running"})
        return deleted, await records.delete_many({"state": "running"})

    assert await log.commit("s1", write) == (2, 0)
    assert await _ids(mongo) == ["c"]


async def test_an_abort_undoes_the_deletes(mongo, log):
    await _seed(log, "a", "b")

    class Boom(Exception):
        pass

    async def write(change):
        await change.collection(RECORDS).delete_many({})
        await change.delete_log()
        raise Boom

    with pytest.raises(Boom):
        await log.commit("s1", write)

    assert await _ids(mongo) == ["a", "b"]
    assert [e.seq for e in await log.read("s1", after=0, limit=10)] == [1, 2]
    assert await log.last_seq("s1") == 2


async def test_delete_log_leaves_no_event_and_no_counter(mongo, log):
    await _seed(log, "a")
    await _seed(log, "b", session_id="s2")

    await log.commit("s1", lambda change: change.delete_log())

    assert await log.read("s1", after=0, limit=10) == []
    assert await log.last_seq("s1") == 0
    assert await mongo.collection("core_event_seq").find_one({"_id": "s1"}) is None
    # Another Session's log is untouched.
    assert [e.seq for e in await log.read("s2", after=0, limit=10)] == [1]
    assert await log.last_seq("s2") == 1


async def test_a_commit_that_raced_a_delete_log_reruns_and_loses(mongo, log):
    await _seed(log, "a")
    deleted = asyncio.Event()
    release = asyncio.Event()
    attempts: list[object] = []

    async def delete(change):
        await change.collection(RECORDS).delete_many({})
        await change.delete_log()
        deleted.set()
        await release.wait()

    async def late(change):
        attempts.append(change)
        if len(attempts) >= 2:
            release.set()
        await change.event(record="test", record_id="a", state="done", data={})
        await change.collection(RECORDS).find_one_and_update(
            {"record_id": "a", "state": "running"}, {"$set": {"state": "done"}}
        )

    deleting = asyncio.create_task(log.commit("s1", delete))
    await asyncio.wait_for(deleted.wait(), 10)
    if _is_fake(mongo):
        # The fake runs one commit at a time: the late one starts after.
        release.set()
    with pytest.raises(Lost):
        await asyncio.wait_for(log.commit("s1", late), 30)
    await deleting

    assert _is_fake(mongo) or len(attempts) >= 2
    assert await _rows(mongo, RECORDS) == []
    assert await log.read("s1", after=0, limit=10) == []
    assert await mongo.collection("core_event_seq").find_one({"_id": "s1"}) is None


async def test_a_commit_that_deletes_wakes_the_sessions_waiters(mongo, log):
    await _seed(log, "a")

    async with log.waiter("s1") as waiter:
        await log.commit("s1", lambda change: change.delete_log())
        assert await waiter.wait(5) is True


# -- the fake's transactions -------------------------------------------------


async def test_fake_refuses_a_core_write_without_the_commit_session():
    mongo = FakeMongo()
    collection = mongo.collection("core_steps")

    with pytest.raises(AssertionError, match="core_steps"):
        await collection.insert_one({"step_id": "a"})
    with pytest.raises(AssertionError, match="core_steps"):
        await collection.raw_collection.insert_one({"step_id": "a"})
    with pytest.raises(AssertionError, match="core_steps"):
        await collection.update_one({"step_id": "a"}, {"$set": {"x": 1}})
    with pytest.raises(AssertionError, match="core_steps"):
        await collection.delete_many({"step_id": "a"})
    with pytest.raises(AssertionError, match="core_steps"):
        await collection.raw_collection.delete_many({"step_id": "a"})

    async with mongo.start_session() as session:
        # A session with no open transaction is not the commit's session.
        with pytest.raises(AssertionError, match="core_steps"):
            await collection.raw_collection.insert_one(
                {"step_id": "a"}, session=session
            )
        with pytest.raises(AssertionError, match="core_steps"):
            await collection.raw_collection.delete_many({}, session=session)

        async def write(tx):
            await collection.raw_collection.insert_one({"step_id": "a"}, session=tx)

        await session.with_transaction(write)

    assert await collection.find({}, projection={"_id": 0}) == [{"step_id": "a"}]


async def test_fake_allows_other_collections_without_a_session():
    mongo = FakeMongo()
    await mongo.collection("rooms").insert_one({"room_id": "r"})
    assert await mongo.collection("rooms").count({}) == 1


async def test_fake_undoes_a_transaction_on_abort():
    mongo = FakeMongo({"core_steps": [{"step_id": "kept", "state": "running"}]})
    raw = mongo.collection("core_steps").raw_collection

    async def write(tx):
        await raw.insert_one({"step_id": "new"}, session=tx)
        await raw.find_one_and_update(
            {"step_id": "kept"}, {"$set": {"state": "done"}}, session=tx
        )
        raise RuntimeError("abort")

    async with mongo.start_session() as session:
        with pytest.raises(RuntimeError):
            await session.with_transaction(write)

    assert await mongo.collection("core_steps").find({}, projection={"_id": 0}) == [
        {"step_id": "kept", "state": "running"}
    ]


async def test_a_transient_error_in_the_callback_reruns_it(mongo, log):
    # On a replica set a write conflict surfaces inside the callback.
    changes = []

    async def write(change):
        changes.append(change)
        await change.collection(RECORDS).insert_one(
            {"record_id": f"attempt-{len(changes)}"}
        )
        await change.event(record="test", record_id="r", state="s", data={})
        if len(changes) == 1:
            raise transient_error()
        return "ok"

    assert await log.commit("s1", write) == "ok"
    assert len(changes) == 2 and changes[0] is not changes[1]
    assert await _rows(mongo, RECORDS) == [{"record_id": "attempt-2"}]
    assert [e.seq for e in await log.read("s1", after=0, limit=10)] == [1]


async def test_fake_serializes_commits():
    mongo = FakeMongo()
    raw = mongo.collection("core_steps").raw_collection
    order: list[str] = []

    async def write(tx, name):
        order.append(f"{name}-start")
        await asyncio.sleep(0.01)
        await raw.insert_one({"step_id": name}, session=tx)
        order.append(f"{name}-end")

    async def run(name):
        async with mongo.start_session() as session:
            await session.with_transaction(lambda tx: write(tx, name))

    await asyncio.gather(run("a"), run("b"))
    assert order == ["a-start", "a-end", "b-start", "b-end"]


async def test_fake_reports_transactions():
    assert await FakeMongo().supports_transactions() is True
    assert await FakeMongo(transactions=False).supports_transactions() is False


async def test_the_counter_collection_exists_before_the_first_commit(mongo, log):
    """MongoDB before 4.4 cannot create a collection inside a transaction."""
    from events.log import SEQ_COLLECTION

    if _is_fake(mongo):
        assert "_id_" in await mongo.collection(SEQ_COLLECTION).index_information()
        return
    database = mongo.collection(SEQ_COLLECTION).raw_collection.database
    assert SEQ_COLLECTION in await database.list_collection_names()
    # A second start asks again without error.
    await log.ensure_indexes()
