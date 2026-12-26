"""The owner's list of Sessions and the 30-day usage read.

Old times and long Sessions are stored through ``EventLog.commit``: the fake
refuses direct writes to ``core_*``. The route tests run on the fake and on a
real MongoDB, which returns times without a zone.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from common.utils.time import utcnow
from session.models import SessionRecord, StepRecord, StepState
from tests._core_mongo import MONGO_KINDS, core_mongo
from tests._step_rig import AGENT_ID, StepRig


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
    at = at or utcnow()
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
