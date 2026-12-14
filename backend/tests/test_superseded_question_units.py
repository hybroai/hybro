"""#332 path B units: the predicate and the shared failure write."""

from __future__ import annotations

import pytest

import execution.orchestrator.a2a_runtime.interaction_outcome as outcome_module
from execution.orchestrator.a2a_runtime.ingress import ObservationIngressError
from execution.orchestrator.a2a_runtime.interaction_outcome import (
    _digest_json,
    fail_repeated_question,
    repeated_question_observation,
    repeats_superseded_question,
)
from tests._orchestrator_a2a_helpers import ledger_record
from tests._reply_harness import Flow, interaction_observation, question_spec
from tests.orchestrator_harness.a2a_in_memory import InMemoryHITLApplicationPort
from tests.test_superseded_question_flows import _owner_only_y_parked

X = "interaction-1"
X_SPEC = question_spec(X)
FINGERPRINT = _digest_json(X_SPEC.model_dump(mode="json"))


def _parked_on_x(call_id: str = "call-1"):
    return ledger_record(call_id=call_id, state="input_required").model_copy(
        update={
            "pending_interaction_id": X,
            "interaction_revision": 1,
            "interaction_fingerprint": FINGERPRINT,
        }
    )


def _working(call):
    return call.model_copy(
        update={
            "state": "working",
            "pending_interaction_id": "interaction-2",
            "interaction_fingerprint": "fp-y",
        }
    )


async def _hitl_with_x(*, reason: str | None = "superseded_by_new_interaction"):
    hitl = InMemoryHITLApplicationPort()
    parked = _parked_on_x()
    await hitl.create_or_replay(
        call=parked, interaction=X_SPEC, interaction_fingerprint=FINGERPRINT
    )
    if reason is not None:
        assert await hitl.abandon(
            X, call_record_id=parked.call_record_id, reason=reason
        ) in {"accepted", "replayed"}
    return hitl, parked


def _ask(spec=X_SPEC, *, observation_id: str = "re-ask-x"):
    return interaction_observation(spec, observation_id=observation_id)


# -- The predicate ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_question_the_call_superseded_is_repeated():
    hitl, parked = await _hitl_with_x()
    assert await repeats_superseded_question(_working(parked), _ask(), hitl) is True


@pytest.mark.asyncio
async def test_another_call_s_abandoned_question_is_not_repeated():
    hitl, _parked = await _hitl_with_x()
    other = _working(_parked_on_x("call-2"))
    assert await repeats_superseded_question(other, _ask(), hitl) is False


@pytest.mark.asyncio
async def test_another_spec_under_the_same_id_is_not_repeated():
    hitl, parked = await _hitl_with_x()
    changed = question_spec(X, prompt="Which country?")
    assert (
        await repeats_superseded_question(_working(parked), _ask(changed), hitl)
        is False
    )


@pytest.mark.asyncio
async def test_a_terminal_call_never_repeats():
    hitl, parked = await _hitl_with_x()
    ended = parked.model_copy(update={"state": "failed"})
    assert await repeats_superseded_question(ended, _ask(), hitl) is False


@pytest.mark.asyncio
async def test_a_never_activated_row_is_not_repeated():
    """A crash inside the first park: created, not activated, not abandoned."""
    hitl = InMemoryHITLApplicationPort()
    call = ledger_record(state="working")
    await hitl.create_or_replay(
        call=call, interaction=X_SPEC, interaction_fingerprint=FINGERPRINT
    )
    assert await repeats_superseded_question(call, _ask(), hitl) is False


@pytest.mark.asyncio
async def test_a_row_abandoned_because_the_run_ended_is_not_repeated():
    hitl, parked = await _hitl_with_x(reason="terminal_winner:run_terminal")
    assert await repeats_superseded_question(_working(parked), _ask(), hitl) is False


@pytest.mark.asyncio
async def test_an_untyped_runtime_never_repeats():
    _hitl, parked = await _hitl_with_x()
    assert await repeats_superseded_question(_working(parked), _ask(), None) is False


# -- The shared write ------------------------------------------------------------


class _CasNeverCalled:
    async def __call__(self, candidate, expected):
        raise AssertionError("no CAS expected")


async def _fail(flow: Flow, *, fence=None, cas=None, observation_id="re-ask-x"):
    call = await flow.call()

    async def renew(current):
        return await flow.call()

    async def ledger_cas(candidate, expected):
        outcome = await flow.ledger.cas(candidate, expected_state_version=expected)
        if outcome in {"accepted", "replayed"}:
            return candidate
        return await flow.ledger.load_by_record_id(candidate.call_record_id)

    return await fail_repeated_question(
        call,
        _ask(observation_id=observation_id),
        observations=flow.ingress,
        fence=fence or renew,
        cas=cas or ledger_cas,
    )


