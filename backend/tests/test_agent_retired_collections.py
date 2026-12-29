"""A start drops the capability issues that an older version stored."""

from __future__ import annotations

import pytest

from agent.repository import drop_capability_issues
from tests._core_mongo import MONGO_KINDS, core_mongo

KEPT = ("agents", "agent_groups", "agent_capability_issues_backup")


@pytest.fixture(params=MONGO_KINDS)
async def mongo(request):
    async with core_mongo(request.param) as mongo:
        yield mongo


async def test_the_start_drops_the_capability_issues_and_nothing_else(mongo):
    for name in ("agent_capability_issues", *KEPT):
        await mongo.collection(name).insert_one({"agent_id": "a"})

    for _start in range(2):
        await drop_capability_issues(mongo)

        assert await mongo.collection("agent_capability_issues").count({}) == 0
        for name in KEPT:
            assert await mongo.collection(name).count({}) == 1, name


async def test_a_new_install_has_nothing_to_drop(mongo):
    await drop_capability_issues(mongo)

    assert await mongo.collection("agent_capability_issues").count({}) == 0
