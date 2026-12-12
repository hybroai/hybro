from __future__ import annotations

import pytest

from common.dto.hitl import (
    A2AInteractionSpec,
    HITLInteractionKind,
    HITLQuestionAnswer,
    HITLQuestionSpec,
    HITLTextAnswer,
)
from execution.adapters.hitl import DurableHITLApplicationPort
from execution.orchestrator.a2a_runtime.models import DurableHITLAnswerRecord
from tests.orchestrator_harness.a2a_in_memory import InMemoryHITLApplicationStore

from ._orchestrator_a2a_helpers import ledger_record


def _interaction(interaction_id="interaction-1"):
    return A2AInteractionSpec(
        schema_version=1,
        interaction_id=interaction_id,
        questions=[
            HITLQuestionSpec(
                question_id="q-1",
                interaction_kind=HITLInteractionKind.QUESTIONNAIRE,
                prompt="What is your name?",
                answer_kind="text",
                required=True,
            )
        ],
    )


def _answer():
    return HITLQuestionAnswer(question_id="q-1", answer=HITLTextAnswer(text="Ada"))


def _waiting_call():
    return ledger_record(state="input_required").model_copy(
        update={
            "pending_interaction_id": "interaction-1",
            "interaction_revision": 1,
            "interaction_fingerprint": "fingerprint-1",
        }
    )


async def test_create_or_replay_persists_interaction():
    port = DurableHITLApplicationPort(hitl_store=InMemoryHITLApplicationStore())
    interaction_id = await port.create_or_replay(
        call=_waiting_call(),
        interaction=_interaction(),
        interaction_fingerprint="fingerprint-1",
    )
    assert interaction_id == "interaction-1"
    # Replay with the same identity is idempotent.
    assert (
        await port.create_or_replay(
            call=_waiting_call(),
            interaction=_interaction(),
            interaction_fingerprint="fingerprint-1",
        )
        == "interaction-1"
    )


async def test_create_or_replay_conflict_raises():
    port = DurableHITLApplicationPort(hitl_store=InMemoryHITLApplicationStore())
    await port.create_or_replay(
        call=_waiting_call(),
        interaction=_interaction(),
        interaction_fingerprint="fingerprint-1",
    )
    with pytest.raises(ValueError, match="identity conflict"):
        await port.create_or_replay(
            call=_waiting_call(),
            interaction=_interaction(),
            interaction_fingerprint="fingerprint-2",
        )


async def test_activate_and_read_interaction():
    port = DurableHITLApplicationPort(hitl_store=InMemoryHITLApplicationStore())
    await port.create_or_replay(
        call=ledger_record(state="working"),
        interaction=_interaction(),
        interaction_fingerprint="fingerprint-1",
    )
    assert (
        await port.activate(
            "interaction-1",
            call_record_id=ledger_record().call_record_id,
            interaction_fingerprint="fingerprint-1",
        )
        == "accepted"
    )
    assert (
        await port.activate(
            "interaction-1",
            call_record_id=ledger_record().call_record_id,
            interaction_fingerprint="fingerprint-1",
        )
        == "replayed"
    )
    spec, route, fingerprint = await port.read_interaction("interaction-1")
    assert spec.interaction_id == "interaction-1"
    assert fingerprint == "fingerprint-1"


async def test_abandon_blocks_read_and_marks_state():
    port = DurableHITLApplicationPort(hitl_store=InMemoryHITLApplicationStore())
    await port.create_or_replay(
        call=_waiting_call(),
        interaction=_interaction(),
        interaction_fingerprint="fingerprint-1",
    )
    call_record_id = _waiting_call().call_record_id
    assert (
        await port.abandon(
            "interaction-1", call_record_id=call_record_id, reason="room deleted"
        )
        == "accepted"
    )
    assert await port.read_interaction("interaction-1") is None
    assert (
        await port.abandon(
            "interaction-1", call_record_id=call_record_id, reason="room deleted"
        )
        == "replayed"
    )


