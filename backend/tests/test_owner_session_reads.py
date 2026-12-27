"""The owner's list of Sessions and the 30-day usage read.

Old times and long Sessions are stored through ``EventLog.commit``: the fake
refuses direct writes to ``core_*``. The route tests run on the fake and on a
real MongoDB, which returns times without a zone.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from itertools import pairwise
from typing import Any
from zoneinfo import ZoneInfo, reset_tzpath

import pytest

from common.utils.time import utcnow
from session import service as session_service
from session.models import SessionRecord, StepRecord, StepState, StepSummary
from session.steps import whole_ms
from session.usage import UsageCount
from tests._core_mongo import MONGO_KINDS, core_mongo
from tests._step_rig import AGENT_ID, StepRig
from tests.fakes.mongo_collection import FakeMongo

DAY = timedelta(days=1)
NOW = whole_ms(utcnow())


@pytest.fixture(params=MONGO_KINDS)
async def mongo(request):
    async with core_mongo(request.param) as mongo:
        yield mongo


@pytest.fixture
async def rig(mongo, make_rig) -> StepRig:
    return await make_rig(mongo=mongo)


def step(
    state: StepState = "done",
    code: str | None = None,
    *,
    agent: str | None = AGENT_ID,
    rule: str | None = None,
) -> dict[str, Any]:
    """The fields of a stored Step that the owner's reads look at."""
    return {"state": state, "code": code, "agent_id": agent, "rule_id": rule}


async def store(
    rig: StepRig,
    session_id: str,
    *steps: dict[str, Any],
    at: datetime | None = None,
    client: str = "no_token",
    status: str = "open",
) -> str:
    """Store a Session with these Steps, last active ``at``; its id."""
    at = whole_ms(at or utcnow())
    record = SessionRecord(
        session_id=session_id,
        client_id=client,
        client_label=None,
        title=None,
        status=status,
        opened_at=at,
        last_activity_at=at,
        closed_at=at if status == "closed" else None,
    )
    service = rig.step_path.sessions

    async def write(change) -> None:
        await service._sessions.create(change, record)
        for number, fields in enumerate(steps, 1):
            code = fields["code"]
            await service._steps.create(
                change,
                StepRecord(
                    session_id=session_id,
                    step_id=f"{session_id}-{number}",
                    client_id=client,
                    opened_session=number == 1,
                    prompt="the prompt",
                    agent_id=fields["agent_id"],
                    agent_name=None,
                    subnet_id=None,
                    skill_id=None,
                    skill_name=None,
                    time_limit_seconds=None,
                    fingerprint="f",
                    state=fields["state"],
                    sent_at=at,
                    call_id=None,
                    seq=number,
                    rule_id=fields["rule_id"],
                    error={"code": code, "message": None} if code else None,
                ),
            )

    await rig.step_path.events.commit(session_id, write)
    return session_id


async def get(rig: StepRig, path: str, **params: Any) -> dict[str, Any]:
    async with rig.client() as client:
        response = await client.get(path, params=params)
    assert response.status_code == 200, response.text
    return response.json()


# -- the list ----------------------------------------------------------------------


async def test_a_list_reads_the_steps_of_all_its_rows_at_once(make_rig):
    rig = await make_rig()
    token = await rig.clients.create("Robot")
    for n in range(60):
        await store(rig, f"s{n}", step(), step("failed", "x"), client=token.client_id)
    steps = rig.mongo.collection("core_steps")
    find, queries = steps.find, []

    async def counted(query, **kwargs):
        queries.append(query)
        return await find(query, **kwargs)

    steps.find = counted
    listed = await get(rig, "/sessions")
    assert [row["state"] for row in listed["sessions"]] == ["failed"] * 60
    assert len(queries) == 1
    async with rig.client(token=token.token) as robot:
        mine = (await robot.get("/sessions/mine")).json()
    assert [row["state"] for row in mine["sessions"]] == ["failed"] * 50
    assert len(queries) == 2


@pytest.fixture
def limit_two(monkeypatch):
    monkeypatch.setattr(session_service, "LIST_LIMIT", 2)


def ids(listed: dict[str, Any]) -> list[str]:
    return [row["session_id"] for row in listed["sessions"]]


