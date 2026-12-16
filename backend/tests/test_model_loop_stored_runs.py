"""What an installation still holds from the old model loop keeps working.

The documents are frozen (``tests/fixtures/model_loop_runs``): whole Runs
written by release 0.4.10's code, and Runs and chat turns written by the last
commit whose kernel ran the loop.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from chat.orchestrator.readers import DispatchingAgentCallReader
from chat.orchestrator.repository import MongoChatTurnStore
from chat.orchestrator.turns import OPEN_TURN_STATUSES, ChatTurn
from conversation.agent_call_detail import CanonicalAgentCallDetailService
from execution.model_loop_upgrade import UpgradeCounts, end_model_loop_runs
from execution.orchestrator.models import OrchestratorRunState, RecoveryClaim
from execution.orchestrator.session import execution_owner_id
from execution.repository.orchestrator.run_store import (
    MongoOrchestratorRunStore,
    _truncate_datetimes_to_bson_precision,
)
from tests._kernel_builder import build_kernel, stored
from tests._model_loop_runs import (
    CHAT_TURNS,
    RELEASE_RUNS,
    WORLDS,
    document,
    run_document,
    stored_run,
)
from tests._orchestrator_helpers import NeverCancelled
from tests._reply_harness import ModelLoopWorld
from tests.fakes.mongo_collection import FakeMongo
from tests.orchestrator_harness.in_memory import InMemoryOrchestratorRunStore
from tests.test_orchestrator_a2a_mongo_parity import FakeCollection
from tests.test_orchestrator_model_first_kernel import InteractionRuntime

STORED = (*RELEASE_RUNS, *WORLDS, "fast_rule_hold")
OPEN = (
    "0_4_10_fast_waiting_external",
    "0_4_10_ultimate_agent_question",
    "0_4_10_ultimate_ask",
    "fast_rule_hold",
)


def test_every_frozen_document_is_found():
    """A glob that finds nothing would make the tests below pass."""
    assert RELEASE_RUNS == (
        "0_4_10_fast_completed",
        "0_4_10_fast_waiting_external",
        "0_4_10_fast_with_background",
        "0_4_10_ultimate_agent_question",
        "0_4_10_ultimate_ask",
        "0_4_10_ultimate_compacted",
        "0_4_10_ultimate_finalizing",
    )
    assert {name.removeprefix("chat_turn_") for name in CHAT_TURNS} == set(
        OPEN_TURN_STATUSES
    )


# -- the documents load ----------------------------------------------------------


@pytest.mark.parametrize("name", STORED)
def test_a_stored_run_loads_and_dumps_back_the_same(name):
    """A full dump differs: the fields added since have defaults."""
    frozen = run_document(name)

    run = OrchestratorRunState.model_validate(frozen)

    assert run.profile.profile_id in {"fast", "ultimate"}
    assert run.model_dump(mode="json", exclude_unset=True) == frozen


@pytest.mark.parametrize("name", STORED)
async def test_a_stored_run_reads_from_the_mongo_store(name):
    run = stored_run(name)
    store = MongoOrchestratorRunStore(FakeCollection())
    assert (await store.create(run, command_id="create")).outcome == "accepted"

    loaded = await store.load(run.run_id)

    assert loaded is not None
    # MongoDB keeps a time to the millisecond, and the create adds its command.
    create = {"processed_command_ids"}
    assert loaded.model_dump(exclude=create) == _truncate_datetimes_to_bson_precision(
        run.model_dump(exclude=create)
    )
    assert set(run.processed_command_ids) <= set(loaded.processed_command_ids)


def test_the_fields_only_the_loop_wrote_are_in_the_documents():
    """The fixtures would not guard these fields if they were empty."""
    assert stored_run("0_4_10_ultimate_compacted").compaction_summary
    assert [
        message.role
        for message in stored_run("0_4_10_fast_with_background").background_context
    ] == ["user", "assistant"]
    (entry,) = stored_run("fast_rule_hold").tool_batches[0].entries
    assert entry.rule_hold is not None


@pytest.mark.parametrize("name", CHAT_TURNS)
async def test_a_stored_chat_turn_loads_and_dumps_back_the_same(name):
    frozen = document(name)

    turn = ChatTurn.model_validate(frozen)

    assert turn.model_dump(mode="json") == frozen
    store = MongoChatTurnStore(FakeMongo())
    await store.ensure_indexes()
    await store.insert(turn)
    assert await store.get(turn.turn_id) == turn


# -- the upgrade and recovery ----------------------------------------------------


async def test_a_finalizing_run_completes_and_closes_its_parked_child():
    """0.4.10 stopped with the answer stored and an Agent still asking."""
    run = stored_run("0_4_10_ultimate_finalizing")
    (entry,) = run.tool_batches[0].entries
    assert (run.status, entry.state) == ("finalizing", "input_required")
    tools = InteractionRuntime()
    store = await stored(run)
    events: list[str] = []

    async def record(event_type, _run, _payload):
        events.append(event_type)

    result = await build_kernel(store, tool_runtime=tools).run(
        run.run_id, signal=NeverCancelled(), lifecycle=record
    )

    assert result.outcome == "final_answer"
    assert result.run.status == "completed"
    assert result.run.proposed_final_message_id == run.proposed_final_message_id
    assert tools.abandoned == [("parent-1", "interaction-1")]
    (entry,) = result.run.tool_batches[0].entries
    assert entry.state == "terminal"
    assert entry.buffered_terminal_result is not None
    assert entry.buffered_terminal_result.error_code == "interaction_abandoned"
    assert events.count("tool_execution_completed") == 1
    assert tools.accept_log == []


@pytest.mark.parametrize(
    ("owner", "status", "reason"),
    [
        pytest.param(None, "completed", "completed", id="no driver"),
        pytest.param(
            execution_owner_id("session-1"), "failed", "interrupted", id="its driver"
        ),
    ],
)
async def test_recovery_ends_a_finalizing_run(monkeypatch, owner, status, reason):
    """A Run its own process was finishing when it stopped is not resumed."""
    frozen = run_document("0_4_10_ultimate_finalizing")
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    frozen["recovery_claim"].update(
        owner_id=owner,
        lease_expires_at=past if owner else None,
        next_attempt_at=past,
    )
    # Recovery needs the Run's catalog, which this fixture was stored without.
    frozen["tool_catalog"] = run_document("world_agent_question")["tool_catalog"]
    world = await ModelLoopWorld.holding(
        monkeypatch,
        {"run": frozen, "room_log": [], "call": None, "interaction": None},
    )

    await world.runtime.recovery_cycle.run_once()

    ended = await world.run()
    assert (ended.status, ended.terminal_reason) == (status, reason)
    assert all(
        entry.state == "terminal"
        for batch in ended.tool_batches
        for entry in batch.entries
    )


@pytest.mark.parametrize("name", OPEN)
async def test_the_upgrade_step_cancels_an_open_run_and_the_kernel_ends_it(name):
    run = stored_run(name)
    store = await stored(run)

    assert await end_model_loop_runs(store) == UpgradeCounts(requested=1)

    canceling = await store.load(run.run_id)
    assert canceling.status == "canceling"
    assert canceling.cancellation_cause == "user_requested"
    assert canceling.recovery_claim.kind == "cancellation"
    result = await build_kernel(store, tool_runtime=InteractionRuntime()).terminalize(
        run.run_id,
        status="canceled",
        reason="user_requested",
        cancellation_cause="user_requested",
    )
    assert result.run.status == "canceled"
    assert all(
        entry.state == "terminal"
        for batch in result.run.tool_batches
        for entry in batch.entries
    )


async def test_the_upgrade_step_leaves_the_ended_and_the_finalizing_runs():
    store = InMemoryOrchestratorRunStore()
    before = {}
    for name in RELEASE_RUNS:
        if name in OPEN:
            continue
        # The fixtures share one room and one id; a store holds them apart.
        run = stored_run(
            name, run_id=name, conversation_id=name, client_request_id=name
        )
        before[name] = run
        await stored(run, store)

    counts = await end_model_loop_runs(store)

    assert counts == UpgradeCounts(left_finalizing=1)
    assert store.runs == before


# -- an old card reads -----------------------------------------------------------


class _NoTurns:
    async def get(self, **_kwargs):
        raise AssertionError("a run- id is the core's")

    agent_call_exists = get


@pytest.mark.parametrize("name", ["0_4_10_fast_completed", "fast_rule_hold"])
async def test_the_detail_and_the_quote_of_an_old_card(name):
    run = stored_run(name)
    (entry,) = run.tool_batches[0].entries
    reader = DispatchingAgentCallReader(
        core=CanonicalAgentCallDetailService(await stored(run)), turns=_NoTurns()
    )
    card = {
        "conversation_id": run.conversation_id,
        "run_id": run.run_id,
        "public_call_id": entry.opaque_public_call_id,
    }

    detail = await reader.get(**card)

    assert run.run_id.startswith("run-")
    if entry.buffered_terminal_result is None:
        assert detail is None
    else:
        assert detail is not None
        assert detail.status == "completed"
        assert [part.model_dump() for part in detail.parts] == [
            {"kind": "text", "text": "hi"}
        ]
    assert await reader.agent_call_exists(**card) is True
    assert await reader.agent_call_exists(**{**card, "conversation_id": "x"}) is False


def test_a_stored_claim_is_due_after_the_upgrade():
    """The parked Runs hold a claim far ahead; the step makes it due."""
    claim = stored_run("world_ask_card").recovery_claim
    assert isinstance(claim, RecoveryClaim)
    assert claim.next_attempt_at is not None
    assert claim.next_attempt_at > datetime.now(UTC) + timedelta(days=365)
