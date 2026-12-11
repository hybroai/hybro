"""The reply's commit on the call ledger, and the claim it shares with a pass on."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest

from execution.orchestrator.a2a_runtime.ledger import transition_call
from execution.orchestrator.a2a_runtime.models import A2AClientReplyBinding
from execution.orchestrator.models import TextPart as ResultText
from execution.orchestrator.models import ToolResult
from tests._reply_harness import REPLY_TEXT, Flow


async def _count_cas(flow: Flow) -> list[object]:
    written: list[object] = []
    cas = flow.ledger.cas

    async def counting(record, *, expected_state_version):
        written.append(record)
        return await cas(record, expected_state_version=expected_state_version)

    flow.ledger.cas = counting
    return written


async def _set_entry(flow: Flow, **updates) -> None:
    run = await flow.run()
    batches = list(run.tool_batches)
    entries = list(batches[0].entries)
    entries[0] = entries[0].model_copy(update=updates)
    batches[0] = batches[0].model_copy(update={"entries": entries})
    changed = run.model_copy(
        update={"tool_batches": batches, "state_version": run.state_version + 1}
    )
    result = await flow.store.cas_mutate(
        changed,
        expected_state_version=run.state_version,
        command_id=f"test-entry-{run.state_version}",
    )
    assert result.outcome in {"accepted", "replayed"}
    assert (await flow.run()).state_version == run.state_version + 1


async def _set_call(flow: Flow, **updates) -> None:
    call = await flow.call()
    changed = call.model_copy(
        update={**updates, "state_version": call.state_version + 1}
    )
    assert (
        await flow.ledger.cas(changed, expected_state_version=call.state_version)
        == "accepted"
    )


@pytest.mark.asyncio
async def test_a_commit_is_one_ledger_cas_and_leaves_the_run_alone():
    flow = await Flow.start()
    before = await flow.run()
    parked = await flow.call()
    written = await _count_cas(flow)

    commit = await flow.commit()

    assert commit.outcome == "committed"
    call = await flow.call()
    assert call.state == "resuming"
    assert call.continuation_state == "pending"
    assert call.continuation_attempts == 0
    assert call.claim_owner is None and call.next_attempt_at is None
    assert call.pending_interaction_id == "interaction-1"
    command = call.continuation_command
    assert command.reply_id == "r-1"
    assert command.reply_text == REPLY_TEXT
    assert command.answers == []
    assert command.answer_digest == sha256(REPLY_TEXT.encode()).hexdigest()
    assert command.interaction_revision == parked.interaction_revision
    assert command.command_id.startswith("continuation-reply-")
    assert [binding.reply_id for binding in call.client_replies] == ["r-1"]
    binding = call.client_replies[0]
    assert binding == commit.binding
    assert binding.round == 0
    assert binding.command_id == command.command_id
    assert binding.interaction_id == "interaction-1"
    assert binding.interaction_fingerprint == parked.interaction_fingerprint
    assert binding.text_digest == command.answer_digest
    assert binding.summary == REPLY_TEXT
    assert binding.acknowledged_at is None
    # The claim's own write, then the commit's one CAS.
    assert [record.state for record in written] == ["resuming"]
    assert (await flow.run()).state_version == before.state_version
    assert flow.agent.messages == []


@pytest.mark.asyncio
async def test_the_same_reply_id_and_text_replays_without_another_write():
    flow = await Flow.start()
    first = await flow.commit()
    written = await _count_cas(flow)

    again = await flow.commit()

    assert again.outcome == "replayed"
    assert again.binding == first.binding
    assert written == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "interaction_id"),
    [("Other words.", None), (REPLY_TEXT, "interaction-2")],
)
async def test_the_same_reply_id_with_other_text_or_question_conflicts(
    text, interaction_id
):
    flow = await Flow.start()
    await flow.commit()

    other = await flow.commit(text=text, interaction_id=interaction_id)

    assert other.outcome == "conflict"


@pytest.mark.asyncio
async def test_a_second_reply_while_one_is_in_flight_has_moved():
    flow = await Flow.start()
    await flow.commit()

    second = await flow.commit("r-2", "Rome.", interaction_id="interaction-1")

    assert second.outcome == "moved"


@pytest.mark.asyncio
async def test_a_reply_to_another_question_or_fingerprint_has_moved():
    flow = await Flow.start()

    assert (await flow.commit(interaction_id="interaction-2")).outcome == "moved"
    assert (await flow.commit(fingerprint="other")).outcome == "moved"
    assert (await flow.call()).client_replies == []


@pytest.mark.asyncio
async def test_an_ended_run_has_moved():
    flow = await Flow.start()
    load = flow.store.load

    async def canceling(run_id):
        run = await load(run_id)
        return run.model_copy(update={"status": "canceling"})

    flow.store.load = canceling

    commit = await flow.commit()

    assert commit.outcome == "moved"
    call = await flow.call()
    assert call.state == "input_required"
    assert call.claim_owner is None


@pytest.mark.asyncio
async def test_a_pass_on_in_the_round_is_not_held():
    flow = await Flow.start()
    await _set_entry(flow, processed_observation_ids=["pass_on:interaction-1:1"])

    commit = await flow.commit()

    assert commit.outcome == "not_held"
    call = await flow.call()
    assert call.state == "input_required" and call.claim_owner is None
    assert call.client_replies == []


@pytest.mark.asyncio
async def test_an_entry_that_does_not_hold_the_question_is_not_held():
    flow = await Flow.start()
    await _set_entry(flow, held_interaction_id=None)

    assert (await flow.commit()).outcome == "not_held"


@pytest.mark.asyncio
async def test_the_round_gate_refuses_until_the_kernel_takes_the_round():
    flow = await Flow.start()
    await _set_entry(flow, client_question_round=1)

    assert (await flow.commit()).outcome == "busy"
    assert (await flow.call()).claim_owner is None

    await _set_entry(flow, client_question_round=0, interaction_fingerprint="old")
    assert (await flow.commit()).outcome == "busy"


def _binding(index: int, *, interaction_id: str, fingerprint: str):
    return A2AClientReplyBinding(
        reply_id=f"old-{index}",
        command_id=f"continuation-reply-old-{index}",
        interaction_id=interaction_id,
        interaction_fingerprint=fingerprint,
        round=index,
        text_digest="digest",
        summary="summary",
        committed_at=datetime.now(UTC),
    )


@pytest.mark.asyncio
async def test_a_third_reply_to_one_question_reaches_the_limit():
    flow = await Flow.start()
    call = await flow.call()
    bindings = [
        _binding(
            index,
            interaction_id="interaction-1",
            fingerprint=call.interaction_fingerprint,
        )
        for index in range(2)
    ]
    await _set_call(flow, client_replies=bindings)
    await _set_entry(flow, client_question_round=2)

    assert (await flow.commit()).outcome == "limit"


@pytest.mark.asyncio
async def test_the_hundred_and_first_binding_is_refused():
    flow = await Flow.start()
    bindings = [
        _binding(index, interaction_id=f"other-{index}", fingerprint="fp")
        for index in range(100)
    ]
    await _set_call(flow, client_replies=bindings)
    await _set_entry(flow, client_question_round=100)

    assert (await flow.commit()).outcome == "limit"
    assert len((await flow.call()).client_replies) == 100


@pytest.mark.asyncio
async def test_a_lost_claim_is_retried_then_committed():
    flow = await Flow.start()
    claim = flow.ledger.claim
    refused = []

    async def flaky(call_record_id, **kwargs):
        if len(refused) < 2:
            refused.append(call_record_id)
            return None
        return await claim(call_record_id, **kwargs)

    flow.ledger.claim = flaky

    assert (await flow.commit()).outcome == "committed"
    assert len(refused) == 2


@pytest.mark.asyncio
async def test_a_claim_held_past_the_retries_is_busy():
    flow = await Flow.start()
    await _set_call(
        flow,
        claim_owner="a2a-recovery",
        claim_expires_at=datetime.now(UTC) + timedelta(seconds=30),
    )

    assert (await flow.commit()).outcome == "busy"
    assert (await flow.call()).client_replies == []


@pytest.mark.asyncio
async def test_a_due_schedule_does_not_refuse_the_reply():
    flow = await Flow.start()
    await _set_call(flow, next_attempt_at=datetime.now(UTC) + timedelta(seconds=30))

    assert (await flow.commit()).outcome == "committed"


@pytest.mark.asyncio
async def test_a_concurrent_request_with_the_same_reply_id_replays():
    flow = await Flow.start()
    claim = flow.ledger.claim
    raced = []

    async def other_request_first(call_record_id, **kwargs):
        if not raced:
            raced.append(True)
            # The other request with the same reply id commits first.
            flow.ledger.claim = claim
            assert (await flow.commit()).outcome == "committed"
            return None
        return await claim(call_record_id, **kwargs)

    flow.ledger.claim = other_request_first

    assert (await flow.commit()).outcome == "replayed"
    assert len((await flow.call()).client_replies) == 1


@pytest.mark.asyncio
async def test_claim_parked_claims_a_parked_question_once():
    flow = await Flow.start()
    call = await flow.call()

    claimed = await flow.continuation.claim_parked(call.call_record_id, "interaction-1")
    assert not isinstance(claimed, str)
    assert claimed.claim_owner == flow.continuation.worker_id
    assert (
        await flow.continuation.claim_parked(call.call_record_id, "interaction-2")
        == "moved"
    )
    assert (
        await flow.continuation.claim_parked(call.call_record_id, "interaction-1")
        == "busy"
    )
    await flow.continuation.release_claim(claimed)
    assert (await flow.call()).claim_owner is None


@pytest.mark.asyncio
async def test_claim_parked_refuses_a_call_with_a_reply_in_flight():
    flow = await Flow.start()
    await flow.commit()
    call = await flow.call()

    assert (
        await flow.continuation.claim_parked(call.call_record_id, "interaction-1")
        == "moved"
    )


async def _ends_before_the_claim(flow: Flow, monkeypatch) -> None:
    """The call ends between the commit's read and its claim (review P3)."""
    due_for_answer = flow.continuation._due_for_answer

    async def ended(call):
        current = await flow.call()
        result = ToolResult(
            call_id=current.invocation_id,
            tool_name=current.tool_name,
            status="canceled",
            content=[ResultText(text="canceled")],
            artifact_refs=[],
        )
        ended = transition_call(
            current,
            to_state="canceled",
            updated_at=datetime.now(UTC),
            terminal_result=result,
            terminal_result_digest=sha256(
                result.model_dump_json().encode()
            ).hexdigest(),
        )
        assert (
            await flow.ledger.cas(ended, expected_state_version=current.state_version)
            == "accepted"
        )
        monkeypatch.setattr(flow.continuation, "_due_for_answer", due_for_answer)
        return await flow.call()

    monkeypatch.setattr(flow.continuation, "_due_for_answer", ended)


