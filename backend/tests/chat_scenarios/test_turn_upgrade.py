"""The upgrade on the real app and MongoDB (B7 plan 3.7, 6.2).

A database from before the switch can hold chat Runs of ``fast`` or
``ultimate`` the old path made. The rig's kernel has no scripted model, so
it cannot make them: with the app stopped, the scenario writes each Run
through ``MongoOrchestratorRunStore``, with its user message and the
``processing`` status row the old send logged, copied from a turn the rig
ran first. Then the app starts:

- the ``awaiting_user`` ``ultimate`` Run, the ``running`` ``fast`` Run with
  a lapsed driver lease and the dormant ``waiting_external`` ``fast`` Run
  with no ledger call are canceled, with ``run_settled`` in their rooms;
- the ``finalizing`` Run whose lapsed claim is a driver's ends ``failed``
  ``interrupted``;
- the dormant ``passthrough`` Run in a Session room is left as it is;
- the startup log carries the counts, and the store read's plan uses the
  partial index;
- then a message in each chat room is accepted and runs on the new path.

A database from before the retirement of ``context_memory`` also holds its
two collections: the start drops them, and nothing makes them again.

Cards, ledger calls and remote cancels are the in-process tests'
(``tests/test_model_loop_upgrade.py``, ``test_model_loop_upgrade_cards.py``).
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
from datetime import timedelta
from typing import Any

import pytest

from common.utils.time import utcnow
from tests.chat_scenarios.checks import finished, marker

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]

UPGRADE_SECONDS = 90.0
CANCELED_KINDS = ("awaiting", "running", "waiting")
INDEX = "orchestrator_active_room_model_loop_unique"


def _replaced(value: Any, swaps: dict[str, str]) -> Any:
    """``value`` with each string of ``swaps`` replaced, at any depth."""

    if isinstance(value, str):
        return swaps.get(value, value)
    if isinstance(value, dict):
        return {key: _replaced(item, swaps) for key, item in value.items()}
    if isinstance(value, list):
        return [_replaced(item, swaps) for item in value]
    return value


def _run(kind: str, room_id: str, message_id: str, request_id: str) -> Any:
    from execution.orchestrator.models import (
        FrozenToolCatalogSnapshot,
        RecoveryClaim,
    )
    from tests._orchestrator_helpers import make_run

    now = utcnow()
    dormant = RecoveryClaim(next_attempt_at=now + timedelta(days=3650))
    lapsed = RecoveryClaim(
        owner_id=f"session:old-driver-{secrets.token_hex(3)}",
        lease_expires_at=now - timedelta(minutes=5),
        next_attempt_at=now - timedelta(minutes=5),
    )
    status, profile_id, claim = {
        "awaiting": ("awaiting_user", "ultimate", dormant),
        "running": ("running", "fast", lapsed),
        "waiting": ("waiting_external", "fast", dormant),
        "finalizing": ("finalizing", "fast", lapsed),
        "passthrough": ("awaiting_user", "passthrough", dormant),
    }[kind]
    base = make_run(profile_id=profile_id)
    return base.model_copy(
        update={
            "run_id": f"upgrade-{kind}-{secrets.token_hex(4)}",
            "session_id": f"session-{secrets.token_hex(4)}",
            "conversation_id": room_id,
            "client_request_id": request_id,
            "status": status,
            "candidate_scope": base.candidate_scope.model_copy(
                update={"conversation_id": room_id}
            ),
            "request": base.request.model_copy(
                update={
                    "user_message_id": message_id,
                    "request_fingerprint": f"fingerprint-{secrets.token_hex(4)}",
                }
            ),
            "tool_catalog": FrozenToolCatalogSnapshot(
                catalog_id=f"catalog-{kind}", entries=[], created_at=now
            ),
            "recovery_claim": claim,
            "created_at": now,
            "updated_at": now,
        }
    )


async def _template(rig, agent_id: str) -> dict[str, Any]:
    """A turn the rig runs first: its room's stored shapes to copy."""

    room_id = await rig.create_room([agent_id])
    request_id = secrets.token_hex(8)
    tag = marker("one_call")
    ack = await rig.send(room_id, f"hi {tag}", client_request_id=request_id)
    assert ack["success"] is True, ack
    done = await finished(rig, room_id, request_id, tag)
    (message,) = await rig.find("room_user_messages", {"message_id": ack["message_id"]})
    processing = next(
        row
        for row in done.rows
        if row["kind"] == "processing_status"
        and row["payload_public"]["status"] == "processing"
    )
    response = await rig.owner.get(
        f"{rig.api_url}/sessions/{done.turn['session_id']}/record"
    )
    response.raise_for_status()
    return {
        "room_id": room_id,
        "request_id": request_id,
        "message_id": ack["message_id"],
        "message": message,
        "processing": processing["payload_public"],
        "session_room": response.json()["conversation_id"],
    }


