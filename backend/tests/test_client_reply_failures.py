"""A reply the agent refuses, or that the transport never delivers (test 11).

Either way the Step fails: a client reads the outcome from the Step, never
from the reply's 202.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from execution.orchestrator.a2a_runtime.errors import RecoverableTransportError
from execution.orchestrator.a2a_runtime.models import (
    A2ADispatchReceipt,
    NormalizedA2AObservation,
)
from execution.orchestrator.models import TextPart
from tests._reply_harness import Flow


def _refused(command) -> A2ADispatchReceipt:
    return A2ADispatchReceipt(
        outcome="terminal",
        task_id="task-1",
        context_id="context-1",
        terminal_observation=NormalizedA2AObservation(
            observation_id="refused",
            source_kind="direct",
            source_identity="direct:refused",
            binding_scope="endpoint",
            event_kind="terminal",
            status="rejected",
            observed_at=datetime.now(UTC),
            task_id="task-1",
            context_id="context-1",
            cursor=command.command_id,
            content=[TextPart(text="I cannot use that.")],
        ),
    )


async def _settled(flow: Flow):
    await flow.observations_phase()
    await flow.drive()
    return await flow.run()


@pytest.mark.asyncio
async def test_a_reply_the_agent_refuses_fails_the_step():
    flow = await Flow.start()
    flow.agent.continuations.append(_refused)

    assert await flow.reply() == "replied"

    assert (await flow.call()).state == "rejected"
    run = await _settled(flow)
    assert run.status == "failed"
    assert len(flow.agent.messages) == 1


@pytest.mark.asyncio
async def test_a_reply_the_transport_never_delivers_fails_the_step():
    flow = await Flow.start()
    attempts = (await flow.call()).runtime_policy.max_transport_attempts
    flow.agent.continuations.extend(
        RecoverableTransportError("agent unreachable") for _ in range(attempts)
    )

    assert await flow.reply() == "replied"
    for _ in range(attempts + 2):
        if (await flow.call()).state == "failed":
            break
        # The retry's backoff has passed.
        await flow.set_call(next_attempt_at=datetime.now(UTC))
        await flow.continuation_phase()

    call = await flow.call()
    assert call.state == "failed"
    assert call.error_code == "agent_card_transport_unavailable"
    run = await _settled(flow)
    assert run.status == "failed"
    assert len(flow.agent.messages) == attempts