@pytest.mark.asyncio
async def test_a_call_that_ends_before_the_commit_s_claim_has_moved(monkeypatch):
    flow = await Flow.start()
    await _ends_before_the_claim(flow, monkeypatch)

    commit = await flow.commit()

    assert commit.outcome == "moved"
    call = await flow.call()
    assert call.state == "canceled"
    assert call.claim_owner is None
    assert call.client_replies == []


@pytest.mark.asyncio
async def test_a_call_that_ends_before_the_pass_on_s_claim_has_moved(monkeypatch):
    flow = await Flow.start()
    call = await flow.call()
    await _ends_before_the_claim(flow, monkeypatch)

    assert (
        await flow.continuation.claim_parked(call.call_record_id, "interaction-1")
        == "moved"
    )
    assert (await flow.call()).claim_owner is None


@pytest.mark.asyncio
async def test_a_failed_gate_read_after_the_claim_releases_it(monkeypatch):
    flow = await Flow.start()

    async def unreachable(*_args, **_kwargs):
        raise RuntimeError("store unreachable")

    monkeypatch.setattr(flow.continuation, "_reply_gate", unreachable)

    with pytest.raises(RuntimeError):
        await flow.commit()

    assert (await flow.call()).claim_owner is None


@pytest.mark.asyncio
async def test_a_commit_that_loses_its_cas_releases_the_claim(monkeypatch):
    flow = await Flow.start()
    cas = flow.ledger.cas

    async def another_writer_first(record, *, expected_state_version):
        if record.client_replies:
            # The ingress writes the call in between; the claim is copied.
            current = await flow.call()
            await cas(
                current.model_copy(update={"state_version": current.state_version + 1}),
                expected_state_version=current.state_version,
            )
        return await cas(record, expected_state_version=expected_state_version)

    monkeypatch.setattr(flow.ledger, "cas", another_writer_first)

    commit = await flow.commit()

    assert commit.outcome == "busy"
    call = await flow.call()
    assert call.claim_owner is None
    assert call.client_replies == []


