"""An owner's cancel of a Step whose Agent question is held for the client.

A held question was never published, so the open turn holds no request for
it. The cancel must not emit a canonical response for it, or the room
snapshot's fold refuses the record while the turn is open.
"""

from __future__ import annotations

import pytest

from tests._reply_harness import Flow


@pytest.mark.asyncio
async def test_canceling_a_held_question_folds_and_cancels_the_step():
    flow = await Flow.start()
    held = await flow.run()
    assert held.status == "waiting_external"
    entry = held.tool_batches[0].entries[0]
    assert entry.held_interaction_id == "interaction-1"
    assert not await flow.hitl.is_published("interaction-1")
    assert flow.of_kind("hitl_request") == []

    ack = await flow.cancel()
    await flow.settle_projection()

    assert ack.status == "canceled"
    assert (await flow.run()).status == "canceled"
    assert (await flow.call()).state == "canceled"
    assert await flow.hitl.get_eligible_interactions("room-1") == []
    assert flow.of_kind("hitl_response") == []
    snapshot = flow.fold()
    turn = snapshot["turns"][0]
    assert turn["state"] == "canceled"
    assert turn["hitl_interactions"] == []
