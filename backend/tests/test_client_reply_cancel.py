"""An owner's cancel while a client's reply is in flight (plan R12, test 18a).

A held question was never published, so the open turn holds no request for
it. A cancel must emit no canonical response for such a question, or the
room snapshot's fold refuses the record while the turn is open. The reply's
window adds cases where the replied question X stays eligible while the call
parks on another question Y.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from execution.orchestrator.a2a_runtime.errors import AmbiguousRemoteEffectError
from tests._reply_harness import (
    Flow,
    accepted_receipt,
    interaction_observation,
    question_receipt,
    question_spec,
)

Y = "interaction-2"


async def _deliver(flow: Flow) -> str:
    call = await flow.call()
    return await flow.continuation.recover_call(call_record_id=call.call_record_id)


async def _cancel_and_fold(flow: Flow) -> None:
    ack = await flow.cancel()
    await flow.settle_projection()

    assert ack.status == "canceled"
    assert (await flow.run()).status == "canceled"
    assert len(flow.agent.messages) <= 1
    assert flow.of_kind("hitl_response") == []
    snapshot = flow.fold()
    turn = snapshot["turns"][0]
    assert turn["state"] == "canceled"
    assert turn["hitl_interactions"] == []
    # The owner view's source: the reply's binding outlives the cancel.
    rows = await flow.router.get_run_questions("room-1", [flow.run_id])
    replied = [row for row in rows if row.interaction_id == "interaction-1"]
    assert [row.reply_round for row in replied] == [0]


@pytest.mark.asyncio
async def test_a_cancel_with_the_reply_pending_sends_nothing_and_folds():
    flow = await Flow.start()
    await flow.run()
    assert await flow.reply(settle=False) == "replied"
    # The kick has not run: the reply's command is pending on the call.
    flow.kicks.close()
    call = await flow.call()
    assert call.continuation_state == "pending"

    await _cancel_and_fold(flow)

    assert flow.agent.messages == []


@pytest.mark.asyncio
async def test_a_cancel_with_the_reply_dispatching_folds():
    flow = await Flow.start()
    await flow.run()
    assert await flow.reply(settle=False) == "replied"
    flow.kicks.close()
    await flow.set_call(continuation_state="dispatching")

    await _cancel_and_fold(flow)


@pytest.mark.asyncio
async def test_a_cancel_with_the_reply_acknowledged_folds():
    flow = await Flow.start()
    await flow.run()
    flow.agent.continuations.append(accepted_receipt())
    assert await flow.reply() == "replied"
    assert (await flow.call()).state == "working"

    await _cancel_and_fold(flow)

    assert len(flow.agent.messages) == 1


@pytest.mark.asyncio
async def test_a_cancel_after_call_recovery_parked_another_question_folds():
    flow = await Flow.start()
    await flow.run()
    flow.agent.continuations.append(accepted_receipt())
    assert await flow.reply() == "replied"
    command_id = (await flow.call()).client_replies[0].command_id
    # One failed poll, then call recovery's inspection finds Y; its park
    # abandons nothing, so X stays eligible and was never published.
    flow.agent.inspections.append(AmbiguousRemoteEffectError("poll failed"))
    await flow.recover_one_call()
    flow.agent.inspections.append(
        question_receipt(question_spec(Y), observation_id="ask-y", cursor=command_id)
    )
    await flow.recover_one_call()
    await flow.observations_phase()
    call = await flow.call()
    assert call.pending_interaction_id == Y
    await flow.drive()
    assert (await flow.entry()).held_interaction_id == Y
    eligible = await flow.hitl.get_eligible_interactions("room-1")
    assert "interaction-1" in {spec.interaction_id for spec, _r, _f in eligible}
    assert not await flow.hitl.is_published("interaction-1")

    await _cancel_and_fold(flow)


@pytest.mark.asyncio
async def test_a_cancel_after_the_ingress_replay_parked_another_question_folds():
    flow = await Flow.start()
    await flow.run()
    assert await flow.reply(settle=False) == "replied"
    flow.kicks.close()
    command_id = (await flow.call()).client_replies[0].command_id
    await flow.set_call(continuation_state="dispatching")
    # The agent's response was recorded, then the process died before the
    # ledger apply (row 7a); the observations phase replays it.
    await flow.ingress.record(
        interaction_observation(
            question_spec(Y), observation_id="ask-y", cursor=command_id
        )
    )
    await flow.observations_phase()
    assert (await flow.call()).pending_interaction_id == Y
    await flow.drive()
    assert (await flow.entry()).held_interaction_id == Y
    eligible = await flow.hitl.get_eligible_interactions("room-1")
    assert "interaction-1" in {spec.interaction_id for spec, _r, _f in eligible}

    await _cancel_and_fold(flow)


# -- Room gone while the reply waits (row 20) --------------------------------
#
# A closed Session cancels its Run with the close cause. A deleted room
# retires its epoch and leaves its calls to the recovery cycle, which expires
# them (``room_epoch_gone``); a row for an inactive room is never delivered,
# as for an owner's answer.


@pytest.mark.asyncio
@pytest.mark.parametrize("continuation_state", ["pending", "dispatching"])
async def test_a_closed_session_ends_the_step_with_the_reply_waiting(
    continuation_state,
):
    flow = await Flow.start()
    flow.kicks.close()
    assert await flow.reply(settle=False) == "replied"
    if continuation_state == "dispatching":
        await flow.set_call(continuation_state="dispatching")
    run = await flow.run()

    # As ``SessionFacade`` closes a Step: the engine's cancel, close cause.
    ack = await flow.router.route_cancellation_by_user_message(
        run.request.user_message_id, reason="room_closed"
    )
    await flow.settle_projection()

    assert ack.status == "canceled"
    assert (await flow.run()).status == "canceled"
    assert flow.agent.messages == []
    assert flow.of_kind("hitl_response") == []
    assert flow.fold()["turns"][0]["state"] == "canceled"


async def _room_deleted(flow: Flow) -> None:
    call = await flow.call()
    status, _ = await flow.a2a.room_epochs.deactivate(
        "room-1", call.room_epoch, "delete-1", deactivated_at=datetime.now(UTC)
    )
    assert status == "accepted"


@pytest.mark.asyncio
@pytest.mark.parametrize("continuation_state", ["pending", "dispatching"])
@pytest.mark.parametrize("sender", ["kick", "continuation_phase"])
async def test_a_deleted_room_ends_the_reply_s_call_and_sends_nothing(
    continuation_state, sender
):
    flow = await Flow.start()
    flow.kicks.close()
    assert await flow.reply(settle=False) == "replied"
    if continuation_state == "dispatching":
        await flow.set_call(continuation_state="dispatching")
    await _room_deleted(flow)

    if sender == "kick":
        await _deliver(flow)
    else:
        await flow.set_call(next_attempt_at=datetime.now(UTC))
        await flow.continuation_phase()
    # Neither sender sends into the retired room; call recovery ends the call.
    assert flow.agent.messages == []
    await flow.recover_one_call()

    call = await flow.call()
    assert call.state == "expired"
    assert call.error_code == "room_epoch_gone"
    assert call.terminal_at is not None
    assert flow.agent.messages == []
    assert flow.agent.inspected == []