async def test_a_row_says_why_and_has_a_dot_for_each_message(rig):
    await store(
        rig, "s", step(), step("canceled", "client_canceled", agent=None), at=NOW
    )
    await store(rig, "empty", at=NOW - DAY)
    row, empty = (await get(rig, "/sessions"))["sessions"]
    assert (row["state"], row["reason"]) == ("failed", "canceled:client_canceled")
    assert row["total_steps"] == 2
    assert row["steps"] == [
        {
            "step_id": "s-1",
            "number": 1,
            "agent_id": AGENT_ID,
            "state": "completed",
            "reason": None,
        },
        {
            "step_id": "s-2",
            "number": 2,
            "agent_id": None,
            "state": "failed",
            "reason": "canceled:client_canceled",
        },
    ]
    assert (empty["state"], empty["reason"]) == ("open", None)
    assert (empty["total_steps"], empty["steps"]) == (0, [])


@pytest.mark.parametrize(
    ("states", "numbers"),
    [
        (["done"] * 10, list(range(1, 11))),
        (["done"] * 11, [1, 10, 11]),
        (["done"] * 4 + ["denied"] + ["done"] * 6, [1, 5, 10, 11]),
        # The first, the 17 newest others that did not complete, the last two.
        (["failed"] * 60, [1, *range(42, 59), 59, 60]),
    ],
)
async def test_a_long_session_shows_the_dots_that_matter(rig, states, numbers):
    await store(rig, "s", *(step(state) for state in states))
    (row,) = (await get(rig, "/sessions"))["sessions"]
    assert [dot["number"] for dot in row["steps"]] == numbers
    assert [dot["step_id"] for dot in row["steps"]] == [f"s-{n}" for n in numbers]
    assert row["total_steps"] == len(states)


async def test_each_filter_and_all_together(rig):
    await store(rig, "a", step(agent="a1"), at=NOW)
    await store(rig, "b", step(agent="a2"), at=NOW - DAY, client="c1")
    # The agent and the rule are on two messages of the Session.
    await store(
        rig,
        "both",
        step(agent="a1"),
        step("denied", "denied_by_rule", agent="a3", rule="r1"),
        at=NOW - 2 * DAY,
        client="c1",
    )
    await store(rig, "asked", step(agent="a2", rule="r1"), at=NOW - 3 * DAY)

    async def listed(**params: Any) -> list[str]:
        answer = await get(rig, "/sessions", **params)
        assert answer["total"] == len(answer["sessions"])
        assert (answer["has_more"], answer["next_cursor"]) == (False, None)
        return ids(answer)

    assert await listed() == ["a", "b", "both", "asked"]
    assert await listed(agent_id="a1") == ["a", "both"]
    assert await listed(agent_id=["a1", "a2"]) == ["a", "b", "both", "asked"]
    assert await listed(agent_id="gone") == []
    assert await listed(rule_id="r1") == ["both", "asked"]
    assert await listed(rule_id="r1", agent_id="a1") == ["both"]
    assert await listed(client_id="c1", agent_id="a1") == ["both"]
    since = (NOW - 2 * DAY).isoformat()
    for text in (
        since,
        since.replace("+00:00", "Z"),
        (NOW - 2 * DAY).astimezone(timezone(timedelta(hours=2))).isoformat(),
    ):
        assert await listed(active_since=text) == ["a", "b", "both"]
    later = (NOW - 2 * DAY + timedelta(milliseconds=1)).isoformat()
    assert await listed(active_since=later) == ["a", "b"]
    assert await listed(
        active_since=since, client_id="c1", agent_id="a1", rule_id="r1"
    ) == ["both"]


