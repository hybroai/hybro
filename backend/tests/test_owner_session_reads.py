"""The owner's list of Sessions and the 30-day usage read.

Old times and long Sessions are stored through ``EventLog.commit``: the fake
refuses direct writes to ``core_*``. The route tests run on the fake and on a
real MongoDB, which returns times without a zone.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from common.utils.time import utcnow
from session import service as session_service
from session.models import SessionRecord, StepRecord, StepState
from session.steps import whole_ms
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
    assert await listed(active_since=since) == ["a", "b", "both"]
    later = (NOW - 2 * DAY + timedelta(milliseconds=1)).isoformat()
    assert await listed(active_since=later) == ["a", "b"]
    assert await listed(
        active_since=since, client_id="c1", agent_id="a1", rule_id="r1"
    ) == ["both"]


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
        ("agent_id", ""),
        ("agent_id", "secret-word" * 30),
        ("agent_id", ["secret-word"] * 101),
        ("rule_id", ""),
        ("rule_id", "secret-word" * 30),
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
