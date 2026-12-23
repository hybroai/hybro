"""The Question record: conditional writes inside a commit, reads, indexes.

Each test runs on the fake Mongo and, marked ``integration``, on a throwaway
replica set named by ``HYBRO_TEST_MONGO_URL`` (under ``CI`` a missing URL
fails).
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from approval import QUESTIONS_COLLECTION, Approval, MongoQuestionRepository
from common.dto.hitl import HITLQuestionAnswer, HITLQuestionSpec
from common.dto.question import AgentQuestion, QuestionAnswer
from common.utils.time import utcnow
from events import Lost, MongoEventLog
from tests._core_mongo import MONGO_KINDS, core_mongo
from tests.fakes.mongo_collection import FakeMongo


@pytest.fixture(params=MONGO_KINDS)
async def mongo(request):
    async with core_mongo(request.param) as mongo:
        yield mongo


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


DAY = HITLQuestionSpec(
    question_id="day",
    interaction_kind="questionnaire",
    prompt="Which day?",
    answer_kind="single_choice",
    choices=[{"value": "fri", "label": "Friday"}, {"value": "sat"}],
    allow_other=True,
)
TRIP = AgentQuestion(
    kind="information", text="Plan it", items=(DAY,), interaction_id="i-1"
)
MAY_DELETE = AgentQuestion(
    kind="permission", text="Delete it?", interaction_id="i-2", decision_ids=("d1",)
)
SIGN_IN = AgentQuestion(kind="sign_in", text="Open https://a.test/?token=1")
FRIDAY = HITLQuestionAnswer(
    question_id="day", answer={"kind": "single_choice", "choice": "fri"}
)


async def _ask_client(
    log, approval, asked=TRIP, session_id="s1", step_id="step-1", *, at=T0
):
    """The agent of this Step asks its client."""
    return await log.commit(
        session_id,
        lambda change: approval.ask_client(
            change, session_id=session_id, step_id=step_id, question=asked, at=at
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


async def test_an_agents_ask_keeps_what_it_asked(mongo, log, approval):
    question = await _ask_client(log, approval)

    (stored,) = await _stored(mongo)
    assert stored == {
        "question_id": question.question_id,
        "session_id": "s1",
        "step_id": "step-1",
        "asked_by": "agent",
        "text": "Plan it",
        "status": "pending",
        "answer": None,
        "answered_by": None,
        "asked_at": stored["asked_at"],
        "expires_at": None,
        "ended_at": None,
        "kind": "information",
        "items": [DAY.model_dump(mode="json")],
        "interaction_id": "i-1",
        "decision_ids": [],
        "answer_text": None,
        "answer_items": None,
    }
    (event,) = await log.read("s1", after=0, limit=10)
    assert (event.record, event.record_id, event.state) == (
        "question",
        question.question_id,
        "pending",
    )
    assert event.data == {}
    read = await approval.get("s1", question.question_id)
    assert read == question
    assert (read.asked_by, read.kind, read.items) == ("agent", "information", (DAY,))


AGENT_ENDS = [
    (TRIP, QuestionAnswer(text="Friday, please"), (None, "Friday, please", None)),
    (TRIP, QuestionAnswer(items=(FRIDAY,)), (None, None, (FRIDAY,))),
    (TRIP, QuestionAnswer(items=()), (None, None, ())),
    (MAY_DELETE, QuestionAnswer(decision="refuse"), ("refuse", None, None)),
    (MAY_DELETE, QuestionAnswer(text="Only a copy"), (None, "Only a copy", None)),
]


@pytest.mark.parametrize(("asked", "answer", "kept"), AGENT_ENDS)
async def test_the_clients_answer_is_kept(mongo, log, approval, asked, answer, kept):
    question = await _ask_client(log, approval, asked)

    await log.commit("s1", lambda change: approval.answer(change, question, answer))

    ended = await approval.get("s1", question.question_id)
    assert (ended.status, ended.answered_by) == ("answered", "client")
    assert (ended.answer, ended.answer_text, ended.answer_items) == kept
    assert (ended.kind, ended.items) == (asked.kind, asked.items)
    assert (ended.interaction_id, ended.decision_ids) == (
        asked.interaction_id,
        asked.decision_ids,
    )
    events = await log.read("s1", after=0, limit=10)
    assert [(e.record, e.state, e.data) for e in events] == [
        ("question", "pending", {}),
        ("question", "answered", {}),
    ]


async def test_a_sign_ins_answer_is_not_kept(mongo, log, approval):
    question = await _ask_client(log, approval, SIGN_IN)
    (before,) = await _stored(mongo)

    answer = QuestionAnswer(text="hunter2")
    await log.commit("s1", lambda change: approval.answer(change, question, answer))

    (stored,) = await _stored(mongo)
    # Nor how long it was, or any other trace of it.
    assert stored == before | {
        "status": "answered",
        "answered_by": "client",
        "ended_at": stored["ended_at"],
    }
    assert "hunter2" not in repr(answer)


async def test_the_pending_question_of_each_step_from_its_agent(log, approval):
    await _ask(log, approval, "s1", "ruled")
    old = await _ask_client(log, approval, SIGN_IN, "s1", "a")
    answer = QuestionAnswer(text="done")
    await log.commit("s1", lambda change: approval.answer(change, old, answer))
    a = await _ask_client(log, approval, TRIP, "s1", "a")
    b = await _ask_client(log, approval, MAY_DELETE, "s1", "b")
    await _ask_client(log, approval, TRIP, "s1", "c")
    await _ask_client(log, approval, TRIP, "s2", "a")

    read = await approval.pending_from_agent("s1", ["a", "b", "ruled", "none"])
    assert read == {"a": a, "b": b}
    assert await approval.pending_from_agent("s1", []) == {}


async def test_an_agents_questions_in_a_step_are_counted(log, approval):
    await _ask(log, approval)
    await _ask_client(log, approval, TRIP, "s1", "other")
    await _ask_client(log, approval, TRIP, "s2")

    async def count(change):
        return await approval.count_from_agent(change, "s1", "step-1")

    assert await log.commit("s1", count) == 0
    first = await _ask_client(log, approval)
    answer = QuestionAnswer(items=())
    await log.commit("s1", lambda change: approval.answer(change, first, answer))
    await _ask_client(log, approval)
    assert await log.commit("s1", count) == 2


ENDS = [
    ("answered", "approve", "owner"),
    ("answered", "refuse", "owner"),
    ("canceled", None, None),
    ("expired", None, None),
]


def _end(approval, question, status, decision=None):
    if status == "answered":
        answer = QuestionAnswer(decision=decision)
        return lambda change: approval.answer(change, question, answer)
    return lambda change: approval.end(
        change,
        session_id=question.session_id,
        step_id=question.step_id,
        status=status,
        question_id=question.question_id,
    )


@pytest.mark.parametrize(("status", "answer", "by"), ENDS)
async def test_each_end_writes_the_question_and_its_event(
    mongo, log, approval, status, answer, by
):
    question = await _ask(log, approval)

    await log.commit("s1", _end(approval, question, status, answer))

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
    await log.commit("s1", _end(approval, question, first, first_answer))
    before = await _stored(mongo)

    with pytest.raises(Lost):
        await log.commit("s1", _end(approval, question, second, second_answer))

    assert await _stored(mongo) == before
    assert await log.last_seq("s1") == 2


async def test_an_end_of_another_question_or_step_is_lost(mongo, log, approval):
    question = await _ask(log, approval)

    for other in (
        replace(question, question_id="0" * 32),
        replace(question, step_id="step-2"),
    ):
        for status in ("answered", "canceled"):
            with pytest.raises(Lost):
                await log.commit("s1", _end(approval, other, status))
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
    # Its client answers an agent's question, so it does not wait for the owner.
    await _ask_client(log, approval, session_id="s1", step_id="asked")
    await _ask_client(log, approval, session_id="s3", step_id="asked")

    assert await approval.oldest_pending("s1") == older
    await log.commit("s1", _end(approval, older, "answered", "approve"))
    assert await approval.oldest_pending("s1") == newer
    assert await approval.oldest_pending("s3") is None
    assert await approval.oldest_pending("none") is None


async def test_the_sessions_that_wait_longest(log, approval):
    ended = await _ask(log, approval, "s1", "step-1")
    await _ask_client(log, approval, session_id="s5")
    for session_id, minute in (("s4", 4), ("s2", 3), ("s3", 2), ("s2", 1)):
        await _ask(log, approval, session_id, f"step-{minute}", minute=minute)
    await log.commit("s1", _end(approval, ended, "canceled"))

    # Read from the oldest three pending Questions: s2, s3 and s2 again.
    assert await approval.waiting_sessions(limit=3) == ["s2", "s3"]
    assert await approval.waiting_sessions(limit=100) == ["s2", "s3", "s4"]
    # The next page: the ones after those already read.
    assert await approval.waiting_sessions(limit=3, seen=["s2", "s3"]) == ["s4"]
    assert await approval.waiting_sessions(limit=3, seen=["s2", "s3", "s4"]) == []


async def test_the_pending_questions_with_a_limit_in_pages(mongo, log, approval):
    await _ask(log, approval, "s1", "step-no-limit")
    questions = MongoQuestionRepository(mongo)
    limited = Approval(questions, deadline_hours=1.5)
    asked = [await _ask(log, limited, "s1", f"step-{n}") for n in range(1, 5)]
    assert all(q.expires_at == T0 + timedelta(hours=1.5) for q in asked)
    await log.commit("s1", _end(limited, asked[0], "answered", "approve"))

    pending = sorted(asked[1:], key=lambda question: question.question_id)
    first = await questions.expiring(after="", limit=2)
    assert first == pending[:2]
    assert await questions.expiring(after=first[-1].question_id, limit=2) == pending[2:]


async def test_an_agents_question_has_its_timer_also_after_a_start(log, mongo):
    class Expired:
        def __init__(self) -> None:
            self.ids: list[dict[str, str]] = []
            self.told = asyncio.Event()

        async def question_expired(self, **ids: str) -> None:
            self.ids.append(ids)
            self.told.set()

    questions = MongoQuestionRepository(mongo)
    first = Approval(questions, deadline_hours=0.2 / 3600)
    waits = Expired()
    first.bind(waits)
    question = await _ask_client(log, first, at=utcnow())
    first.watch(question)
    async with asyncio.timeout(5):
        await waits.told.wait()
    ids = {
        "session_id": "s1",
        "step_id": "step-1",
        "question_id": question.question_id,
    }
    assert waits.ids == [ids]
    await first.stop()

    # It ended nothing, so the question is still there for the next start.
    second, again = Approval(questions, deadline_hours=None), Expired()
    second.bind(again)
    await second.start()
    async with asyncio.timeout(5):
        await again.told.wait()
    assert again.ids == [ids]
    await second.stop()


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