async def test_failed_lists_the_sessions_the_usage_counts_as_failed(
    rig, limit_two, monkeypatch
):
    # The Steps are read for two Sessions at a time.
    monkeypatch.setattr(session_service, "USAGE_CHUNK", 2)
    failed = step("failed", "agent_failed", agent="a1", rule="r1")
    await store(rig, "open", failed, at=NOW)
    await store(rig, "closed", failed, at=NOW - DAY, status="closed", client="c1")
    await store(rig, "again", step(agent="a2"), failed, at=NOW - 2 * DAY)
    await store(rig, "old", failed, at=NOW - 40 * DAY)
    for name, last in {
        "worked": step(agent="a1"),
        "runs": step("running", agent="a1"),
        "asks": step("waiting_on_client", agent="a1"),
        "waits": step("waiting_on_owner", agent="a1"),
        "canceled": step("canceled", "client_canceled", agent="a1"),
        "denied": step("denied", "denied_by_rule", agent="a1"),
        "refused": step("denied", "refused_by_owner", agent="a1"),
    }.items():
        # Of these only the last message counts.
        before = failed if name in {"worked", "runs", "asks", "waits"} else step()
        await store(rig, name, before, last, at=NOW - DAY)
    await store(rig, "empty", at=NOW)

    usage = await get(rig, "/sessions/usage", time_zone="UTC")
    where = {"failed": "true", "active_since": usage["since"]}
    page = await get(rig, "/sessions", **where)
    assert (ids(page), page["total"], page["has_more"]) == (["open", "closed"], 3, True)
    assert page["total"] == usage["failed"]
    assert [row["state"] for row in page["sessions"]] == ["failed", "closed"]
    older = await get(rig, "/sessions", **where, before=page["next_cursor"])
    assert (ids(older), older["total"], older["has_more"]) == (["again"], 3, False)

    async def listed(**params: Any) -> list[str]:
        answer = await get(rig, "/sessions", **where | params)
        assert answer["total"] == len(answer["sessions"])
        return ids(answer)

    assert await listed(agent_id="a2") == ["again"]
    assert await listed(client_id="c1") == ["closed"]
    assert await listed(client_id="c1", agent_id="a1", rule_id="r1") == ["closed"]
    assert await listed(client_id="gone") == []
    everything = await get(rig, "/sessions", active_since=usage["since"])
    assert everything["total"] == 11
    without = await get(rig, "/sessions", active_since=usage["since"], failed="false")
    assert without == everything


