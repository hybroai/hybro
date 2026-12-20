"""An answer against everything else that can end its Question: the owner's, to a
check rule's, and then the client's, to its agent's.

Each test runs on the fake Mongo and on a real replica set
(``tests/_core_mongo.py``). ``CommitHold`` orders two writes: the one that is
held has read the Question as pending, and finds it ended. The ``at_once`` tests
hold nothing, so MongoDB itself orders the two.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

import pytest

from tests._core_mongo import MONGO_KINDS, core_mongo
from tests._step_rig import CommitHold, HeldAgent, streaming_stub, until
from tests.fakes.a2a_v1_agent import input_required_task_payload

WAITING = ("waiting_on_owner", None)
WORKING = ("working", None)
COMPLETED = ("completed", None)
REJECTED = ("rejected", None)
CANCELED = ("failed", "canceled:client_canceled")
CLOSED = ("closed", None)
EXPIRED = ("failed", "question_expired")
ANSWERS = ["approve", "refuse"]
STOPS = ["cancel", "close", "delete", "expiry"]
# What a Step reads that the write ended while it waited.
ENDS = {"refuse": REJECTED, "cancel": CANCELED, "close": CLOSED, "expiry": EXPIRED}
ROUNDS = 20


@pytest.fixture(params=MONGO_KINDS)
async def mongo(request):
    async with core_mongo(request.param) as mongo:
        yield mongo


@pytest.fixture
async def make_race(mongo, make_rig):
    """A rig over ``mongo`` whose rule asks for every agent."""

    async def make(agent: HeldAgent | None = None):
        options: dict[str, Any] = {}
        if agent is not None:
            options = {"stub": agent.stub, "transport": agent.transport}
        rig = await make_rig(mongo=mongo, ask_deadline_hours=1.0, **options)
        async with rig.client() as client:
            await rig.rule(client, "ask")
        return rig

    return make


@dataclass
class _Race:
    """One waiting Step and the writes that can end its Question."""

    rig: Any
    client: Any
    session_id: str
    step_id: str
    question: Any

    async def write(self, name: str):
        """The response of this write; None of an expiry, which has none."""
        path = f"/sessions/{self.session_id}"
        if name in ANSWERS:
            return await self.rig.answer(
                self.client, self.session_id, name, self.question.question_id
            )
        if name == "expiry":
            return await self.rig.step_path.sessions.question_expired(
                session_id=self.session_id,
                step_id=self.step_id,
                question_id=self.question.question_id,
            )
        if name == "cancel":
            return await self.client.post(f"{path}/steps/{self.step_id}/cancel")
        if name == "close":
            return await self.client.post(f"{path}/close")
        return await self.client.delete(path)

    async def reads(self) -> tuple[str, str | None]:
        step = await self.rig.step(self.client, self.session_id, self.step_id)
        return _reads(step)

    async def frames(self) -> list[tuple[str, str | None]]:
        return [_reads(frame) for frame in await self.rig.frames(self.session_id)]

    async def rows(self, name: str) -> list[dict]:
        found = await self.rig.mongo.collection(name).find(
            {"session_id": self.session_id}
        )
        return list(found)

    async def is_gone(self) -> bool:
        """Whether a delete left nothing of the Session."""
        names = ("sessions", "steps", "questions", "agent_calls", "events")
        rows = [await self.rows(f"core_{name}") for name in names]
        counter = await self.rig.mongo.collection("core_event_seq").find(
            {"_id": self.session_id}
        )
        return not any(rows) and not counter


async def _race(rig, client, request_id: str = "req-1") -> _Race:
    response = await rig.send(client, request_id)
    assert response.json()["state"] == "waiting_on_owner", response.text
    session_id = response.json()["session_id"]
    (row,) = await rig.mongo.collection("core_questions").find(
        {"session_id": session_id}
    )
    question = await rig.step_path.approval.get(session_id, row["question_id"])
    return _Race(rig, client, session_id, request_id, question)


def _reads(step: dict) -> tuple[str, str | None]:
    return step["state"], step["reason"]


def _dropped(caplog) -> list[tuple[str, str]]:
    return [
        (r.change, r.why)
        for r in caplog.records
        if r.getMessage() == "step_write_dropped"
    ]


def _is_refused(response) -> bool:
    if response.status_code != 409:
        return False
    return response.json()["detail"]["code"] == "question_not_pending"


@pytest.mark.parametrize("second", ANSWERS)
@pytest.mark.parametrize("first", ANSWERS)
async def test_of_two_answers_the_first_commits(make_race, caplog, first, second):
    agent = HeldAgent()
    rig = await make_race(agent)
    async with rig.client() as client:
        race = await _race(rig, client)
        late = CommitHold(rig.mongo, at="start")
        losing = asyncio.create_task(race.write(second))
        await late.wait()
        assert (await race.write(first)).status_code == 200
        late.release.set()
        assert _is_refused(await losing)
        # A repeated answer is refused too, also the one that won.
        for answer in (first, second):
            assert _is_refused(await race.write(answer))
        agent.release.set()
        await rig.settle()
        approved = first == "approve"
        end = [WORKING, COMPLETED] if approved else [REJECTED]
        assert await race.reads() == end[-1]
        assert await race.frames() == [WAITING, *end]
        (question,) = await race.rows("core_questions")
        assert (question["status"], question["answer"]) == ("answered", first)
    assert _dropped(caplog) == [("answer", "lost")]
    assert agent.stub.send_count == (1 if approved else 0)
    assert not rig.step_path.execution._running


@pytest.mark.parametrize("stop", STOPS)
@pytest.mark.parametrize("answer", ANSWERS)
async def test_a_stop_that_commits_before_the_answer_wins(
    make_race, caplog, answer, stop
):
    rig = await make_race()
    async with rig.client() as client:
        race = await _race(rig, client)
        late = CommitHold(rig.mongo, at="start")
        answering = asyncio.create_task(race.write(answer))
        await late.wait()
        response = await race.write(stop)
        assert response is None or response.status_code == 200
        late.release.set()
        assert _is_refused(await answering)
        assert _dropped(caplog) == [("answer", "lost")]
        assert not rig.step_path.execution._running
        again = await race.write(answer)
        if stop == "delete":
            assert again.status_code == 404
            assert again.json()["detail"]["code"] == "session_not_found"
            assert await race.is_gone()
        else:
            assert _is_refused(again)
            assert await race.reads() == ENDS[stop]
            assert await race.frames() == [WAITING, ENDS[stop]]
            (question,) = await race.rows("core_questions")
            ended = "expired" if stop == "expiry" else "canceled"
            assert (question["status"], question["answer"]) == (ended, None)
            assert await race.rows("core_agent_calls") == []
    assert rig.stub.card_requests == [] and rig.stub.requests == []


@pytest.mark.parametrize("stop", STOPS)
async def test_an_approval_that_commits_before_a_stop_is_stopped(
    make_race, caplog, stop
):
    """The stop read a waiting Step; the approval then started its call."""
    agent = HeldAgent()
    rig = await make_race(agent)
    async with rig.client() as client:
        race = await _race(rig, client)
        late = CommitHold(rig.mongo, at="start")
        stopping = asyncio.create_task(race.write(stop))
        await late.wait()
        assert (await race.write("approve")).status_code == 200
        await until(lambda: agent.held == 1)
        late.release.set()
        response = await stopping
        assert response is None or response.status_code == 200
        # Only an expiry finds nothing to end: its Question was answered.
        agent.release.set()
        await rig.settle()
        if stop == "delete":
            assert await race.is_gone()
        else:
            end = COMPLETED if stop == "expiry" else ENDS[stop]
            assert await race.reads() == end
            assert await race.frames() == [WAITING, WORKING, end]
            (question,) = await race.rows("core_questions")
            assert (question["status"], question["answer"]) == ("answered", "approve")
    told = [] if stop == "expiry" else ["CancelTask task-1"]
    assert agent.log == ["stream_closed", *told]
    assert agent.stub.send_count == 1
    assert _dropped(caplog) == []


@pytest.mark.parametrize("stop", STOPS)
async def test_a_refusal_that_commits_before_a_stop_stays(make_race, caplog, stop):
    rig = await make_race()
    async with rig.client() as client:
        race = await _race(rig, client)
        late = CommitHold(rig.mongo, at="start")
        stopping = asyncio.create_task(race.write(stop))
        await late.wait()
        assert (await race.write("refuse")).status_code == 200
        late.release.set()
        response = await stopping
        assert response is None or response.status_code == 200
        if stop == "cancel":
            assert _reads(response.json()) == REJECTED
        if stop == "delete":
            assert await race.is_gone()
        else:
            assert await race.reads() == REJECTED
            assert await race.frames() == [WAITING, REJECTED]
            (question,) = await race.rows("core_questions")
            assert (question["status"], question["answer"]) == ("answered", "refuse")
            (session,) = await race.rows("core_sessions")
            assert session["status"] == ("closed" if stop == "close" else "open")
    assert rig.stub.card_requests == [] and rig.stub.requests == []
    # The cancel found the Step ended; a timer that comes late is no news.
    assert _dropped(caplog) == ([("cancel", "lost")] if stop == "cancel" else [])


PAIRS = [
    ("approve", "approve"),
    ("approve", "refuse"),
    *[(answer, stop) for answer in ANSWERS for stop in STOPS],
]


@pytest.mark.parametrize(("one", "other"), PAIRS)
async def test_two_writes_at_once_end_the_question_once(make_race, caplog, one, other):
    rig = await make_race()
    async with rig.client() as client:
        for number in range(ROUNDS):
            race = await _race(rig, client, f"req-{number}")
            sends = rig.stub.send_count
            # Each starts first in half of the rounds, by 0 to about 10 ms: some
            # of the writes read more than others before they commit.
            names = [one, other] if number % 2 else [other, one]
            responses = await asyncio.gather(
                race.write(names[0]), _after(number * 0.0005, race.write(names[1]))
            )
            await rig.settle()
            await _ended_once(race, names, responses, sends)
    assert not rig.step_path.execution._running
    # A write that lost found its condition gone; none failed in the store.
    assert "failed" not in [why for _change, why in _dropped(caplog)]


async def _after(seconds: float, write):
    await asyncio.sleep(seconds)
    return await write


def _taken(names: list[str], responses: list, answers: list[str]) -> list[str]:
    """The answer that was taken, if one was; the others were refused."""
    taken = []
    for name, response in zip(names, responses, strict=True):
        if name not in answers:
            assert response is None or response.status_code == 200, response.text
        elif response.status_code == 200:
            taken.append(name)
        elif "delete" in names and response.status_code == 404:
            # The delete may commit between the answer's two reads.
            code = response.json()["detail"]["code"]
            assert code in ("session_not_found", "question_not_found")
        else:
            assert _is_refused(response), response.text
    assert len(taken) <= 1
    return taken


async def _ended_once(
    race: _Race, names: list[str], responses: list, sends: int
) -> None:
    """One write won, the other was refused or found the Step ended, and nothing
    is left open."""
    rig = race.rig
    answered = _taken(names, responses, ANSWERS)
    stop = next((name for name in names if name not in ANSWERS), None)
    approved = answered == ["approve"]
    sent = rig.stub.send_count - sends
    # Only a stop that came after the approval may keep the call from its agent.
    assert sent <= 1 if approved and stop not in (None, "expiry") else sent == approved
    if "delete" in names:
        assert await race.is_gone()
        return
    (question,) = await race.rows("core_questions")
    if answered:
        assert (question["status"], question["answer"]) == ("answered", answered[0])
    else:
        ended = "expired" if stop == "expiry" else "canceled"
        assert (question["status"], question["answer"]) == (ended, None)
    calls = await race.rows("core_agent_calls")
    assert "running" not in [call["state"] for call in calls]
    assert len(calls) == approved
    end = await race.reads()
    if not approved:
        assert end == ENDS[answered[0] if answered else stop]
    elif stop in (None, "expiry"):
        assert end == COMPLETED
    else:
        assert end in (COMPLETED, ENDS[stop])
    assert await race.frames() == [WAITING, *([WORKING] if calls else []), end]
    if stop is not None:
        await _stopped(race, stop, responses[names.index(stop)], end)


async def _stopped(race: _Race, stop: str, response: Any, end: tuple) -> None:
    """A cancel or a close did its work, also when the answer came first."""
    if stop == "cancel":
        assert _reads(response.json()) == end
    if stop == "close":
        assert response.json()["status"] == "closed"
        (session,) = await race.rows("core_sessions")
        assert session["status"] == "closed"


# -- the client's answer to its agent's question -------------------------------

ASKED = ("waiting_on_client", None)
REPLIES = ["Oslo", "Rome"]
REPLY_PAIRS = [tuple(REPLIES), *[("Oslo", stop) for stop in STOPS]]
PAUSE_STOPS = ["cancel", "close", "delete"]
CANCELED_TASK = {
    "id": "task-1",
    "contextId": "ctx-1",
    "status": {"state": "TASK_STATE_CANCELED"},
}


class _Asked(_Race):
    """A Step that waits for its client, and what can end its Question."""

    async def write(self, name: str):
        if name in REPLIES:
            return await self.rig.reply(
                self.client, self.session_id, self.question.question_id, text=name
            )
        return await super().write(name)


@pytest.fixture
async def make_asking(mongo, make_rig):
    """A rig over ``mongo`` whose agent asks."""

    async def make(agent: HeldAgent | None = None):
        if agent is None:
            stub = streaming_stub(task_payload=CANCELED_TASK)
            options: dict[str, Any] = {"stub": stub}
        else:
            options = {"stub": agent.stub, "transport": agent.transport}
        return await make_rig(mongo=mongo, ask_deadline_hours=1.0, **options)

    return make


async def _asked(rig, client, request_id: str = "req-1") -> _Asked:
    session_id, shown = await rig.asked(client, request_id)
    question = await rig.step_path.approval.get(session_id, shown["question_id"])
    return _Asked(rig, client, session_id, request_id, question)


def _asks(rig) -> None:
    """Let the next send ask."""
    rig.stub.script.append([{"task": input_required_task_payload()}])


async def test_of_two_client_answers_the_first_commits(make_asking, caplog):
    agent = HeldAgent(asks=1)
    rig = await make_asking(agent)
    async with rig.client() as client:
        race = await _asked(rig, client)
        late = CommitHold(rig.mongo, at="start")
        losing = asyncio.create_task(race.write("Rome"))
        await late.wait()
        assert (await race.write("Oslo")).status_code == 200
        late.release.set()
        assert _is_refused(await losing)
        # A repeated answer is refused too, also the one that won.
        for answer in REPLIES:
            assert _is_refused(await race.write(answer))
        await until(lambda: agent.held == 1)
        agent.release.set()
        await rig.settle()
        assert await race.reads() == COMPLETED
        assert await race.frames() == [WORKING, ASKED, WORKING, COMPLETED]
        (question,) = await race.rows("core_questions")
        assert (question["status"], question["answer_text"]) == ("answered", "Oslo")
    assert _dropped(caplog) == [("answer", "lost")]
    assert [m["parts"][0]["text"] for m in agent.messages] == ["hello", "Oslo"]
    assert not rig.step_path.execution._running


@pytest.mark.parametrize("stop", STOPS)
async def test_a_stop_that_commits_before_the_clients_answer_wins(
    make_asking, caplog, stop
):
    rig = await make_asking()
    _asks(rig)
    async with rig.client() as client:
        race = await _asked(rig, client)
        late = CommitHold(rig.mongo, at="start")
        answering = asyncio.create_task(race.write("Oslo"))
        await late.wait()
        response = await race.write(stop)
        assert response is None or response.status_code == 200
        late.release.set()
        assert _is_refused(await answering)
        assert _dropped(caplog) == [("answer", "lost")]
        assert not rig.step_path.execution._running
        await rig.settle()
        if stop == "delete":
            assert await race.is_gone()
        else:
            assert await race.reads() == ENDS[stop]
            assert await race.frames() == [WORKING, ASKED, ENDS[stop]]
            (question,) = await race.rows("core_questions")
            ended = "expired" if stop == "expiry" else "canceled"
            assert (question["status"], question["answer_text"]) == (ended, None)
            (call,) = await race.rows("core_agent_calls")
            assert call["state"] == ("failed" if stop == "expiry" else "canceled")
    assert rig.stub.send_count == 1
    assert rig.stub.canceled_task_ids == ["task-1"]


@pytest.mark.parametrize("stop", STOPS)
async def test_an_answer_that_commits_before_a_stop_is_stopped(
    make_asking, caplog, stop
):
    """The stop read a waiting Step; the answer then resumed its call."""
    agent = HeldAgent(asks=1)
    rig = await make_asking(agent)
    async with rig.client() as client:
        race = await _asked(rig, client)
        late = CommitHold(rig.mongo, at="start")
        stopping = asyncio.create_task(race.write(stop))
        await late.wait()
        assert (await race.write("Oslo")).status_code == 200
        await until(lambda: agent.held == 1)
        late.release.set()
        response = await stopping
        assert response is None or response.status_code == 200
        agent.release.set()
        await rig.settle()
        if stop == "delete":
            assert await race.is_gone()
        else:
            end = COMPLETED if stop == "expiry" else ENDS[stop]
            assert await race.reads() == end
            assert await race.frames() == [WORKING, ASKED, WORKING, end]
            (question,) = await race.rows("core_questions")
            assert question["status"] == "answered"
    told = [] if stop == "expiry" else ["CancelTask task-1"]
    assert agent.log == ["stream_closed", "stream_closed", *told]
    assert len(agent.messages) == 2
    assert _dropped(caplog) == []


@pytest.mark.parametrize("first", ["pause", "stop"])
@pytest.mark.parametrize("stop", PAUSE_STOPS)
async def test_a_pause_against_a_stop(make_asking, caplog, stop, first):
    rig = await make_asking()
    _asks(rig)
    async with rig.client() as client:
        pause = CommitHold(rig.mongo, at="start", skip=1)
        session_id = (await rig.send(client)).json()["session_id"]
        race = _Asked(rig, client, session_id, "req-1", None)
        await pause.wait()
        if first == "pause":
            late = CommitHold(rig.mongo, at="start")
            stopping = asyncio.create_task(race.write(stop))
            await late.wait()
            pause.release.set()
            await rig.settle()
            assert await race.reads() == ASKED
            late.release.set()
            response = await stopping
        else:
            response = await race.write(stop)
            pause.release.set()
        assert response.status_code == 200
        await rig.settle()
        if stop == "delete":
            assert await race.is_gone()
        else:
            assert await race.reads() == ENDS[stop]
            asked = [ASKED] if first == "pause" else []
            assert await race.frames() == [WORKING, *asked, ENDS[stop]]
            questions = await race.rows("core_questions")
            assert [q["status"] for q in questions] == ["canceled"] * len(asked)
            (call,) = await race.rows("core_agent_calls")
            assert call["state"] == "canceled"
    assert _dropped(caplog) == ([] if first == "pause" else [("pause", "lost")])
    assert rig.stub.canceled_task_ids == ["task-1"]
    assert rig.stub.send_count == 1


@pytest.mark.parametrize(("one", "other"), REPLY_PAIRS)
async def test_two_writes_at_once_end_the_agents_question_once(
    make_asking, caplog, one, other
):
    rig = await make_asking()
    async with rig.client() as client:
        for number in range(ROUNDS):
            _asks(rig)
            race = await _asked(rig, client, f"req-{number}")
            before = rig.stub.send_count, len(rig.stub.canceled_task_ids)
            names = [one, other] if number % 2 else [other, one]
            responses = await asyncio.gather(
                race.write(names[0]), _after(number * 0.0005, race.write(names[1]))
            )
            await rig.settle()
            await _replied_once(race, names, responses, *before)
    assert not rig.step_path.execution._running
    assert "failed" not in [why for _change, why in _dropped(caplog)]


async def _replied_once(
    race: _Asked, names: list[str], responses: list, sends: int, cancels: int
) -> None:
    """As ``_ended_once``, for an agent's question: at most one answer got to the
    agent, and an agent left waiting was told."""
    rig = race.rig
    answered = _taken(names, responses, REPLIES)
    stop = next((name for name in names if name not in REPLIES), None)
    sent = rig.stub.send_count - sends
    told = len(rig.stub.canceled_task_ids) - cancels
    if not answered:
        assert (sent, told) == (0, 1)
    elif stop in (None, "expiry"):
        assert (sent, told) == (1, 0)
    else:
        # The stop came before the message, during the exchange, or after it.
        assert sent <= 1 and told <= 1 and sent + told >= 1
    if stop == "delete":
        assert await race.is_gone()
        return
    (question,) = await race.rows("core_questions")
    if answered:
        assert question["status"] == "answered"
        assert question["answer_text"] == answered[0]
    else:
        assert question["status"] == ("expired" if stop == "expiry" else "canceled")
    (call,) = await race.rows("core_agent_calls")
    assert call["state"] not in ("running", "waiting")
    end = await race.reads()
    if not answered:
        assert end == ENDS[stop]
    elif stop in (None, "expiry"):
        assert end == COMPLETED
    else:
        assert end in (COMPLETED, ENDS[stop])
    again = [WORKING] if answered else []
    assert await race.frames() == [WORKING, ASKED, *again, end]
    if stop is not None:
        await _stopped(race, stop, responses[names.index(stop)], end)


@pytest.mark.parametrize("stop", PAUSE_STOPS)
async def test_a_pause_and_a_stop_at_once(make_asking, caplog, stop):
    rig = await make_asking()
    async with rig.client() as client:
        for number in range(ROUNDS):
            rig.stub.script.clear()
            _asks(rig)
            told = len(rig.stub.canceled_task_ids)
            response = await rig.send(client, f"req-{number}")
            session_id = response.json()["session_id"]
            race = _Asked(rig, client, session_id, f"req-{number}", None)
            await _after(number * 0.001, race.write(stop))
            await rig.settle()
            told = len(rig.stub.canceled_task_ids) - told
            assert told <= 1
            if stop == "delete":
                assert await race.is_gone()
                continue
            assert await race.reads() == ENDS[stop]
            questions = await race.rows("core_questions")
            (call,) = await race.rows("core_agent_calls")
            assert call["state"] == "canceled"
            asked = [ASKED] * len(questions)
            assert await race.frames() == [WORKING, *asked, ENDS[stop]]
            if questions:
                assert [q["status"] for q in questions] == ["canceled"]
                assert told == 1
    assert not rig.step_path.execution._running
    assert "failed" not in [why for _change, why in _dropped(caplog)]
