"""The Question record: conditional writes inside a commit, reads, indexes.

Each test runs on the fake Mongo and, marked ``integration``, on a throwaway
replica set named by ``HYBRO_TEST_MONGO_URL`` (under ``CI`` a missing URL
fails).
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from approval import QUESTIONS_COLLECTION, Approval, MongoQuestionRepository
from events import Lost, MongoEventLog
from tests.fakes.mongo_collection import FakeMongo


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

    name = f"hybro_approval_test_{uuid.uuid4().hex[:12]}"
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
    yield event_log
    await event_log.close()


@pytest.fixture
async def approval(mongo):
    service = Approval(MongoQuestionRepository(mongo), deadline_hours=None)
    await service.ensure_indexes()
    return service


T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


async def _ask(log, approval, session_id="s1", step_id="step-1", *, minute=0):
    """Ask at ``minute``; the tests ask the newer one first to see the sort."""
    at, text = T0 + timedelta(minutes=minute), "Allow?"
    return await log.commit(
        session_id,
        lambda change: approval.ask(
            change, session_id=session_id, step_id=step_id, text=text, at=at
        ),
    )


async def _stored(mongo) -> list[dict]:
    return await mongo.collection(QUESTIONS_COLLECTION).find({}, projection={"_id": 0})


async def test_an_ask_writes_one_pending_question_and_its_event(mongo, log, approval):
    question = await _ask(log, approval)

    (stored,) = await _stored(mongo)
    assert stored == {
        "question_id": question.question_id,
        "session_id": "s1",
        "step_id": "step-1",
        "asked_by": "rule",
        "text": "Allow?",
        "status": "pending",
        "answer": None,
        "answered_by": None,
        "asked_at": stored["asked_at"],
        "expires_at": None,
        "ended_at": None,
    }
    assert len(question.question_id) == 32
    assert int(question.question_id, 16) >= 0
    (event,) = await log.read("s1", after=0, limit=10)
    assert (event.record, event.record_id, event.state) == (
        "question",
        question.question_id,
        "pending",
    )
    assert (event.step_id, event.client_request_id) == ("step-1", "step-1")
    # The stream reads Step Events only; the text stays out of the log anyway.
    assert event.data == {}
    assert await approval.get("s1", question.question_id) == question


ENDS = [
    ("answered", "approve", "owner"),
    ("answered", "refuse", "owner"),
    ("canceled", None, None),
    ("expired", None, None),
]


def _end(approval, status, answer, *, question_id=None):
    return lambda change: approval.end(
        change,
        session_id="s1",
        step_id="step-1",
        status=status,
        answer=answer,
        question_id=question_id,
    )


@pytest.mark.parametrize(("status", "answer", "by"), ENDS)
async def test_each_end_writes_the_question_and_its_event(
    mongo, log, approval, status, answer, by
):
    question = await _ask(log, approval)

    await log.commit("s1", _end(approval, status, answer))

    ended = await approval.get("s1", question.question_id)
    assert (ended.status, ended.answer, ended.answered_by) == (status, answer, by)
    assert ended.ended_at is not None and ended.ended_at >= question.asked_at
    assert ended.text == "Allow?"
    events = await log.read("s1", after=0, limit=10)
    assert [(e.record, e.record_id, e.state) for e in events] == [
        ("question", question.question_id, "pending"),
        ("question", question.question_id, status),
    ]


@pytest.mark.parametrize(("first", "first_answer", "_by"), ENDS)
@pytest.mark.parametrize(("second", "second_answer", "_by2"), ENDS)
async def test_a_second_end_is_lost_and_writes_nothing(
    mongo, log, approval, first, first_answer, _by, second, second_answer, _by2
):
    question = await _ask(log, approval)
    await log.commit("s1", _end(approval, first, first_answer))
    before = await _stored(mongo)

    with pytest.raises(Lost):
        await log.commit(
            "s1",
            _end(approval, second, second_answer, question_id=question.question_id),
        )

    assert await _stored(mongo) == before
    assert await log.last_seq("s1") == 2


async def test_an_end_of_another_question_or_step_is_lost(mongo, log, approval):
    await _ask(log, approval)

    with pytest.raises(Lost):
        await log.commit(
            "s1", _end(approval, "answered", "approve", question_id="0" * 32)
        )
    with pytest.raises(Lost):
        await log.commit(
            "s1",
            lambda change: approval.end(
                change, session_id="s1", step_id="step-2", status="canceled"
            ),
        )

    assert [row["status"] for row in await _stored(mongo)] == ["pending"]


async def test_a_delete_removes_a_sessions_questions_and_no_others(
    mongo, log, approval
):
    await _ask(log, approval, "s1", "a")
    await _ask(log, approval, "s1", "b")
    await _ask(log, approval, "s2", "c")

    await log.commit("s1", lambda change: approval.delete(change, "s1"))

    assert [row["session_id"] for row in await _stored(mongo)] == ["s2"]


async def test_a_question_is_read_only_through_its_session(log, approval):
    question = await _ask(log, approval)

    assert await approval.get("s2", question.question_id) is None
    assert await approval.get("s1", "0" * 32) is None


async def test_the_questions_of_steps_are_grouped_by_step(log, approval):
    later = await _ask(log, approval, "s1", "a", minute=2)
    first = await _ask(log, approval, "s1", "a", minute=1)
    second = await _ask(log, approval, "s1", "b")
    await _ask(log, approval, "s1", "c")
    # A request id names a Step of each client, so two Sessions may share it.
    await _ask(log, approval, "s2", "a")

    assert await approval.for_steps("s1", ["a", "b", "none"]) == {
        "a": [first, later],
        "b": [second],
    }
    assert await approval.for_steps("s1", []) == {}


async def test_the_oldest_pending_question_of_a_session(mongo, log, approval):
    newer = await _ask(log, approval, "s1", "step-0", minute=2)
    older = await _ask(log, approval, "s1", "step-1", minute=1)
    await _ask(log, approval, "s2", "x")

    assert await approval.oldest_pending("s1") == older
    await log.commit("s1", _end(approval, "answered", "approve"))
    assert await approval.oldest_pending("s1") == newer
    assert await approval.oldest_pending("none") is None


async def test_the_sessions_that_wait_longest(log, approval):
    await _ask(log, approval, "s1", "step-1")
    for session_id, minute in (("s4", 4), ("s2", 3), ("s3", 2), ("s2", 1)):
        await _ask(log, approval, session_id, f"step-{minute}", minute=minute)
    await log.commit("s1", _end(approval, "canceled", None))

    # Read from the oldest three pending Questions: s2, s3 and s2 again.
    assert await approval.waiting_sessions(limit=3) == ["s2", "s3"]
    assert await approval.waiting_sessions(limit=100) == ["s2", "s3", "s4"]


async def test_the_pending_questions_with_a_limit_in_pages(mongo, log, approval):
    await _ask(log, approval, "s1", "step-no-limit")
    questions = MongoQuestionRepository(mongo)
    limited = Approval(questions, deadline_hours=1.5)
    asked = [await _ask(log, limited, "s1", f"step-{n}") for n in range(1, 5)]
    assert all(q.expires_at == T0 + timedelta(hours=1.5) for q in asked)
    await log.commit("s1", _end(limited, "answered", "approve"))

    pending = sorted(asked[1:], key=lambda question: question.question_id)
    first = await questions.expiring(after="", limit=2)
    assert first == pending[:2]
    assert await questions.expiring(after=first[-1].question_id, limit=2) == pending[2:]


async def test_the_indexes(mongo, approval):
    indexes = await mongo.collection(QUESTIONS_COLLECTION).index_information()

    def keys(name):
        return [(key, int(direction)) for key, direction in indexes[name]["key"]]

    assert set(indexes) == {
        "_id_",
        "core_question_id_unique",
        "core_question_step",
        "core_question_pending",
    }
    assert keys("core_question_id_unique") == [("question_id", 1)]
    assert indexes["core_question_id_unique"]["unique"] is True
    assert keys("core_question_step") == [("session_id", 1), ("step_id", 1)]
    assert keys("core_question_pending") == [("asked_by", 1), ("asked_at", 1)]
    assert dict(indexes["core_question_pending"]["partialFilterExpression"]) == {
        "status": "pending"
    }
    for name in ("core_question_step", "core_question_pending"):
        assert not indexes[name].get("unique")


async def test_a_failed_index_stops_the_start():
    mongo = FakeMongo()

    async def fail(*args, **kwargs):
        raise OSError("down")

    mongo.collection(QUESTIONS_COLLECTION).create_index = fail

    with pytest.raises(RuntimeError, match="Critical index creation failed"):
        await MongoQuestionRepository(mongo).ensure_indexes()