async def _write_old_runs(rig, template: dict[str, Any], rooms: dict[str, str]):
    """With the app down: each Run, its user message and its status row."""

    from dal.mongo.client import MongoDALImpl
    from delivery.room_events import MongoRoomEventStore
    from execution.repository.orchestrator.run_store import MongoOrchestratorRunStore

    mongo = MongoDALImpl(url=rig.mongo_url, db_name=rig.database)
    await mongo.connect()
    try:
        runs = MongoOrchestratorRunStore(
            mongo.collection("orchestrator_runs").raw_collection,
            mongo.collection("orchestrator_recovery_leases").raw_collection,
        )
        events = MongoRoomEventStore(mongo=mongo)
        written = {}
        for kind, room_id in rooms.items():
            message_id = secrets.token_hex(8)
            request_id = secrets.token_hex(8)
            swaps = {
                template["room_id"]: room_id,
                template["message_id"]: message_id,
                template["request_id"]: request_id,
            }
            message = _replaced(template["message"], swaps)
            message["extend_info"] = {}
            await mongo.collection("room_user_messages").insert_one(message)
            await events.append(
                conversation_id=room_id,
                kind="processing_status",
                payload_public=_replaced(template["processing"], swaps),
            )
            run = _run(kind, room_id, message_id, request_id)
            created = await runs.create(run, command_id=f"create:{run.run_id}")
            assert created.run is not None, kind
            written[kind] = {
                "run_id": run.run_id,
                "message_id": message_id,
                "request_id": request_id,
            }
        return written
    finally:
        await mongo.close()


async def _stored_run(rig, run_id: str) -> dict[str, Any]:
    (run,) = await rig.find("orchestrator_runs", {"run_id": run_id})
    return run


async def _ended(rig, run_id: str) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + UPGRADE_SECONDS
    while True:
        run = await _stored_run(rig, run_id)
        ended = run["status"] in {"canceled", "failed", "completed"}
        if ended and run.get("projection_state") == "settled":
            return run
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"{run_id} is {run['status']}\n{rig.log_tail()}")
        await asyncio.sleep(0.2)


async def _settled_row(rig, room_id: str, run_id: str) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + UPGRADE_SECONDS
    while True:
        for row in await rig.rows(room_id):
            if row.get("run_id") != run_id:
                continue
            kind = row["kind"]
            if kind == "run_event":
                kind = row["payload_public"]["type"]
            if kind == "run_settled":
                return row
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"no run_settled for {run_id}\n{rig.log_tail()}")
        await asyncio.sleep(0.2)


def _logged(rig, event: str) -> list[dict[str, str]]:
    found = []
    for line in rig.log_path.read_text(errors="replace").splitlines():
        if f"event={event}" not in line:
            continue
        found.append(dict(re.findall(r'(\w+)=("[^"]*"|\S+)', line)))
    return found


def _plan_uses_the_index(rig) -> str:
    from pymongo import MongoClient

    from execution.repository.orchestrator.run_store import (
        open_model_loop_runs_pipeline,
    )

    client: MongoClient = MongoClient(rig.mongo_url, serverSelectionTimeoutMS=5000)
    try:
        explained = client[rig.database].command(
            "explain",
            {
                "aggregate": "orchestrator_runs",
                "pipeline": open_model_loop_runs_pipeline(None),
                "cursor": {},
            },
            verbosity="queryPlanner",
        )
    finally:
        client.close()
    return json.dumps(explained, default=str)