@pytest.mark.asyncio
async def test_the_write_fails_the_call_through_one_fixed_row():
    flow = await _owner_only_y_parked()

    outcome, persisted = await _fail(flow)

    assert outcome == "written"
    assert persisted.state == "failed"
    assert persisted.error_code == "agent_question_repeated"
    row = await flow.ingress.inbox.load("question-repeated-re-ask-x")
    assert row.source_identity == "question-repeated:re-ask-x"
    assert row.observation.source_kind == "inspection"
    assert row.observation.error_code == "agent_question_repeated"
    assert row.outcome_digest == persisted.terminal_result_digest
    # One row: the same write again replays it.
    _, again = await flow.ingress.record(
        repeated_question_observation(persisted, _ask())
    )
    assert again.observation_id == row.observation_id


@pytest.mark.asyncio
async def test_a_failed_fence_writes_no_cas_and_leaves_the_row_pending():
    flow = await _owner_only_y_parked()
    before = await flow.call()

    async def no_fence(_current):
        return None

    outcome, persisted = await _fail(flow, fence=no_fence, cas=_CasNeverCalled())

    assert (outcome, persisted) == ("fence_failed", None)
    assert (await flow.call()).state_version == before.state_version
    row = await flow.ingress.inbox.load("question-repeated-re-ask-x")
    assert row.state == "pending"


@pytest.mark.asyncio
async def test_a_claimed_row_is_refused():
    flow = await _owner_only_y_parked()
    call = await flow.call()
    _, row = await flow.ingress.record(repeated_question_observation(call, _ask()))
    from datetime import UTC, datetime, timedelta

    claimed = await flow.ingress.inbox.claim(
        row.observation_id,
        expected_state_version=row.state_version,
        owner_id="other",
        claim_token="token",
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=1),
        claimed_at=datetime.now(UTC),
    )
    assert claimed is not None

    outcome, persisted = await _fail(flow, cas=_CasNeverCalled())

    assert outcome == "refused"
    assert persisted is not None
    assert (await flow.call()).state == call.state


@pytest.mark.asyncio
async def test_a_cas_lost_to_a_terminal_winner_returns_the_winner():
    flow = await _owner_only_y_parked()
    call = await flow.call()
    winner = call.model_copy(update={"state": "canceled"})

    async def loses(candidate, expected):
        return winner

    outcome, persisted = await _fail(flow, cas=loses)

    assert outcome == "written"
    assert persisted is winner
    # No mark: the winner did not apply this row.
    row = await flow.ingress.inbox.load("question-repeated-re-ask-x")
    assert row.delivery_route == "unresolved"


class _Stop(BaseException):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["after-record", "after-cas"])
async def test_a_stop_inside_the_write_is_finished_by_the_ingress(stop, monkeypatch):
    flow = await _owner_only_y_parked()

    async def stop_before_the_cas(candidate, expected):
        raise _Stop

    async def stop_after_the_cas(candidate, expected):
        assert (
            await flow.ledger.cas(candidate, expected_state_version=expected)
            == "accepted"
        )
        raise _Stop

    with pytest.raises(_Stop):
        await _fail(
            flow,
            cas=stop_before_the_cas if stop == "after-record" else stop_after_the_cas,
        )
    delivered: list[object] = []
    deliver = flow.processor.sink.deliver

    async def counting(run_id, observation):
        delivered.append(observation)
        return await deliver(run_id, observation)

    monkeypatch.setattr(flow.processor.sink, "deliver", counting)

    for _ in range(3):
        await flow.observations_phase()
    await flow.drive()

    call = await flow.call()
    assert call.state == "failed"
    assert call.error_code == "agent_question_repeated"
    assert (await flow.run()).status == "failed"
    assert [item.outcome.error_code for item in delivered] == [
        "agent_question_repeated"
    ]
    row = await flow.ingress.inbox.load("question-repeated-re-ask-x")
    assert row.state == "completed"


@pytest.mark.asyncio
async def test_a_row_taken_before_the_mark_still_returns_the_failure(monkeypatch):
    """The observations phase may route the new row before the mark; the
    call is final, so the write returns it and logs the taken row."""
    flow = await _owner_only_y_parked()

    async def taken(observation_id, *, outcome_digest):
        raise ObservationIngressError("observation already routed to sink")

    monkeypatch.setattr(flow.ingress, "mark_executor_outcome", taken)
    emitted: list[tuple[str, dict]] = []
    emit = outcome_module.logger.emit

    def recording(spec, /, **fields):
        emitted.append((spec.name, fields))
        return emit(spec, **fields)

    monkeypatch.setattr(outcome_module.logger, "emit", recording)

    outcome, persisted = await _fail(flow)

    assert outcome == "written"
    assert persisted.state == "failed"
    assert emitted == [
        (
            "a2a_executor_outcome_row_taken",
            {
                "call_record_id": persisted.call_record_id,
                "observation_id": "question-repeated-re-ask-x",
            },
        )
    ]
