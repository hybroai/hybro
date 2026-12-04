"""A step names the skill of its agent it calls (``skill_id``).

The request model, the Session facade's send over the fakes of
``test_session_facade``, and the Run's stored request.
"""

from __future__ import annotations

from dataclasses import replace

import bson
import pytest
from pydantic import ValidationError

from common.dto import ExecutionAck, ExecutionRequest
from common.errors import AppError
from execution.idempotency import build_execution_request_fingerprint
from execution.orchestrator.models import OrchestratorRunState
from execution.orchestrator.session import DefaultRunFactory
from execution.repository.orchestrator.run_store import MongoOrchestratorRunStore
from models.session import SessionMessageRequest
from tests._orchestrator_helpers import (
    FixedClock,
    FixedIDs,
    session_config,
    user_message,
)
from tests.test_orchestrator_client_questions import BsonCollection
from tests.test_session_facade import CI, FINGERPRINT_CONFLICT, make_harness

BASE = {
    "agent_id": "agent-1",
    "text": "Book a hotel",
    "client_request_id": "cr-1",
    "client_label": "Buyer agent",
}


# -- The request ---------------------------------------------------------------


@pytest.mark.parametrize("session_id", [None, "sess-1"])
@pytest.mark.parametrize("skill_id", ["hotels", " hotels ", "x" * 256])
def test_a_send_takes_a_skill_as_written(session_id, skill_id):
    request = SessionMessageRequest(**BASE, session_id=session_id, skill_id=skill_id)

    assert request.skill_id == skill_id


def test_absent_and_null_skill_read_none():
    assert SessionMessageRequest(**BASE).skill_id is None
    assert SessionMessageRequest(**BASE, skill_id=None).skill_id is None


@pytest.mark.parametrize("skill_id", ["", "   ", "x" * 257])
def test_a_blank_or_long_skill_is_refused_naming_the_field(skill_id):
    with pytest.raises(ValidationError) as exc_info:
        SessionMessageRequest(**BASE, skill_id=skill_id)

    [error] = exc_info.value.errors()
    assert error["loc"] == ("skill_id",)
    assert skill_id.strip() == "" or "256" in error["msg"]
    assert "x" * 20 not in error["msg"]


# -- The send ------------------------------------------------------------------


async def test_the_execution_request_carries_the_skill():
    h = make_harness()

    await h.send(client=CI, skill_id="hotels")
    await h.send(client=CI, client_request_id="cr-2")

    first, second = h.engine.executed
    assert first.skill_id == "hotels"
    assert second.skill_id is None


async def test_a_replay_sends_the_same_skill():
    h = make_harness()
    receipt = await h.send(client=CI, skill_id="hotels")
    h.engine.ack = ExecutionAck(
        conversation_id="conv-1",
        message_id="msg-1",
        success=True,
        should_start_orchestration=False,
    )

    replay = await h.send(client=CI, skill_id="hotels")

    assert replay.step_id == receipt.step_id
    first, again = h.engine.executed
    assert again.skill_id == first.skill_id == "hotels"
    assert build_execution_request_fingerprint(
        again
    ) == build_execution_request_fingerprint(first)


@pytest.mark.parametrize(
    ("first", "retry"), [("hotels", "flights"), (None, "hotels"), ("hotels", None)]
)
async def test_a_retry_with_another_skill_is_request_conflict(first, retry):
    h = make_harness()
    stored: dict[str, str] = {}
    execute = h.engine.execute

    async def fingerprinted(request: ExecutionRequest) -> ExecutionAck:
        # The room send's replay check: one fingerprint per request id.
        fingerprint = build_execution_request_fingerprint(request)
        known = stored.setdefault(request.client_request_id or "", fingerprint)
        if known != fingerprint:
            return ExecutionAck(
                success=False, error=FINGERPRINT_CONFLICT, status_code=409
            )
        return await execute(request)

    h.engine.execute = fingerprinted
    await h.send(client=CI, skill_id=first)

    with pytest.raises(AppError) as exc_info:
        await h.send(client=CI, skill_id=retry)

    assert exc_info.value.code == "request_conflict"


# -- The Run's stored request ----------------------------------------------------


def _run(skill_id: str | None) -> OrchestratorRunState:
    config = replace(session_config(), skill_id=skill_id)
    return DefaultRunFactory(clock=FixedClock(), id_factory=FixedIDs()).create_run(
        config=config, message=user_message(), client_request_id="request-1"
    )


async def test_a_runs_skill_survives_a_bson_round_trip():
    store = MongoOrchestratorRunStore(BsonCollection(), BsonCollection())
    run = _run("hotels")

    accepted = await store.create(run, command_id="create:run-1")
    loaded = await store.load(run.run_id)

    assert accepted.outcome == "accepted"
    assert loaded is not None
    assert loaded.request.skill_id == "hotels"


async def test_a_run_stored_without_a_skill_loads_with_none():
    collection = BsonCollection()
    store = MongoOrchestratorRunStore(collection, BsonCollection())
    doc = _run("hotels").model_dump(mode="python")
    del doc["request"]["skill_id"]
    collection.values.append(bson.decode(bson.encode(doc)))

    loaded = await store.load(doc["run_id"])

    assert loaded is not None
    assert loaded.request.skill_id is None


def test_a_run_without_a_skill_dumps_no_skill_key():
    run = _run(None)

    assert "skill_id" not in run.model_dump(mode="python")["request"]
    assert "skill_id" not in run.model_dump(mode="json")["request"]
    assert set(run.model_dump(mode="json")["request"]) == {
        "request_fingerprint",
        "room_epoch",
        "requesting_subject_id",
        "user_message_id",
        "quoted_message_id",
        "attachment_refs",
        "client_question_kinds",
    }
    assert _run("hotels").model_dump(mode="json")["request"]["skill_id"] == "hotels"