async def test_open_model_loop_runs_end_at_the_upgrade(rig):
    agent_id, _ = await rig.add_agent(name="UpgradeAgent")
    template = await _template(rig, agent_id)
    rooms = {
        kind: await rig.create_room([agent_id])
        for kind in (*CANCELED_KINDS, "finalizing")
    }
    rooms["passthrough"] = template["session_room"]
    written: dict[str, dict[str, str]] = {}

    async def while_down() -> None:
        written.update(await _write_old_runs(rig, template, rooms))

    await rig.restart(kill=False, while_down=while_down)

    for kind in CANCELED_KINDS:
        run = await _ended(rig, written[kind]["run_id"])
        assert run["status"] == "canceled", (kind, run["status"])
        assert run["cancellation_cause"] == "user_requested", kind
        await _settled_row(rig, rooms[kind], written[kind]["run_id"])
        statuses = [
            row["payload_public"]["status"]
            for row in await rig.rows(rooms[kind])
            if row["kind"] == "processing_status"
            and row["payload_public"]["message_id"] == written[kind]["message_id"]
        ]
        # What a person sees: the message's status goes canceled, as after Stop.
        assert statuses[0] == "processing" and statuses[-1] == "canceled", (
            kind,
            statuses,
        )
    finalizing = await _ended(rig, written["finalizing"]["run_id"])
    assert (finalizing["status"], finalizing["terminal_reason"]) == (
        "failed",
        "interrupted",
    )
    passthrough = await _stored_run(rig, written["passthrough"]["run_id"])
    assert passthrough["status"] == "awaiting_user"
    assert passthrough.get("cancellation_cause") is None

    (counts,) = _logged(rig, "model_loop_runs_ended_at_upgrade")[-1:]
    assert {
        key: int(counts[key])
        for key in (
            "requested",
            "already_canceling",
            "left_finalizing",
            "skipped",
        )
    } == {"requested": 3, "already_canceling": 0, "left_finalizing": 1, "skipped": 0}
    assert INDEX in _plan_uses_the_index(rig)

    # Each chat room then takes a message, on the new path.
    for kind in (*CANCELED_KINDS, "finalizing"):
        request_id = secrets.token_hex(8)
        tag = marker("text")
        ack = await rig.send(rooms[kind], f"after {tag}", client_request_id=request_id)
        assert ack["success"] is True, (kind, ack)
        done = await finished(rig, rooms[kind], request_id, tag)
        assert done.turn["status"] == "completed", kind


RETIRED_COLLECTIONS = {"room_memories", "conversation_content"}


def _retired_collections(rig, *, seed: bool = False) -> set[str]:
    """The retired room memory collections that exist; ``seed`` writes both."""
    from pymongo import MongoClient

    client: MongoClient = MongoClient(rig.mongo_url, serverSelectionTimeoutMS=5000)
    try:
        database = client[rig.database]
        if seed:
            for name in RETIRED_COLLECTIONS:
                database[name].insert_one({"room_id": "old-room"})
        return RETIRED_COLLECTIONS & set(database.list_collection_names())
    finally:
        client.close()


async def test_the_room_memory_collections_are_dropped_and_stay_gone(rig):
    agent_id, _ = await rig.add_agent(name="RetiredMemoryAgent")
    room_id = await rig.create_room([agent_id])

    async def while_down() -> None:
        seeded = await asyncio.to_thread(_retired_collections, rig, seed=True)
        assert seeded == RETIRED_COLLECTIONS

    await rig.restart(kill=False, while_down=while_down)
    assert await asyncio.to_thread(_retired_collections, rig) == set()
    assert _logged(rig, "room_memory_collections_dropped")

    # A turn writes neither of them, and the next start makes neither.
    request_id = secrets.token_hex(8)
    tag = marker("one_call")
    ack = await rig.send(room_id, f"after {tag}", client_request_id=request_id)
    assert ack["success"] is True, ack
    done = await finished(rig, room_id, request_id, tag)
    assert done.turn["status"] == "completed"
    assert await asyncio.to_thread(_retired_collections, rig) == set()
    await rig.restart(kill=False)
    assert await asyncio.to_thread(_retired_collections, rig) == set()
