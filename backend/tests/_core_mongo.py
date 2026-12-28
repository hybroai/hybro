"""The two databases the ``core_*`` contract tests run on.

Each test runs on the fake Mongo and, marked ``integration``, on a throwaway
replica set named by ``HYBRO_TEST_MONGO_URL`` (under ``CI`` a missing URL
fails). A test module makes its own ``mongo`` fixture of these:

    @pytest.fixture(params=MONGO_KINDS)
    async def mongo(request):
        async with core_mongo(request.param) as mongo:
            yield mongo
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from tests.fakes.mongo_collection import FakeMongo

MONGO_KINDS = ["fake", pytest.param("replica_set", marks=pytest.mark.integration)]


def replica_url() -> str:
    """The throwaway replica set; without one the test skips, or fails in CI."""
    url = os.environ.get("HYBRO_TEST_MONGO_URL")
    if not url:
        if os.environ.get("CI"):
            pytest.fail("HYBRO_TEST_MONGO_URL must name a replica-set MongoDB in CI")
        pytest.skip("set HYBRO_TEST_MONGO_URL to a throwaway replica-set MongoDB")
    return url


@asynccontextmanager
async def core_mongo(kind: str) -> AsyncIterator[Any]:
    """A new database of this kind, dropped at the end."""
    if kind == "fake":
        yield FakeMongo()
        return
    from dal.mongo.client import MongoDALImpl

    name = f"hybro_core_test_{uuid.uuid4().hex[:12]}"
    dal = MongoDALImpl(url=replica_url(), db_name=name)
    await dal.connect()
    try:
        yield dal
    finally:
        await dal._client.drop_database(name)
        await dal.close()


__all__ = ["MONGO_KINDS", "core_mongo", "replica_url"]