async def test_answer_validates_and_persists_idempotently():
    port = DurableHITLApplicationPort(hitl_store=InMemoryHITLApplicationStore())
    await port.create_or_replay(
        call=_waiting_call(),
        interaction=_interaction(),
        interaction_fingerprint="fingerprint-1",
    )
    route_fingerprint = (await port.read_interaction("interaction-1"))[1].fingerprint
    digest = await port.answer(
        interaction_id="interaction-1",
        interaction_revision=1,
        route_fingerprint=route_fingerprint,
        answers=[_answer()],
        authenticated_answerer_id="user-1",
        verified_auth_reference_digests=[],
        verified_auth_references=[],
    )
    assert digest
    record = await port.read_answer_record("interaction-1", 1)
    assert isinstance(record, DurableHITLAnswerRecord)
    assert record.answer_digest == digest
    # Replay the identical answer returns the same digest.
    assert (
        await port.answer(
            interaction_id="interaction-1",
            interaction_revision=1,
            route_fingerprint=route_fingerprint,
            answers=[_answer()],
            authenticated_answerer_id="user-1",
            verified_auth_reference_digests=[],
            verified_auth_references=[],
        )
        == digest
    )
    # A changed answer conflicts.
    with pytest.raises(ValueError, match="identity conflict"):
        await port.answer(
            interaction_id="interaction-1",
            interaction_revision=1,
            route_fingerprint=route_fingerprint,
            answers=[
                HITLQuestionAnswer(question_id="q-1", answer=HITLTextAnswer(text="Bob"))
            ],
            authenticated_answerer_id="user-1",
            verified_auth_reference_digests=[],
            verified_auth_references=[],
        )


async def test_answer_inventory_mismatch_raises():
    port = DurableHITLApplicationPort(hitl_store=InMemoryHITLApplicationStore())
    await port.create_or_replay(
        call=_waiting_call(),
        interaction=_interaction(),
        interaction_fingerprint="fingerprint-1",
    )
    route_fingerprint = (await port.read_interaction("interaction-1"))[1].fingerprint
    with pytest.raises(ValueError, match="inventory"):
        await port.answer(
            interaction_id="interaction-1",
            interaction_revision=1,
            route_fingerprint=route_fingerprint,
            answers=[],
            authenticated_answerer_id="user-1",
            verified_auth_reference_digests=[],
            verified_auth_references=[],
        )


async def test_publish_marks_interaction_user_visible():
    port = DurableHITLApplicationPort(hitl_store=InMemoryHITLApplicationStore())
    call = _waiting_call()
    await port.create_or_replay(
        call=call,
        interaction=_interaction(),
        interaction_fingerprint="fingerprint-1",
    )

    # Parked (eligible but unpublished) is NOT user-visible.
    assert await port.get_published_interactions(call.conversation_id) == []
    # The unanswered interaction is still answerable/eligible.
    assert len(await port.get_eligible_interactions(call.conversation_id)) == 1

    # Publish requires exact call ownership.
    assert (
        await port.publish("interaction-1", call_record_id="wrong-call") == "conflict"
    )
    assert (
        await port.publish("interaction-1", call_record_id=call.call_record_id)
        == "accepted"
    )

    published = await port.get_published_interactions(call.conversation_id)
    assert [spec.interaction_id for spec, _route, _fp in published] == ["interaction-1"]

    # A durable answer removes user actionability immediately while retaining
    # eligibility for continuation recovery.
    route_fingerprint = published[0][1].fingerprint
    await port.answer(
        interaction_id="interaction-1",
        interaction_revision=1,
        route_fingerprint=route_fingerprint,
        answers=[_answer()],
        authenticated_answerer_id="user-1",
        verified_auth_reference_digests=[],
        verified_auth_references=[],
    )
    assert await port.get_published_interactions(call.conversation_id) == []
    assert len(await port.get_eligible_interactions(call.conversation_id)) == 1

    # Publishing again is idempotent.
    assert (
        await port.publish("interaction-1", call_record_id=call.call_record_id)
        == "replayed"
    )
    assert await port.publish("missing", call_record_id=call.call_record_id) == "error"


async def test_client_questions_carry_the_runs_user_message_id():
    port = DurableHITLApplicationPort(hitl_store=InMemoryHITLApplicationStore())
    call = _waiting_call()
    await port.create_or_replay(
        call=call,
        interaction=_interaction(),
        interaction_fingerprint="fingerprint-1",
    )

    rows = await port.list_by_run_ids([call.run_id], {call.run_id: "msg-1"})

    assert [row.user_message_id for row in rows] == ["msg-1"]