@pytest.mark.parametrize("window", [True, False])
async def test_every_session_is_read_in_pages_and_counts_once(rig, monkeypatch, window):
    monkeypatch.setattr(session_service, "USAGE_CHUNK", 2)
    names = ["s0", "s1", "s2", "s3", "s4", "s5"]
    for n, name in enumerate(names):
        # Three share a last activity: a page ends between them.
        at = NOW - (2 - n // 3) * DAY
        await store(rig, name, step("failed", "agent_failed"), at=at)
    sessions = rig.mongo.collection("core_sessions")
    find, summaries = type(sessions).find, rig.step_path.sessions._steps.summaries
    pages: list[int] = []
    moves = iter(["s1", "s3"])

    async def counted(self, query, **kwargs):
        found = await find(self, query, **kwargs)
        if self.name == sessions.name:
            pages.append(len(found))
        return found

    async def then_active_again(session_ids):
        # Between two pages: first a Session read already, then one that was not.
        found = await summaries(session_ids)
        if name := next(moves, None):
            events, repository = rig.step_path.events, rig.step_path.sessions._sessions
            await events.commit(
                name, lambda change: repository.touch(change, name, at=utcnow())
            )
        return found

    monkeypatch.setattr(type(sessions), "find", counted)
    monkeypatch.setattr(rig.step_path.sessions._steps, "summaries", then_active_again)
    if window:
        usage = await get(rig, "/sessions/usage", time_zone="UTC")
        assert (usage["sessions"], usage["failed"]) == (6, 6)
    else:
        # The filter holds on the later pages too.
        await store(rig, "other", step("failed", "x", agent="a2"), at=NOW)
        listed = await get(rig, "/sessions", failed="true", agent_id=AGENT_ID)
        assert sorted(ids(listed)) == names
        assert listed["total"] == 6
        # The last read is the list itself.
        pages.pop()
    assert len(pages) >= 3 and max(pages) == 2


async def test_a_waiting_session_shows_only_when_it_fits_the_filters(rig, limit_two):
    async with rig.client() as client:
        rule = await rig.rule(client, "ask")
        response = await rig.send(client, "asked")
        waiting = response.json()["session_id"]
        assert response.json()["state"] == "waiting_on_owner"
    later = utcnow() + DAY
    for n in range(3):
        await store(rig, f"s{n}", step(agent="a2"), at=later + n * DAY)

    everything = await get(rig, "/sessions")
    assert ids(everything) == [waiting, "s2", "s1"]
    assert (everything["total"], everything["has_more"]) == (4, True)
    # The cursor is of the last of the newest, not of the waiting one.
    older = await get(rig, "/sessions", before=everything["next_cursor"])
    assert ids(older) == ["s0", waiting]
    assert (older["total"], older["has_more"], older["next_cursor"]) == (4, False, None)

    assert ids(await get(rig, "/sessions", agent_id="a2")) == ["s2", "s1"]
    for params in (
        {"agent_id": AGENT_ID},
        {"rule_id": rule},
        {"rule_id": rule, "agent_id": [AGENT_ID, "a2"]},
    ):
        listed = await get(rig, "/sessions", **params)
        assert (ids(listed), listed["total"]) == ([waiting], 1)
    since = later.isoformat()
    assert ids(await get(rig, "/sessions", active_since=since)) == ["s2", "s1"]


async def test_older_pages_repeat_and_miss_no_row(rig, limit_two):
    # All but the first have one time: their ids order them.
    await store(rig, "first", step(agent="a1"), at=NOW + DAY)
    for name in "edcba":
        await store(rig, name, step(agent="a1"), at=NOW)
    await store(rig, "other", step(agent="a2"), at=NOW)
    await store(rig, "old", step(agent="a1"), at=NOW - DAY)
    where = {"agent_id": "a1", "active_since": NOW.isoformat()}
    page = await get(rig, "/sessions", **where)
    assert (ids(page), page["total"], page["has_more"]) == (["first", "a"], 6, True)
    assert page["next_cursor"] == f"{int(NOW.timestamp() * 1000)}.a"

    page = await get(rig, "/sessions", **where, before=page["next_cursor"])
    assert (ids(page), page["total"], page["has_more"]) == (["b", "c"], 6, True)

    # One shown before and one not yet shown become active; one is deleted.
    async def write(change) -> None:
        sessions = rig.step_path.sessions._sessions
        await sessions.touch(change, "a", at=NOW + 2 * DAY)
        await sessions.touch(change, "d", at=NOW + 2 * DAY)
        await sessions.delete(change, "c")

    await rig.step_path.events.commit("a", write)
    page = await get(rig, "/sessions", **where, before=page["next_cursor"])
    assert (ids(page), page["total"], page["has_more"]) == (["e"], 5, False)
    assert page["next_cursor"] is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("before", "secret-word"),
        ("before", ".secret-word"),
        ("before", "1.secret word"),
        ("before", "1.secret-word\n"),
        ("before", "12345678901234.secret-word"),
        ("before", ""),
        ("active_since", "secret-word"),
        ("active_since", "2026-01-01T00:00:00"),
        ("active_since", "1999-12-31T23:59:59Z"),
        ("active_since", "2100-01-01T00:00:01Z"),
        # A number is not read as a Unix time.
        ("active_since", "1735689600"),
        ("active_since", "1735689600000"),
        ("active_since", "+1735689600"),
        ("active_since", "1735689600.5"),
        ("active_since", "1.7e9"),
        ("agent_id", ""),
        ("agent_id", "secret-word" * 30),
        ("agent_id", ["secret-word"] * 101),
        ("rule_id", ""),
        ("rule_id", "secret-word" * 30),
        ("failed", "secret-word"),
        ("failed", ""),
    ],
)
async def test_a_bad_list_parameter_is_422_without_an_echo(
    make_rig, field, value, caplog
):
    rig = await make_rig()
    async with rig.client() as client:
        response = await client.get("/sessions", params={field: value})
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert (detail["code"], detail["fields"]) == ("invalid_request", [field])
    assert "secret-word" not in response.text + caplog.text
    if field == "active_since":
        assert value not in response.text


async def test_the_largest_cursor_and_the_limits_of_a_date_are_taken(rig):
    await store(rig, "s", step())
    listed = await get(rig, "/sessions", before="9999999999999.x")
    assert ids(listed) == ["s"]
    assert ids(await get(rig, "/sessions", before="0.x")) == []
    for at, found in (("2000-01-01T00:00:00Z", ["s"]), ("2100-01-01T00:00:00Z", [])):
        assert ids(await get(rig, "/sessions", active_since=at)) == found


