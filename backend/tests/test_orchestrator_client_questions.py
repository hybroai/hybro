"""The client's held-question kinds, carried to a Step's Run."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import bson
import pytest

from common.dto.execution import ExecutionRequest
from common.dto.hitl import held_for_client
from execution.idempotency import (
    build_execution_request_fingerprint,
    execution_request_fingerprint_payload,
)
from execution.orchestrator.models import OrchestratorRunState
from execution.orchestrator.session import DefaultRunFactory
from execution.repository.orchestrator.run_store import MongoOrchestratorRunStore
from tests._orchestrator_helpers import (
    FixedClock,
    FixedIDs,
    make_run,
    session_config,
    user_message,
)


class BsonCollection:
    """A collection that encodes every document as BSON, like Mongo does."""

    def __init__(self) -> None:
        self.values: list[dict] = []

    async def find_one(self, query):
        for value in self.values:
            if _matches(value, query):
                return bson.decode(bson.encode(value))
        return None

    async def insert_one(self, document):
        self.values.append(bson.decode(bson.encode(document)))
        return _result(inserted=1)

    async def replace_one(self, query, document, *, upsert=False):
        for index, value in enumerate(self.values):
            if all(value.get(key) == item for key, item in query.items()):
                self.values[index] = bson.decode(bson.encode(document))
                return _result(matched=1)
        if upsert:
            self.values.append(bson.decode(bson.encode(document)))
            return _result(upserted=1)
        return _result()

    async def update_one(self, query, update, *, upsert=False):
        # The store mirrors the recovery claim; these tests only read Runs.
        return _result(matched=1)

    async def delete_many(self, query):
        return _result(deleted=len(self.values))


def _matches(value: dict, query: dict) -> bool:
    for key, condition in query.items():
        actual = value.get(key)
        if isinstance(condition, dict):
            if "$in" in condition and actual not in condition["$in"]:
                return False
            continue
        if actual != condition:
            return False
    return True


def _result(*, matched=0, inserted=0, upserted=None, deleted=0):
    return SimpleNamespace(
        matched_count=matched,
        modified_count=matched,
        upserted_id=upserted,
        inserted_id=inserted,
        deleted_count=deleted,
    )


def _run(question_kinds: tuple[str, ...]) -> OrchestratorRunState:
    config = replace(session_config(), client_question_kinds=question_kinds)
    return DefaultRunFactory(clock=FixedClock(), id_factory=FixedIDs()).create_run(
        config=config, message=user_message(), client_request_id="request-1"
    )


def test_held_for_client_holds_one_kind_in_the_set():
    assert held_for_client(["questionnaire"], {"questionnaire"}) is True
    assert held_for_client(["auth_challenge"], {"questionnaire", "auth_challenge"})


def test_held_for_client_refuses_mixed_kinds_and_other_kinds():
    assert (
        held_for_client(["questionnaire", "auth_challenge"], {"questionnaire"}) is False
    )
    assert held_for_client(["policy_decision"], {"questionnaire"}) is False
    assert held_for_client([], {"questionnaire"}) is False


def test_the_run_snapshot_carries_the_kinds():
    run = _run(("auth_challenge", "questionnaire"))

    assert run.request.client_question_kinds == ["auth_challenge", "questionnaire"]


@pytest.mark.asyncio
async def test_the_run_snapshot_survives_a_bson_round_trip():
    store = MongoOrchestratorRunStore(BsonCollection(), BsonCollection())
    run = _run(("auth_challenge", "policy_decision", "questionnaire"))

    accepted = await store.create(run, command_id="create:run-1")
    loaded = await store.load(run.run_id)

    assert accepted.outcome == "accepted"
    assert loaded is not None
    assert loaded.request.client_question_kinds == [
        "auth_challenge",
        "policy_decision",
        "questionnaire",
    ]


@pytest.mark.asyncio
async def test_a_run_stored_without_the_kinds_loads_with_none():
    collection = BsonCollection()
    store = MongoOrchestratorRunStore(collection, BsonCollection())
    doc = make_run().model_dump(mode="python")
    del doc["request"]["client_question_kinds"]
    collection.values.append(bson.decode(bson.encode(doc)))

    loaded = await store.load(doc["run_id"])

    assert loaded is not None
    assert loaded.request.client_question_kinds == []


@pytest.mark.asyncio
async def test_a_replay_keeps_the_runs_first_kinds():
    store = MongoOrchestratorRunStore(BsonCollection(), BsonCollection())
    first = _run(("questionnaire",))
    await store.create(first, command_id="create:run-1")
    replay = first.model_copy(
        update={
            "request": first.request.model_copy(
                update={"client_question_kinds": ["auth_challenge", "questionnaire"]}
            )
        }
    )

    replayed = await store.create(replay, command_id="create:run-1")

    assert replayed.outcome == "replayed"
    assert replayed.run is not None
    assert replayed.run.request.client_question_kinds == ["questionnaire"]


def _request(*, kinds: list[str] | None) -> ExecutionRequest:
    values = {} if kinds is None else {"client_question_kinds": kinds}
    return ExecutionRequest(
        conversation_id="conv-1",
        sender_id="owner-1",
        message={
            "conversation_id": "conv-1",
            "message_id": "",
            "message_type": "user",
            "message_content": {"message_text": "Plan a trip"},
        },
        client_request_id="cr-1",
        mode="passthrough",
        **values,
    )


def test_the_kinds_do_not_enter_the_request_fingerprint():
    without = _request(kinds=None)
    with_kinds = _request(kinds=["questionnaire", "policy_decision"])

    assert build_execution_request_fingerprint(without) == (
        build_execution_request_fingerprint(with_kinds)
    )
    assert "client_question_kinds" not in execution_request_fingerprint_payload(
        with_kinds
    )