@pytest.mark.asyncio
async def test_a_commit_whose_cas_fails_releases_the_claim(monkeypatch):
    flow = await Flow.start()
    cas = flow.ledger.cas

    async def unreachable(record, *, expected_state_version):
        if record.client_replies:
            raise RuntimeError("store unreachable")
        return await cas(record, expected_state_version=expected_state_version)

    monkeypatch.setattr(flow.ledger, "cas", unreachable)

    with pytest.raises(RuntimeError):
        await flow.commit()

    call = await flow.call()
    assert call.claim_owner is None
    assert call.client_replies == []


@pytest.mark.asyncio
async def test_a_lost_commit_keeps_a_claim_another_task_took_after_its_lease(
    monkeypatch,
):
    flow = await Flow.start()
    refusal = flow.continuation._reply_refusal
    taken = []

    async def stalled_past_the_lease(claimed, **kwargs):
        refused = await refusal(claimed, **kwargs)
        # The lease ran out during the gate read; a pass on claimed the call
        # with the same owner id and its own lease.
        await flow.set_call(claim_expires_at=datetime.now(UTC) - timedelta(seconds=1))
        other = await flow.continuation._claim(await flow.call())
        assert other is not None
        # It claimed at least the lease's 30 seconds after this commit did.
        taken.append(
            await flow.set_call(
                claim_expires_at=datetime.now(UTC) + timedelta(seconds=60)
            )
        )
        return refused

    monkeypatch.setattr(flow.continuation, "_reply_refusal", stalled_past_the_lease)

    commit = await flow.commit()

    assert commit.outcome == "busy"
    call = await flow.call()
    assert call.claim_owner == flow.continuation.worker_id
    assert (
        abs((call.claim_expires_at - taken[0].claim_expires_at).total_seconds()) < 1e-3
    )


@pytest.mark.asyncio
async def test_a_pass_on_releases_its_claim_after_another_writer(monkeypatch):
    import container

    flow = await Flow.start()
    deliver = container.deliver_client_question_action

    async def another_writer_meanwhile(runtime, run, observation):
        # The observations phase writes the parked call during the pass; the
        # claim is copied forward with a new version.
        await flow.set_call(updated_at=datetime.now(UTC))
        return await deliver(runtime, run, observation)

    monkeypatch.setattr(
        container, "deliver_client_question_action", another_writer_meanwhile
    )

    assert await flow.pass_on() == "passed_on"

    assert (await flow.call()).claim_owner is None