@pytest.mark.parametrize(
    ("index", "query"),
    [
        ("core_step_agent_session", {"agent_id": {"$in": [AGENT_ID, "a2"]}}),
        ("core_step_rule_session", {"rule_id": "r1"}),
    ],
)
async def test_the_filters_read_their_index(rig, index, query):
    await store(rig, "s", step(rule="r1"))
    steps = rig.mongo.collection("core_steps")
    indexes = await steps.index_information()
    field = next(iter(query))
    assert [tuple(key) for key in indexes[index]["key"]] == [
        (field, 1),
        ("session_id", 1),
    ]
    if isinstance(rig.mongo, FakeMongo):
        return
    plan = await steps.raw_collection.database.command(
        {
            "explain": {"distinct": steps.name, "key": "session_id", "query": query},
            "verbosity": "queryPlanner",
        }
    )
    winning = str(plan["queryPlanner"]["winningPlan"])
    assert f"'indexName': '{index}'" in winning
    assert "COLLSCAN" not in winning


# -- the counting ------------------------------------------------------------------

UTC_ZONE = ZoneInfo("UTC")
DENIED = step("denied", "denied_by_rule", rule="r1")
REFUSED = step("denied", "refused_by_owner", rule="r1")
WAITING = step("waiting_on_owner", rule="r1")


def record(
    session_id: str = "s",
    at: datetime = NOW,
    client: str = "c1",
    status: str = "open",
) -> SessionRecord:
    return SessionRecord(
        session_id=session_id,
        client_id=client,
        client_label=None,
        title=None,
        status=status,
        opened_at=at,
        last_activity_at=at,
    )


def summaries(*steps: dict[str, Any]) -> list[StepSummary]:
    return [
        StepSummary(
            step_id=f"m{number}",
            agent_id=fields["agent_id"],
            agent_name=None,
            state=fields["state"],
            error_code=fields["code"],
            rule_id=fields["rule_id"],
        )
        for number, fields in enumerate(steps, 1)
    ]


def rule_counts(asked: int = 0, **others: int) -> dict[str, int]:
    return {"asked": asked, "waiting": 0, "refused": 0, "denied": 0} | others


NEITHER, FINISHED, FAILED = (0, 0), (1, 0), (1, 1)


@pytest.mark.parametrize(
    ("steps", "status", "session", "agent", "rule"),
    [
        pytest.param([step()], "open", FINISHED, FINISHED, None, id="completed"),
        pytest.param(
            [step("failed", "agent_failed")], "open", FAILED, FAILED, None, id="failed"
        ),
        pytest.param(
            [step("failed", "agent_failed")],
            "closed",
            FAILED,
            FAILED,
            None,
            id="failed, then the session was closed",
        ),
        pytest.param(
            [step("canceled", "client_canceled")],
            "open",
            NEITHER,
            NEITHER,
            None,
            id="canceled by the client",
        ),
        pytest.param(
            [step("canceled", "session_closed")],
            "closed",
            NEITHER,
            NEITHER,
            None,
            id="stopped by the close",
        ),
        pytest.param(
            [DENIED], "open", NEITHER, NEITHER, rule_counts(denied=1), id="denied"
        ),
        pytest.param(
            [REFUSED], "open", NEITHER, NEITHER, rule_counts(1, refused=1), id="refused"
        ),
        pytest.param(
            [WAITING], "open", NEITHER, NEITHER, rule_counts(1, waiting=1), id="waiting"
        ),
        pytest.param(
            [step("denied", "refused_by_owner")],
            "open",
            NEITHER,
            NEITHER,
            None,
            id="refused, copied from 0.4.x",
        ),
        pytest.param(
            [step(rule="r1")], "open", FINISHED, FINISHED, rule_counts(1), id="approved"
        ),
        pytest.param(
            [step("failed", "question_expired", rule="r1")],
            "open",
            FAILED,
            FAILED,
            rule_counts(1),
            id="asked, no answer in time",
        ),
        pytest.param(
            [step("canceled", "client_canceled", rule="r1")],
            "open",
            NEITHER,
            NEITHER,
            rule_counts(1),
            id="asked, then canceled",
        ),
        pytest.param(
            [step("canceled", "session_closed", rule="r1")],
            "closed",
            NEITHER,
            NEITHER,
            rule_counts(1),
            id="asked, then closed",
        ),
        pytest.param(
            [step("waiting_on_client")], "open", NEITHER, NEITHER, None, id="asks"
        ),
        pytest.param([step("running")], "open", NEITHER, NEITHER, None, id="running"),
        pytest.param(
            [step("failed", "agent_failed"), step()],
            "open",
            FINISHED,
            FAILED,
            None,
            id="failed, then completed",
        ),
        pytest.param(
            [step(), WAITING],
            "open",
            NEITHER,
            FINISHED,
            rule_counts(1, waiting=1),
            id="completed, and another waits",
        ),
        pytest.param(
            [DENIED, DENIED, REFUSED, WAITING],
            "open",
            NEITHER,
            NEITHER,
            rule_counts(2, waiting=1, refused=1, denied=2),
            id="messages, not sessions",
        ),
    ],
)
def test_what_a_session_with_one_agent_counts(steps, status, session, agent, rule):
    count = UsageCount(UTC_ZONE, NOW)
    count.add(record(status=status), summaries(*steps))
    usage = count.usage()
    assert (usage.sessions, usage.finished, usage.failed) == (1, *session)
    assert usage.sessions_by_day == [0] * 29 + [1]
    assert usage.failed_by_day == [0] * 29 + [session[1]]
    (row,) = usage.agents
    assert (row.agent_id, row.sessions) == (AGENT_ID, 1)
    assert (row.finished, row.failed) == agent
    assert row.last_session_at == NOW
    # An agent's days go by the session's outcome.
    assert row.sessions_by_day == usage.sessions_by_day
    assert row.failed_by_day == usage.failed_by_day
    (client,) = usage.clients
    assert (client.client_id, client.sessions) == ("c1", 1)
    assert (client.finished, client.failed) == session
    assert [(a.agent_id, a.sessions) for a in client.agents] == [(AGENT_ID, 1)]
    assert [row.model_dump() for row in usage.rules] == (
        [{"rule_id": "r1", **rule}] if rule else []
    )


