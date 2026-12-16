"""The upgrade closes a chat Run's open card when the Run settles (Q7).

A stored ``ultimate`` Run waits on a card: a ``request_user_input`` card (an
approval row) or an Agent's question parked on its call. At the start after
the upgrade the upgrade step asks the Run to cancel, cancellation recovery ends it, and the projection worker publishes
``run_settled``.

The two cards close differently. The approval service writes a canceled
``hitl_response`` for a ``request_user_input`` card before ``run_settled``.
An Agent's question gets no response: the canceled ``run_settled`` closes the
Turn over it in the Room's fold. Either way the fold holds no open card.
"""

from __future__ import annotations

import logging

from execution.model_loop_upgrade import UpgradeCounts, end_model_loop_runs
from tests._reply_harness import ModelLoopWorld


async def _ask_card_world(monkeypatch) -> ModelLoopWorld:
    world = await ModelLoopWorld.start(monkeypatch, "world_ask_card")
    run = await world.run()
    assert (run.profile.profile_id, run.status) == ("ultimate", "awaiting_user")
    assert len(await world.pending_approval_rows()) == 1
    return world


async def _agent_question_world(monkeypatch) -> ModelLoopWorld:
    world = await ModelLoopWorld.start(monkeypatch, "world_agent_question")
    run = await world.run()
    assert (run.profile.profile_id, run.status) == ("ultimate", "awaiting_user")
    published = await world.owner.get_published_interactions(world.room_id)
    assert [item[0].interaction_id for item in published] == ["interaction-1"]
    return world


def _kinds(records):
    return [
        record["payload_public"].get("type") or record["kind"] for record in records
    ]


async def _upgrade(world: ModelLoopWorld) -> None:
    assert await end_model_loop_runs(world.store) == UpgradeCounts(requested=1)
    await world.runtime.recovery_cycle.run_once()
    await world.runtime.projection_worker.run_once()


def _responses_for(records, request) -> list[int]:
    return [
        index
        for index, record in enumerate(records)
        if record["kind"] == "hitl_response"
        and record["payload_public"].get("request_id")
        == request["payload_public"]["request_id"]
    ]


async def _only_request(world: ModelLoopWorld):
    (request,) = [
        record for record in await world.records() if record["kind"] == "hitl_request"
    ]
    return request


async def _assert_settled_with_no_open_card(world: ModelLoopWorld):
    assert (await world.run()).status == "canceled"
    records = await world.records()
    kinds = _kinds(records)
    assert kinds.count("run_settled") == 1
    snapshot = await world.snapshot()
    (turn,) = snapshot["turns"]
    assert turn["state"] == "canceled"
    assert turn["active_interaction_id"] is None
    assert await world.pending_approval_rows() == []
    return records, kinds, snapshot, turn


async def test_the_upgrade_cancels_an_ask_card_before_run_settled(monkeypatch):
    world = await _ask_card_world(monkeypatch)
    request = await _only_request(world)

    await _upgrade(world)

    records, kinds, snapshot, _turn = await _assert_settled_with_no_open_card(world)
    (response_index,) = _responses_for(records, request)
    assert records[response_index]["payload_public"]["status"] == "canceled"
    assert response_index < kinds.index("run_settled"), kinds
    assert all(item["status"] != "pending" for item in snapshot["hitl"]["requests"]), (
        snapshot["hitl"]["requests"]
    )


async def test_the_upgrade_settles_the_turn_over_an_agent_question(monkeypatch, caplog):
    world = await _agent_question_world(monkeypatch)
    request = await _only_request(world)
    caplog.set_level(logging.INFO)

    await _upgrade(world)

    records, _, snapshot, turn = await _assert_settled_with_no_open_card(world)
    # No response is written for an Agent's question; the settlement closes it.
    assert _responses_for(records, request) == []
    assert [item.get("status") for item in snapshot["hitl"]["requests"]] == [None]
    assert turn["hitl_interactions"][0]["state"] == "awaiting_input"
    closed = [
        record
        for record in caplog.records
        if record.getMessage() == "room_snapshot_settlement_closed_question"
    ]
    assert len(closed) == 1, closed
