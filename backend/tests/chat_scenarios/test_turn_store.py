"""The turn store's stored shape on a real replica-set MongoDB: a full
``loop_state`` with microsecond datetimes and a frozen catalog that holds the
``$schema`` key, written through the store's ``$set`` and read back.

It has its own MongoDB fixture, not the ``rig`` fixture (no app subprocess),
and fresh ids per run, since the CI job runs the suite twice.
"""

from __future__ import annotations

import os
import secrets

import pytest
import pytest_asyncio

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def mongo():
    url = os.environ.get("HYBRO_TEST_MONGO_URL")
    if not url:
        if os.environ.get("CI"):
            pytest.fail("HYBRO_TEST_MONGO_URL must name a replica-set MongoDB in CI")
        pytest.skip("set HYBRO_TEST_MONGO_URL to a throwaway replica-set MongoDB")

    from dal.mongo.client import MongoDALImpl

    name = f"hybro_turn_store_{secrets.token_hex(6)}"
    dal = MongoDALImpl(url=url, db_name=name)
    await dal.connect()
    try:
        yield dal
    finally:
        client = dal._client
        if client is not None:
            await client.drop_database(name)
        await dal.close()


async def test_a_full_loop_state_round_trips_equal_on_mongodb(mongo):
    from chat.orchestrator.repository import MongoChatTurnStore
    from chat.orchestrator.task import TurnTask
    from chat.orchestrator.turns import new_turn_id
    from tests.test_chat_orchestrator_stores import _loop_state, turn

    store = MongoChatTurnStore(mongo)
    await store.ensure_indexes()
    record = await store.insert(
        turn(turn_id=new_turn_id(), room_id=f"room-{secrets.token_hex(4)}")
    )
    task = TurnTask(record, store, apply=lambda message: None)

    written = await task.write({"loop_state": _loop_state(), "status": "running"})
    stored = await store.get(record.turn_id)

    assert stored == written == task.turn
    schema = stored.loop_state.tool_catalog.entries[0].definition.input_schema
    assert schema["$schema"].startswith("https://")
    assert stored.loop_state.transcript[0].created_at.microsecond == 123_000
