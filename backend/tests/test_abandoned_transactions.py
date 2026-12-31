"""A writer killed inside a transaction holds up its log for a few seconds only.

MongoDB keeps the transaction, and its lock on the log's counter, until the
transaction is older than ``transactionLifetimeLimitSeconds``. The test gives
its throwaway server, until it stops, the value the image's ``mongod`` starts with.
"""

from __future__ import annotations

import asyncio
import multiprocessing
import os
from typing import Any

import pytest

from delivery.room_events import MongoRoomEventStore
from events import MongoEventLog
from runtime_entrypoint import TRANSACTION_LIFETIME_SECONDS
from tests._core_mongo import core_mongo, replica_url

pytestmark = pytest.mark.integration

# MongoDB ends the transaction within 1.5 times the limit.
NEXT_WRITE_SECONDS = 15
KILLED = 137


async def _append_to_room(mongo: Any) -> int:
    appended = await MongoRoomEventStore(mongo=mongo).append(
        conversation_id="r1", kind="run_event", payload_public={}
    )
    return appended.room_seq


async def _commit_to_session(mongo: Any) -> int:
    async def write(change: Any) -> int:
        return await change.event(record="test", record_id="a", state="x", data={})

    return await MongoEventLog(mongo).commit("s1", write)


WRITERS = {"room": _append_to_room, "session": _commit_to_session}


def _write_and_die(url: str, database: str, log: str) -> None:
    """The process of a backend that is killed right before a commit."""
    from motor.motor_asyncio import AsyncIOMotorClientSession

    from dal.mongo.client import MongoDALImpl

    async def die(_session: Any) -> None:
        os._exit(KILLED)

    async def run() -> None:
        mongo = MongoDALImpl(url=url, db_name=database)
        await mongo.connect()
        await WRITERS[log](mongo)

    AsyncIOMotorClientSession.commit_transaction = die  # type: ignore[method-assign]
    asyncio.run(run())


@pytest.fixture
async def mongo():
    """A new database on a server with the limit of the image's ``mongod``."""
    async with core_mongo("replica_set") as mongo:
        await MongoRoomEventStore(mongo=mongo).ensure_indexes()
        await MongoEventLog(mongo).ensure_indexes()
        await mongo._client.admin.command(
            {
                "setParameter": 1,
                "transactionLifetimeLimitSeconds": TRANSACTION_LIFETIME_SECONDS,
            }
        )
        yield mongo


@pytest.mark.parametrize("log", WRITERS)
async def test_the_next_write_after_a_kill_goes_through_soon(mongo, log):
    write = WRITERS[log]
    assert await write(mongo) == 1
    writer = multiprocessing.get_context("spawn").Process(
        target=_write_and_die,
        args=(replica_url(), mongo._db_name, log),
        daemon=True,
    )
    writer.start()
    await asyncio.to_thread(writer.join, 30)
    assert writer.exitcode == KILLED

    # The killed writer's seq was not used.
    assert await asyncio.wait_for(write(mongo), NEXT_WRITE_SECONDS) == 2