def test_a_session_of_two_agents_counts_once_and_in_both_rows():
    count = UsageCount(UTC_ZONE, NOW)
    count.add(
        record(), summaries(step("failed", "agent_failed", agent="a"), step(agent="b"))
    )
    usage = count.usage()
    assert (usage.sessions, usage.finished, usage.failed) == (1, 1, 0)
    assert [(a.agent_id, a.sessions, a.finished, a.failed) for a in usage.agents] == [
        ("a", 1, 1, 1),
        ("b", 1, 1, 0),
    ]
    assert usage.agents[0].failed_by_day == [0] * 30


def test_a_session_without_an_agent_has_no_agent_row():
    count = UsageCount(UTC_ZONE, NOW)
    count.add(record("empty"), [])
    count.add(record("unread"), summaries(step("failed", "x", agent=None)))
    usage = count.usage()
    assert (usage.sessions, usage.finished, usage.failed) == (2, 1, 1)
    assert usage.agents == []
    assert [(c.sessions, c.agents) for c in usage.clients] == [(2, [])]


def test_the_rows_are_in_order_of_their_sessions():
    count = UsageCount(UTC_ZONE, NOW)
    for n, (client, agent) in enumerate(
        [("c2", "b"), ("c2", "a"), ("c1", "c"), ("c3", "c"), ("c3", "a")]
    ):
        rule = f"r{9 - n}"
        count.add(
            record(f"s{n}", NOW - n * DAY, client),
            summaries(step(agent=agent, rule=rule)),
        )
    usage = count.usage()
    assert [(a.agent_id, a.sessions) for a in usage.agents] == [
        ("a", 2),
        ("c", 2),
        ("b", 1),
    ]
    assert usage.agents[0].last_session_at == NOW - DAY
    assert [c.client_id for c in usage.clients] == ["c2", "c3", "c1"]
    assert [a.agent_id for a in usage.clients[0].agents] == ["a", "b"]
    assert [r.rule_id for r in usage.rules] == ["r5", "r6", "r7", "r8", "r9"]


def test_an_agents_last_session_does_not_hang_on_the_order():
    count = UsageCount(UTC_ZONE, NOW)
    for n in (2, 0, 1):
        count.add(record(f"s{n}", NOW - n * DAY), summaries(step()))
    usage = count.usage()
    assert usage.agents[0].last_session_at == NOW
    assert usage.clients[0].agents[0].last_session_at == NOW


