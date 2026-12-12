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
    AmbiguousRemoteEffectError,
    Flow,
    accepted_receipt,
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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("asked", "held"),
    [
        (question_spec(), False),
        (question_spec("interaction-2", prompt="Which date?"), True),
    ],
    ids=["re-ask", "new-question"],
)
async def test_a_reply_committed_between_the_pass_s_read_and_its_publish(
    monkeypatch, asked, held
):
    """The pass's kernel pass records the pass on before it reads the call,
    so the reply must pass its gate before that record and commit after the
    read: the reply stalls between its gate and its commit."""
    flow = await Flow.start()
    # A cycle has taken the first park's row, which the executor path leaves
    # due, before the client acts.
    await flow.observations_phase()
    flow.kicks.close()
    stall = StalledDelivery(monkeypatch)
    at_commit = asyncio.Event()
    commit_now = asyncio.Event()
    cas = flow.ledger.cas

    async def stalled_commit(record, *, expected_state_version):
        if record.client_replies and not at_commit.is_set():
            at_commit.set()
            await commit_now.wait()
        return await cas(record, expected_state_version=expected_state_version)

    monkeypatch.setattr(flow.ledger, "cas", stalled_commit)
    read = flow.a2a.read_pending_interaction
    replying: list[asyncio.Task[str]] = []

    async def commit_after_the_read(call_record_id):
        pending = await read(call_record_id)
        if replying and not commit_now.is_set():
            commit_now.set()
            await replying[0]
        return pending

    monkeypatch.setattr(flow.a2a, "read_pending_interaction", commit_after_the_read)

    passing = asyncio.create_task(flow.pass_on())
    await stall.entered.wait()
    await _expire_claim(flow)
    replying.append(asyncio.create_task(flow.reply(settle=False)))
    await at_commit.wait()
    stall.release.set()
    await passing

    assert replying[0].result() == "replied"
    run = await flow.run()
    assert any(
        entry.buffered_terminal_result is not None
        and entry.buffered_terminal_result.error_code == "surface_publication_failed"
        for batch in run.tool_batches
        for entry in batch.entries
    )
    assert flow.of_kind("hitl_request") == []

    flow.agent.continuations.append(
        lambda command: question_receipt(
            asked, observation_id="response-ask", cursor=command.command_id
        )
    )
    await flow.continuation_phase()
    await flow.observations_phase()
    await flow.drive()

    # Never surfaced, and the Run is not left ``running``.
    assert flow.of_kind("hitl_request") == []
    assert (await flow.run()).status == "waiting_external"
    listed = await flow.router.get_client_questions("room-1", [flow.run_id])
    if held:
        assert (asked.interaction_id, "held", 1) in _actions(flow)
        assert [(q.interaction_id, q.round) for q in listed] == [
            (asked.interaction_id, 1)
        ]
    else:
        # The accepted risk of plan 4.4: an identical re-ask waits. The row
        # is neither held nor published, so the Session offers it to no one.
        assert not [a for a in _actions(flow) if a[1] == "held" and a[2] == 1]
        assert [(q.held, q.published) for q in listed] == [(False, False)]


