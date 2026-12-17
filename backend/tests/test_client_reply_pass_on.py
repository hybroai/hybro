"""The pass on under the call's claim, its round and its exact receipts.

Plan 4.4, R16 and R18: tests 13 (the round gap), 18c (routing), 22 (round
0 keeps today's ids and receipts).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

import container
from tests._reply_harness import Flow, question_receipt, question_spec


async def _reply_and_re_ask(flow: Flow, reply_id: str = "r-1") -> None:
    commit = await flow.commit(reply_id, f"reply {reply_id}")
    assert commit.outcome == "committed", commit
    flow.agent.continuations.append(
        question_receipt(
            question_spec(),
            observation_id=f"re-ask-{reply_id}",
            cursor=commit.binding.command_id,
        )
    )
    call = await flow.call()
    assert (
        await flow.continuation.recover_call(call_record_id=call.call_record_id)
        == "input_required"
    )


def _no_delivery(monkeypatch) -> None:
    async def refuse(*args, **kwargs):
        raise AssertionError("the kernel must not be called")

    monkeypatch.setattr(container, "deliver_client_question_action", refuse)


def _actions(flow: Flow) -> list[tuple[str, int]]:
    return [
        (record["payload_public"]["action"], record["payload_public"]["round"])
        for record in flow.of_kind("client_question")
    ]


@pytest.mark.asyncio
async def test_a_round_zero_pass_on_keeps_today_s_ids_and_releases_the_claim():
    flow = await Flow.start()

    assert await flow.pass_on() == "passed_on"

    run = await flow.run()
    entry = await flow.entry()
    assert "pass_on:interaction-1:1" in entry.processed_observation_ids
    assert f"passthrough-passed-on:{entry.call_id}:interaction-1" in (
        run.processed_command_ids
    )
    assert _actions(flow) == [("held", 0), ("passed_on", 0)]
    call = await flow.call()
    assert call.claim_owner is None
    assert call.state == "input_required"


@pytest.mark.asyncio
async def test_a_round_one_pass_on_carries_the_round():
    flow = await Flow.start()
    await _reply_and_re_ask(flow)
    await flow.observations_phase()
    assert (await flow.entry()).client_question_round == 1

    assert await flow.pass_on() == "passed_on"

    run = await flow.run()
    entry = await flow.entry()
    assert "pass_on:interaction-1:1:1" in entry.processed_observation_ids
    assert f"passthrough-passed-on:{entry.call_id}:interaction-1:1" in (
        run.processed_command_ids
    )
    assert _actions(flow) == [("held", 0), ("held", 1), ("passed_on", 1)]
    assert len(flow.of_kind("hitl_request")) == 1


@pytest.mark.asyncio
async def test_a_retried_pass_on_of_a_round_that_is_over_is_not_pending(
    monkeypatch,
):
    flow = await Flow.start()
    await _reply_and_re_ask(flow)
    await flow.observations_phase()
    entry = await flow.entry()
    # The round-0 pass on was recorded but never surfaced: the reply won.
    await flow.set_entry(
        held_interaction_id=None,
        processed_observation_ids=[
            *entry.processed_observation_ids,
            "pass_on:interaction-1:1",
        ],
    )
    _no_delivery(monkeypatch)

    assert await flow.pass_on() == "not_pending"


@pytest.mark.asyncio
async def test_a_pass_on_with_a_reply_in_flight_is_not_pending(monkeypatch):
    flow = await Flow.start()
    assert (await flow.commit()).outcome == "committed"
    _no_delivery(monkeypatch)

    assert await flow.pass_on() == "not_pending"

    entry = await flow.entry()
    assert not any(
        item.startswith("pass_on:") for item in entry.processed_observation_ids
    )
    assert (await flow.call()).state == "resuming"


@pytest.mark.asyncio
async def test_a_pass_on_in_the_round_gap_is_busy(monkeypatch):
    flow = await Flow.start()
    # The Agent asked again; the kernel has not taken the round yet.
    await _reply_and_re_ask(flow)
    _no_delivery(monkeypatch)

    assert await flow.pass_on() == "busy"

    call = await flow.call()
    assert call.claim_owner is None
    monkeypatch.undo()
    await flow.observations_phase()
    assert await flow.pass_on() == "passed_on"


@pytest.mark.asyncio
async def test_a_pass_on_while_recovery_holds_the_call_is_busy(monkeypatch):
    flow = await Flow.start()
    await flow.set_call(
        claim_owner="a2a-call-recovery",
        claim_expires_at=datetime.now(UTC) + timedelta(seconds=30),
    )
    _no_delivery(monkeypatch)

    assert await flow.pass_on() == "busy"

    entry = await flow.entry()
    assert not any(
        item.startswith("pass_on:") for item in entry.processed_observation_ids
    )


@pytest.mark.asyncio
async def test_a_retried_pass_on_after_the_agent_moved_on_gets_its_receipt(
    monkeypatch,
):
    flow = await Flow.start()
    assert await flow.pass_on() == "passed_on"
    # The owner answered and the Agent asked another question: the call
    # entry moved on to it.
    await flow.set_entry(interaction_id="interaction-2", held_interaction_id=None)
    _no_delivery(monkeypatch)

    assert await flow.pass_on() == "passed_on"