# -- the days ----------------------------------------------------------------------


def at(text: str) -> datetime:
    return datetime.fromisoformat(text)


def day_of(count: UsageCount, *times: str) -> list[str]:
    """The day each time is counted on."""
    days = []
    for time in times:
        before = list(count.usage().sessions_by_day)
        count.add(record(at=at(time)), [])
        after = count.usage()
        ((day, _),) = [
            (day, new)
            for day, old, new in zip(
                after.days, before, after.sessions_by_day, strict=True
            )
            if new != old
        ]
        days.append(day.isoformat())
    return days


@pytest.mark.parametrize(
    ("zone", "now", "since", "days"),
    [
        # Dates of the past, whose rules no new time-zone data changes.
        # November 3 has 25 hours: 04:00Z to 05:00Z the next day.
        (
            "America/New_York",
            "2024-11-20T12:00:00Z",
            "2024-10-22T04:00:00Z",
            {
                "2024-11-03T03:59:59.999Z": "2024-11-02",
                "2024-11-03T04:00:00Z": "2024-11-03",
                "2024-11-04T04:59:59.999Z": "2024-11-03",
                "2024-11-04T05:00:00Z": "2024-11-04",
            },
        ),
        # March 10 has 23 hours: 05:00Z to 04:00Z the next day.
        (
            "America/New_York",
            "2024-03-20T12:00:00Z",
            "2024-02-20T05:00:00Z",
            {
                "2024-03-10T04:59:59.999Z": "2024-03-09",
                "2024-03-10T05:00:00Z": "2024-03-10",
                "2024-03-11T03:59:59.999Z": "2024-03-10",
                "2024-03-11T04:00:00Z": "2024-03-11",
            },
        ),
        # September 8, the first day, starts at 01:00: its midnight is skipped.
        (
            "America/Santiago",
            "2024-10-07T12:00:00Z",
            "2024-09-08T04:00:00Z",
            {
                "2024-09-08T04:00:00Z": "2024-09-08",
                "2024-09-09T02:59:59.999Z": "2024-09-08",
                "2024-09-09T03:00:00Z": "2024-09-09",
            },
        ),
        # November 3, the first day, has its midnight twice.
        (
            "America/Havana",
            "2024-12-02T12:00:00Z",
            "2024-11-03T04:00:00Z",
            {
                "2024-11-03T04:00:00Z": "2024-11-03",
                "2024-11-03T05:00:00Z": "2024-11-03",
                "2024-11-04T04:59:59.999Z": "2024-11-03",
                "2024-11-04T05:00:00Z": "2024-11-04",
            },
        ),
        # Ahead of UTC, it is already the 26th.
        (
            "Pacific/Auckland",
            "2024-12-25T11:00:00Z",
            "2024-11-26T11:00:00Z",
            {
                "2024-11-26T11:00:00Z": "2024-11-27",
                "2024-12-25T10:59:59.999Z": "2024-12-25",
                "2024-12-25T11:00:00Z": "2024-12-26",
            },
        ),
    ],
)
def test_the_days_are_those_of_the_time_zone(zone, now, since, days):
    count = UsageCount(ZoneInfo(zone), at(now))
    assert count.since == at(since)
    assert count.since.utcoffset() == timedelta()
    usage = count.usage()
    assert len(usage.days) == 30
    assert usage.days[-1] == at(now).astimezone(ZoneInfo(zone)).date()
    assert {b - a for a, b in pairwise(usage.days)} == {DAY}
    assert day_of(count, *days) == list(days.values())


def test_an_activity_after_today_is_on_the_last_day():
    count = UsageCount(UTC_ZONE, NOW)
    count.add(record(at=NOW + 3 * DAY), summaries(step()))
    usage = count.usage()
    assert usage.sessions_by_day == [0] * 29 + [1]
    assert usage.agents[0].sessions_by_day == [0] * 29 + [1]


# -- the usage route ---------------------------------------------------------------


@pytest.fixture
def image_zones():
    """Read time zones as the image does, which has only the package's."""
    ZoneInfo.clear_cache()
    reset_tzpath(to=[])
    yield
    reset_tzpath()
    ZoneInfo.clear_cache()