@pytest.mark.asyncio
async def test_a_card_published_for_the_re_ask_itself_keeps_its_wait(monkeypatch):
    """#332 test 4b, the live card (plan 4.1, Q13 (a)).

    As the ``[re-ask]`` case above, but the reply is sent, and its response
    parks the call on X again, before the kernel's publish. The publish
    succeeds: the owner's card is live for the round-1 ask, so the Run waits
    and the owner's answer is sent. A later re-ask at round 2 fails the Step.
    """
    flow = await Flow.start()
    await flow.observations_phase()
    flow.kicks.close()
    stall = StalledDelivery(monkeypatch)
    at_commit = asyncio.Event()
    commit_now = asyncio.Event()
    cas = flow.ledger.cas

    async def stalled_commit(record, *, expected_state_version):
        if record.client_replies and not at_commit.is_set():
            at_commit.set()
            await commit_now.wait()
        return await cas(record, expected_state_version=expected_state_version)

    monkeypatch.setattr(flow.ledger, "cas", stalled_commit)
    read = flow.a2a.read_pending_interaction
    replying: list[asyncio.Task[str]] = []

    async def commit_after_the_read(call_record_id):
        pending = await read(call_record_id)
        if replying and not commit_now.is_set():
            commit_now.set()
            await replying[0]
        return pending

    monkeypatch.setattr(flow.a2a, "read_pending_interaction", commit_after_the_read)
    publish = flow.a2a.publish_parked_interaction
    sent_before_publish: list[int] = []

    async def reply_sent_before_the_publish(**kwargs):
        if not sent_before_publish:
            # The reply's response asks X again, with the same spec.
            flow.agent.continuations.append(
                lambda command: question_receipt(
                    question_spec(),
                    observation_id="response-ask",
                    cursor=command.command_id,
                )
            )
            await flow.continuation_phase()
            sent_before_publish.append(len(flow.agent.messages))
            call = await flow.call()
            assert call.pending_interaction_id == "interaction-1"
        return await publish(**kwargs)

    monkeypatch.setattr(
        flow.a2a, "publish_parked_interaction", reply_sent_before_the_publish
    )

    passing = asyncio.create_task(flow.pass_on())
    await stall.entered.wait()
    await _expire_claim(flow)
    replying.append(asyncio.create_task(flow.reply(settle=False)))
    await at_commit.wait()
    stall.release.set()
    await passing
    assert replying[0].result() == "replied"
    assert sent_before_publish == [1]
    # The publish succeeded: the owner has a live card for X.
    assert len(flow.of_kind("hitl_request")) == 1

    await flow.observations_phase()
    await flow.drive()

    run = await flow.run()
    assert run.status == "waiting_external"
    [surface] = [
        entry
        for batch in run.tool_batches
        for entry in batch.entries
        if entry.surface_for_call_record_id is not None
    ]
    assert surface.state == "terminal"
    assert surface.surfaced_round == 1
    assert (await flow.entry()).client_question_round == 1

    # The owner's answer to the live card is sent to the agent once.
    flow.agent.continuations.append(accepted_receipt())
    await flow.router.route_hitl_answer(
        interaction_id="interaction-1",
        answers=[{"request_id": "q1", "user_input": "Rome"}],
        responder_id="user-1",
        conversation_id="room-1",
    )
    assert len(flow.agent.messages) == 2
    assert (await flow.call()).state == "working"
    await flow.cycle()
    assert len(flow.agent.messages) == 2

    # Call recovery parks Y; the client replies to Y; X comes back at round 2.
    flow.agent.inspections.append(AmbiguousRemoteEffectError("poll failed"))
    await flow.recover_one_call()
    flow.agent.inspections.append(
        question_receipt(
            question_spec("interaction-2", prompt="Which date?"),
            observation_id="ask-y",
        )
    )
    await flow.recover_one_call()
    await flow.observations_phase()
    await flow.drive()
    entry = await flow.entry()
    assert entry.held_interaction_id == "interaction-2"
    assert entry.client_question_round == 1
    flow.agent.continuations.append(
        lambda command: question_receipt(
            question_spec(), observation_id="re-ask-x", cursor=command.command_id
        )
    )
    assert await flow.reply("r-y", interaction_id="interaction-2", settle=False) == (
        "replied"
    )
    await flow.continuation_phase()
    sent = len(flow.agent.messages)
    requests = len(flow.of_kind("hitl_request"))
    await flow.observations_phase()
    await flow.drive()

    run = await flow.run()
    assert run.status == "failed"
    assert run.terminal_reason == "agent_question_repeated"
    assert len(flow.agent.messages) == sent
    assert len(flow.of_kind("hitl_request")) == requests
