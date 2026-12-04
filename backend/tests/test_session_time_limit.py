"""A step sets its time limit (``time_limit_seconds``).

The request model, the Session facade's send over the fakes of
``test_session_facade``, and the Run's stored profile.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from common.config.loader import Settings
from common.dto import ExecutionAck, ExecutionRequest
from common.errors import AppError
from execution.idempotency import build_execution_request_fingerprint
from execution.repository.orchestrator.run_store import MongoOrchestratorRunStore
from models.session import MAX_STEP_TIME_LIMIT_SECONDS, SessionMessageRequest
from tests.test_orchestrator_client_questions import BsonCollection
from tests.test_orchestrator_passthrough import make_passthrough_run
from tests.test_session_facade import CI, FINGERPRINT_CONFLICT, make_harness

BASE = {
    "agent_id": "agent-1",
    "text": "Book a hotel",
    "client_request_id": "cr-1",
    "client_label": "Buyer agent",
}


# -- The request ---------------------------------------------------------------


@pytest.mark.parametrize("session_id", [None, "sess-1"])
@pytest.mark.parametrize("seconds", [1, 120, 315_360_000])
def test_a_send_takes_a_whole_number_of_seconds(session_id, seconds):
    request = SessionMessageRequest(
        **BASE, session_id=session_id, time_limit_seconds=seconds
    )

    assert request.time_limit_seconds == seconds


def test_absent_and_null_time_limit_read_none():
    assert SessionMessageRequest(**BASE).time_limit_seconds is None
    assert (
        SessionMessageRequest(**BASE, time_limit_seconds=None).time_limit_seconds
        is None
    )


@pytest.mark.parametrize("seconds", [0, -1, 315_360_001, 120.5, 120.0, "120", True])
def test_a_time_limit_out_of_bounds_or_not_an_integer_is_refused(seconds):
    with pytest.raises(ValidationError) as exc_info:
        SessionMessageRequest(**BASE, time_limit_seconds=seconds)

    [error] = exc_info.value.errors()
    assert error["loc"] == ("time_limit_seconds",)


def test_the_largest_time_limit_is_the_settings_own_maximum():
    field = Settings.model_fields["orchestrator_passthrough_deadline_seconds"]
    [setting_max] = [m.le for m in field.metadata if hasattr(m, "le")]

    assert MAX_STEP_TIME_LIMIT_SECONDS == setting_max


# -- The send ------------------------------------------------------------------


async def test_the_execution_request_carries_the_time_limit():
    h = make_harness()

    await h.send(client=CI, time_limit_seconds=120)
    await h.send(client=CI, client_request_id="cr-2")

    first, second = h.engine.executed
    assert first.time_limit_seconds == 120
    assert second.time_limit_seconds is None


async def test_a_replay_sends_the_same_time_limit():
    h = make_harness()
    receipt = await h.send(client=CI, time_limit_seconds=120)
    h.engine.ack = ExecutionAck(
        conversation_id="conv-1",
        message_id="msg-1",
        success=True,
        should_start_orchestration=False,
    )

    replay = await h.send(client=CI, time_limit_seconds=120)

    assert replay.step_id == receipt.step_id
    first, again = h.engine.executed
    assert again.time_limit_seconds == first.time_limit_seconds == 120
    assert build_execution_request_fingerprint(
        again
    ) == build_execution_request_fingerprint(first)


@pytest.mark.parametrize(("first", "retry"), [(120, 121), (None, 120), (120, None)])
async def test_a_retry_with_another_time_limit_is_request_conflict(first, retry):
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
    await h.send(client=CI, time_limit_seconds=first)

    with pytest.raises(AppError) as exc_info:
        await h.send(client=CI, time_limit_seconds=retry)

    assert exc_info.value.code == "request_conflict"


# -- The Run's stored profile ----------------------------------------------------


async def test_a_runs_shorter_deadline_survives_a_bson_round_trip():
    store = MongoOrchestratorRunStore(BsonCollection(), BsonCollection())
    run = make_passthrough_run(deadline_seconds=45.0)

    accepted = await store.create(run, command_id="create:run-1")
    loaded = await store.load(run.run_id)

    assert accepted.outcome == "accepted"
    assert loaded is not None
    assert loaded.profile.deadline_seconds == 45.0
    assert loaded.budget.deadline_at == run.budget.deadline_at