async def usage_of(rig: StepRig, zone: str = "America/New_York") -> dict[str, Any]:
    return await get(rig, "/sessions/usage", time_zone=zone)


async def test_the_usage_of_a_new_hybro_is_all_zero(rig, image_zones):
    usage = await usage_of(rig)
    zone = ZoneInfo("America/New_York")
    today = datetime.now(zone).date()
    assert usage.pop("days") == [str(today - n * DAY) for n in reversed(range(30))]
    since = datetime.combine(today - 29 * DAY, datetime.min.time(), zone)
    assert at(usage["since"]) == since
    assert usage.pop("since").endswith("Z")
    assert usage == {
        "sessions": 0,
        "finished": 0,
        "failed": 0,
        "sessions_by_day": [0] * 30,
        "failed_by_day": [0] * 30,
        "agents": [],
        "clients": [],
        "rules": [],
    }


async def test_the_usage_counts_thirty_days(rig, image_zones, monkeypatch):
    # The Steps are read for two Sessions at a time.
    monkeypatch.setattr(session_service, "USAGE_CHUNK", 2)
    before = await usage_of(rig)
    since = at(before["since"])
    zone = ZoneInfo("America/New_York")
    last = datetime.fromisoformat(before["days"][-1]).replace(tzinfo=zone)
    last = last.astimezone(UTC)
    await store(rig, "new", step(agent="a1"), step(agent="a2"), at=last, client="c1")
    await store(rig, "failed", step("failed", "x", agent="a1"), at=last)
    await store(rig, "first", step(agent="a1", rule="r1"), at=since)
    await store(rig, "closed", step(agent="a1"), at=since + DAY, status="closed")
    await store(rig, "empty", at=since)
    await store(rig, "old", step(agent="a1"), at=since - timedelta(milliseconds=1))
    await store(rig, "deleted", step(agent="a1"), at=last)
    async with rig.client() as client:
        assert (await client.delete("/sessions/deleted/record")).status_code == 200

    usage = await usage_of(rig)
    assert (usage["sessions"], usage["finished"], usage["failed"]) == (5, 4, 1)
    assert usage["sessions_by_day"] == [2, 1] + [0] * 27 + [2]
    assert usage["failed_by_day"] == [0] * 29 + [1]
    first, second = usage["agents"]
    assert first == {
        "agent_id": "a1",
        "sessions": 4,
        "finished": 4,
        "failed": 1,
        "last_session_at": usage["clients"][0]["agents"][0]["last_session_at"],
        "sessions_by_day": [1, 1] + [0] * 27 + [2],
        "failed_by_day": [0] * 29 + [1],
    }
    assert (
        first["last_session_at"].endswith("Z") and at(first["last_session_at"]) == last
    )
    assert (second["agent_id"], second["sessions"]) == ("a2", 1)
    assert [
        (c["client_id"], c["sessions"], c["finished"], c["failed"])
        for c in usage["clients"]
    ] == [("no_token", 4, 3, 1), ("c1", 1, 1, 0)]
    assert usage["rules"] == [
        {"rule_id": "r1", "asked": 1, "waiting": 0, "refused": 0, "denied": 0}
    ]
    # A page puts an agent's count next to its filtered list.
    for agent in (first, second):
        listed = await get(
            rig,
            "/sessions",
            agent_id=agent["agent_id"],
            active_since=usage["since"],
        )
        assert listed["total"] == agent["sessions"]


@pytest.mark.parametrize(
    "zone",
    [
        None,
        "",
        "Secret/Word",
        "America",
        "America/",
        "/etc/passwd",
        "../../etc/passwd",
        "Secret Word",
        "Secret" * 11,
        "tzdata/zones",
        "zones",
        "zone1970.tab",
    ],
)
async def test_a_bad_time_zone_is_422_without_an_echo(
    make_rig, image_zones, zone, caplog
):
    rig = await make_rig()
    async with rig.client() as client:
        response = await client.get(
            "/sessions/usage", params={} if zone is None else {"time_zone": zone}
        )
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert (detail["code"], detail["fields"]) == ("invalid_request", ["time_zone"])
    for word in ("Secret", "America/", "passwd", "zone1970"):
        assert word not in caplog.text + response.text.replace("America/New_York", "")