async def test_list_by_run_ids_caps_each_run_not_the_whole_page():
    from execution.orchestrator.a2a_runtime.models import HITLRouteSnapshotV2
    from execution.repository.orchestrator.hitl import MongoHITLApplicationStore
    from tests._in_memory_mongo import InMemoryCollection

    store = MongoHITLApplicationStore(InMemoryCollection("hitl"))
    for run_id in ("run-a", "run-b"):
        for index in range(150):
            interaction_id = f"{run_id}-{index}"
            await store.ensure_interaction(
                interaction_id=interaction_id,
                spec=_interaction(interaction_id),
                route=HITLRouteSnapshotV2(
                    orchestration_run_id=run_id,
                    call_record_id=f"call-{interaction_id}",
                    invocation_id=f"invoke-{interaction_id}",
                    conversation_id="room-1",
                    room_epoch=1,
                    binding_id="binding-1",
                    agent_id="agent-1",
                    interaction_revision=1,
                    interaction_fingerprint=f"fp-{interaction_id}",
                ),
                fingerprint=f"fp-{interaction_id}",
            )

    rows = await store.list_by_run_ids(["run-a", "run-b"])

    counts = {}
    for row in rows:
        run_id = row.route.orchestration_run_id
        counts[run_id] = counts.get(run_id, 0) + 1
    assert counts == {"run-a": 100, "run-b": 100}


# -- #332: the abandonment read and the store's translated load ---------------


@pytest.mark.parametrize("port_kind", ["durable", "in_memory"])
async def test_abandonment_reads_an_abandoned_row_and_nothing_else(port_kind):
    from tests.orchestrator_harness.a2a_in_memory import InMemoryHITLApplicationPort

    port = (
        DurableHITLApplicationPort(hitl_store=InMemoryHITLApplicationStore())
        if port_kind == "durable"
        else InMemoryHITLApplicationPort()
    )
    created_only = ledger_record(state="working")
    # Created for a call that is not parked on it: never activated.
    await port.create_or_replay(
        call=created_only,
        interaction=_interaction("never-activated"),
        interaction_fingerprint="fingerprint-n",
    )
    call = _waiting_call()
    await port.create_or_replay(
        call=call, interaction=_interaction(), interaction_fingerprint="fingerprint-1"
    )
    assert await port.abandonment("interaction-1") is None
    assert (
        await port.abandon(
            "interaction-1",
            call_record_id=call.call_record_id,
            reason="superseded_by_new_interaction",
        )
        == "accepted"
    )

    abandoned = await port.abandonment("interaction-1")

    assert abandoned is not None
    assert abandoned.call_record_id == call.call_record_id
    assert abandoned.fingerprint == "fingerprint-1"
    assert abandoned.reason == "superseded_by_new_interaction"
    assert await port.abandonment("never-activated") is None
    assert await port.abandonment("missing") is None


async def test_the_mongo_store_s_load_translates_only_a_transient_error():
    from pymongo.errors import AutoReconnect, OperationFailure

    from execution.orchestrator.a2a_runtime.errors import RecoverableAdapterError
    from execution.repository.orchestrator.hitl import MongoHITLApplicationStore
    from tests._in_memory_mongo import InMemoryCollection

    class Failing(InMemoryCollection):
        error: Exception | None = None

        async def find_one(self, *args, **kwargs):
            if self.error is not None:
                raise self.error
            return await super().find_one(*args, **kwargs)

    collection = Failing("hitl")
    store = MongoHITLApplicationStore(collection)
    collection.error = AutoReconnect("primary stepped down")
    with pytest.raises(RecoverableAdapterError):
        await store.load_interaction("interaction-1")
    non_transient = OperationFailure("unauthorized")
    collection.error = non_transient
    with pytest.raises(OperationFailure) as raised:
        await store.load_interaction("interaction-1")
    assert raised.value is non_transient
    collection.error = None
    assert await store.load_interaction("interaction-1") is None
