"""A stale progress row of the first dispatch, before and after a reply.

A streamed dispatch records its ``working`` frame as an inbox row before the
question. Due after the park, it is evidence, not applied (R14). Tests 8
and 9a: the hold survives, the reply is sent exactly once and never
canceled, and no round opens without proof.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest

from execution.orchestrator.a2a_runtime.models import NormalizedA2AObservation
from tests._reply_harness import (
    Flow,
    completed_receipt,
    question_receipt,
    question_spec,
)

STALE = "stream-working"


def _working_frame(observed_at: datetime) -> NormalizedA2AObservation:
    return NormalizedA2AObservation(
        observation_id=STALE,
        source_kind="direct",
        source_identity=f"stream:{STALE}",
        binding_scope="endpoint",
        event_kind="working",
        observed_at=observed_at,
        task_id="task-1",
        context_id="context-1",
    )


async def _held_with_stale_row() -> Flow:
    """X held; the dispatch's earlier ``working`` frame is still due."""
    flow = await Flow.start()
    call = await flow.call()
    assert call.parked_at is not None
    await flow.ingress.record(_working_frame(call.parked_at - timedelta(seconds=1)))
    row = await flow.ingress.inbox.load(STALE)
    assert row is not None and row.state != "completed"
    return flow


async def _stale_row_is_evidence(flow: Flow) -> None:
    row = await flow.ingress.inbox.load(STALE)
    assert row.state == "completed"
    assert STALE not in (await flow.call()).recent_observation_ids


@pytest.mark.asyncio
async def test_a_stale_row_before_any_reply_keeps_the_hold():
    flow = await _held_with_stale_row()

    await flow.observations_phase()

    await _stale_row_is_evidence(flow)
    run = await flow.run()
    assert run.status == "waiting_external"
    assert (await flow.entry()).held_interaction_id == "interaction-1"
    assert (await flow.call()).state == "input_required"
    flow.agent.continuations.append(
        lambda command: completed_receipt(cursor=command.command_id)
    )
    assert await flow.reply() == "replied"
    assert len(flow.agent.messages) == 1


@pytest.mark.asyncio
async def test_a_stale_row_while_the_reply_is_in_flight():
    flow = await _held_with_stale_row()
    sending = asyncio.Event()
    release = asyncio.Event()

    async def slow(_command):
        sending.set()
        await release.wait()

    flow.agent.before_continue = slow
    flow.agent.continuations.append(
        lambda command: completed_receipt(cursor=command.command_id)
    )
    assert await flow.reply(settle=False) == "replied"
    await sending.wait()

    await flow.cycle()

    await _stale_row_is_evidence(flow)
    assert (await flow.call()).state == "resuming"
    release.set()
    await flow.settle_kicks()
    await flow.cycle()
    assert len(flow.agent.messages) == 1
    assert flow.agent.canceled == []
    assert (await flow.call()).state == "completed"
    assert (await flow.run()).status == "completed"


@pytest.mark.asyncio
async def test_a_stale_row_with_the_reply_still_queued():
    flow = await _held_with_stale_row()
    flow.agent.continuations.append(
        lambda command: completed_receipt(cursor=command.command_id)
    )
    assert await flow.reply(settle=False) == "replied"
    # The kick has not run: the cycle's continuation phase sends the reply.
    flow.kicks.close()
    assert (await flow.call()).continuation_state == "pending"

    await flow.cycle()

    await _stale_row_is_evidence(flow)
    assert len(flow.agent.messages) == 1
    assert flow.agent.canceled == []
    assert (await flow.call()).state == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("asked", "prompt"),
    [("interaction-1", "Which city?"), ("interaction-2", "Which date?")],
    ids=["re-ask", "new-question"],
)
async def test_a_stale_row_after_the_reply_s_response_asked_again(asked, prompt):
    flow = await _held_with_stale_row()
    flow.agent.continuations.append(
        lambda command: question_receipt(
            question_spec(asked, prompt=prompt),
            observation_id="response-ask",
            cursor=command.command_id,
        )
    )
    assert await flow.reply() == "replied"

    await flow.observations_phase()
    await flow.cycle()

    await _stale_row_is_evidence(flow)
    assert len(flow.agent.messages) == 1
    assert flow.agent.canceled == []
    run = await flow.run()
    assert run.status == "waiting_external"
    entry = await flow.entry()
    assert entry.held_interaction_id == asked
    # The round counts the call's replies: one reply, round 1.
    assert entry.client_question_round == 1
    call = await flow.call()
    assert call.state == "input_required"
    assert call.pending_interaction_id == asked
    # Only the reply's own response opened the round.
    assert len(call.client_replies) == 1
