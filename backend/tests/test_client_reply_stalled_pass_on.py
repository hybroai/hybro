"""A pass on stalled past its call claim's lease, and a reply (test 18b).

The pass on takes the call's claim, then delivers. A pass that stalls
before its checkpoint can outlive the claim's lease; a reply may then
commit. R16: the pass on's marker names its round, so a re-ask after the
reply is held for the client, not surfaced to the owner.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

import container
from tests._reply_harness import (
    Flow,
    completed_receipt,
    question_receipt,
    question_spec,
)


class StalledDelivery:
    """Blocks the pass on's delivery until released."""

    def __init__(self, monkeypatch) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        original = container.deliver_client_question_action

        async def stalled(runtime, run, observation):
            self.entered.set()
            await self.release.wait()
            return await original(runtime, run, observation)

        monkeypatch.setattr(container, "deliver_client_question_action", stalled)


async def _expire_claim(flow: Flow) -> None:
    """The injected clock passes the claim's 30-second lease."""
    call = await flow.call()
    assert call.claim_owner is not None
    await flow.set_call(claim_expires_at=datetime.now(UTC) - timedelta(seconds=1))


def _actions(flow: Flow) -> list[tuple[str, str, int]]:
    return [
        (
            record["payload_public"]["interaction_id"],
            record["payload_public"]["action"],
            record["payload_public"]["round"],
        )
        for record in flow.of_kind("client_question")
    ]


@pytest.mark.asyncio
async def test_a_reply_after_a_stalled_pass_on_checkpointed_is_not_held(monkeypatch):
    flow = await Flow.start()
    stall = StalledDelivery(monkeypatch)
    passing = asyncio.create_task(flow.pass_on())
    await stall.entered.wait()
    await _expire_claim(flow)

    stall.release.set()
    await passing

    assert await flow.reply() == "not_held"
    assert (await flow.call()).client_replies == []
    assert flow.agent.messages == []


@pytest.mark.asyncio
async def test_a_pass_on_canceled_by_shutdown_keeps_the_claim(monkeypatch):
    flow = await Flow.start()
    stall = StalledDelivery(monkeypatch)
    passing = asyncio.create_task(flow.pass_on())
    await stall.entered.wait()

    passing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await passing

    call = await flow.call()
    assert call.claim_owner is not None
    assert await flow.reply() == "busy"
    assert (await flow.call()).client_replies == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "asked",
    [question_spec(), question_spec("interaction-2", prompt="Which date?")],
    ids=["re-ask", "new-question"],
)
async def test_a_reply_committed_before_the_stalled_pass_reads_the_call(
    monkeypatch, asked
):
    flow = await Flow.start()
    stall = StalledDelivery(monkeypatch)
    passing = asyncio.create_task(flow.pass_on())
    await stall.entered.wait()
    await _expire_claim(flow)
    # The reply commits first; its send waits for the continuation phase.
    flow.kicks.close()
    assert await flow.reply(settle=False) == "replied"

    stall.release.set()
    await passing

    # The pass read the call after the commit: the held entry waits for the
    # call; nothing is published and no passed_on record is written.
    assert flow.of_kind("hitl_request") == []
    assert ("interaction-1", "passed_on", 0) not in _actions(flow)

    flow.agent.continuations.append(
        lambda command: question_receipt(
            asked, observation_id="response-ask", cursor=command.command_id
        )
    )
    await flow.continuation_phase()
    await flow.observations_phase()
    await flow.drive()

    entry = await flow.entry()
    assert entry.held_interaction_id == asked.interaction_id
    assert entry.client_question_round == 1
    assert (asked.interaction_id, "held", 1) in _actions(flow)
    [listed] = await flow.router.get_client_questions("room-1", [flow.run_id])
    assert (listed.interaction_id, listed.round) == (asked.interaction_id, 1)
    assert flow.of_kind("hitl_request") == []
    flow.agent.continuations.append(
        lambda command: completed_receipt(cursor=command.command_id)
    )
    assert await flow.reply("r-2", interaction_id=asked.interaction_id) == "replied"
