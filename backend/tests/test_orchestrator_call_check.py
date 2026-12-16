"""The owner's check rules at Agent call acceptance.

A deny rule refuses a new Agent call in ``accept``: the call is not sent, its
result carries a fixed text, and the Step ends denied.
"""

from __future__ import annotations

import pytest

from execution.orchestrator.a2a_runtime.runtime import A2AAcceptanceConflict
from execution.orchestrator.models import ToolResultMessage
from execution.orchestrator.ports import AgentCallDenied
from execution.orchestrator.public_projection import canonical_settlement_payload
from policy import PolicyService
from policy.models import RuleCreate
from tests._orchestrator_a2a_helpers import invocation, prepared
from tests._orchestrator_helpers import NeverCancelled, make_run
from tests.fakes.policy import MemoryRuleStore
from tests.orchestrator_harness.fake_tools import RecordingFakeToolRuntime
from tests.test_orchestrator_a2a_runtime import setup
from tests.test_orchestrator_passthrough import (
    AGENT,
    AgentRuntime,
    make_passthrough_kernel,
)


class DenyingToolRuntime(RecordingFakeToolRuntime):
    """Refuses every new call to the tools a rule denies."""

    def __init__(self, deny: dict[str, str]) -> None:
        super().__init__()
        self.deny = deny
        self.denied_log: list[str] = []

    async def accept(self, invocation):
        rule_id = self.deny.get(invocation.tool.definition.name)
        if rule_id is not None:
            self.denied_log.append(invocation.invocation_id)
            raise AgentCallDenied(rule_id)
        return await super().accept(invocation)


def _tool_results(run) -> list[ToolResultMessage]:
    return [item for item in run.transcript if isinstance(item, ToolResultMessage)]


# -- A refused Step ------------------------------------------------------------


async def test_a_denied_step_counts_its_call_and_stores_the_fixed_text():
    tools = DenyingToolRuntime({AGENT: "rule_deny_travel"})
    kernel, _, _, history, run_id = await make_passthrough_kernel(runtime=tools)

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.run.status == "canceled"
    assert result.run.denied_rule_id == "rule_deny_travel"
    assert result.run.budget.agent_calls_used == 1
    assert len(tools.denied_log) == 1
    assert tools.execute_log == []
    (entry,) = result.run.tool_batches[0].entries
    assert entry.denied_by_rule
    (refused,) = _tool_results(result.run)
    assert refused.is_error
    assert refused.error_code == "agent_call_denied"
    # Neither the rule's id nor the exception's text is stored in the result.
    assert refused.error_message == (
        "A check rule set by the owner denies this agent call."
    )


async def test_a_denied_step_restarted_neither_asks_the_rules_nor_counts_again(
    monkeypatch,
):
    tools = DenyingToolRuntime({AGENT: "rule_deny_travel"})
    kernel, _, _, history, run_id = await make_passthrough_kernel(runtime=tools)
    real_checkpoint = kernel._checkpoint

    async def checkpoint(run, *args, **kwargs):
        if kwargs["command_id"].startswith("complete-tool-batch:"):
            raise ProcessDied
        return await real_checkpoint(run, *args, **kwargs)

    monkeypatch.setattr(kernel, "_checkpoint", checkpoint)
    with pytest.raises(ProcessDied):
        await kernel.run(run_id, signal=NeverCancelled(), lifecycle=history.lifecycle)
    monkeypatch.setattr(kernel, "_checkpoint", real_checkpoint)

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.run.status == "canceled"
    assert len(tools.denied_log) == 1
    assert result.run.budget.agent_calls_used == 1
    assert [m.error_code for m in _tool_results(result.run)] == ["agent_call_denied"]


async def test_a_step_whose_acceptance_fails_is_failed_not_denied():
    tools = AgentRuntime()
    tools.fail_accept_for = {AGENT}
    kernel, _, _, history, run_id = await make_passthrough_kernel(runtime=tools)

    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.run.status == "failed"
    assert result.run.cancellation_cause is None
    assert result.run.denied_rule_id is None
    (entry,) = result.run.tool_batches[0].entries
    assert not entry.denied_by_rule


# -- The check inside A2AAgentToolRuntime.accept ------------------------------


async def _rules(*creates: RuleCreate) -> PolicyService:
    service = PolicyService(MemoryRuleStore())
    for create in creates:
        await service.create(create)
    return service


async def test_accept_refuses_a_denied_agent_before_any_ledger_record():
    agent_id = prepared().binding.agent_id
    rules = await _rules(RuleCreate(agent_id=agent_id, answer="deny"))
    (rule,) = (await rules.list_rules()).rules
    runtime, ledger, authorization, dispatch, _ = await setup()
    runtime.call_check = rules

    with pytest.raises(AgentCallDenied) as denied:
        await runtime.accept(invocation())

    assert denied.value.rule_id == rule.rule_id
    assert await ledger.load("run-1", "call-1") is None
    assert authorization.calls == 0
    assert dispatch.commands == []


async def test_accept_lets_an_allowed_or_unmatched_agent_go():
    rules = await _rules(
        RuleCreate(agent_id="someone-else", answer="deny"),
        RuleCreate(answer="allow"),
    )
    runtime, ledger, _, _, _ = await setup()
    runtime.call_check = rules

    accepted = await runtime.accept(invocation())

    assert accepted.invocation_id == "call-1"
    assert await ledger.load("run-1", "call-1") is not None


async def test_a_replayed_acceptance_is_not_checked_again():
    runtime, _, _, _, _ = await setup()
    accepted = await runtime.accept(invocation())
    # A rule added after the call was accepted does not touch the call.
    runtime.call_check = await _rules(RuleCreate(answer="deny"))

    assert await runtime.accept(invocation()) == accepted


async def test_an_instance_with_no_rules_accepts_exactly_as_before():
    plain, plain_ledger, _, _, _ = await setup()
    checked, checked_ledger, _, _, _ = await setup()
    checked.call_check = await _rules()
    times = {"accepted_at", "updated_at"}

    with_check = await checked.accept(invocation())
    without = await plain.accept(invocation())

    assert with_check.model_dump(exclude=times) == without.model_dump(exclude=times)
    stored = await checked_ledger.load("run-1", "call-1")
    expected = await plain_ledger.load("run-1", "call-1")
    assert stored.model_dump(exclude=times) == expected.model_dump(exclude=times)


async def test_the_check_runs_after_the_binding_correlates():
    # A conflicting replay is refused for its own reason, not by a rule.
    runtime, _, _, _, _ = await setup()
    await runtime.accept(invocation())
    runtime.call_check = await _rules(RuleCreate(answer="deny"))
    changed = invocation().model_copy(update={"arguments": {"task": "other"}})

    with pytest.raises(A2AAcceptanceConflict):
        await runtime.accept(changed)


# -- Settlement payload --------------------------------------------------------


def test_only_a_policy_cancel_carries_the_rule_id():
    base = make_run()
    denied = base.model_copy(
        update={
            "status": "canceled",
            "cancellation_cause": "policy",
            "denied_rule_id": "rule_1",
        }
    )
    other = base.model_copy(
        update={"status": "canceled", "cancellation_cause": "user_requested"}
    )

    assert canonical_settlement_payload(denied)["rule_id"] == "rule_1"
    assert "rule_id" not in canonical_settlement_payload(other)


def _settled(**extra):
    from common.dto import RunSettledPayload

    return RunSettledPayload.model_validate(
        {
            "status": "canceled",
            "started_at": "2026-11-21T00:00:00Z",
            "settled_at": "2026-11-21T00:00:01Z",
            "duration_ms": 1000,
            **extra,
        }
    )


def test_the_settlement_contract_takes_a_rule_id_on_a_policy_cancel_only():
    from pydantic import ValidationError

    assert _settled(cancellation_code="policy", rule_id="rule_1").rule_id == "rule_1"
    assert _settled(cancellation_code="policy").rule_id is None
    with pytest.raises(ValidationError):
        _settled(cancellation_code="user_requested", rule_id="rule_1")


class ProcessDied(BaseException):
    """The process dies between two checkpoints."""


# -- A rule that answers "ask" --------------------------------------------------


async def test_accept_holds_a_call_a_rule_asks_about_before_any_ledger_record():
    from execution.orchestrator.ports import AgentCallNeedsAnswer

    agent_id = prepared().binding.agent_id
    rules = await _rules(RuleCreate(agent_id=agent_id, answer="ask"))
    (rule,) = (await rules.list_rules()).rules
    runtime, ledger, authorization, dispatch, _ = await setup()
    runtime.call_check = rules

    with pytest.raises(AgentCallNeedsAnswer) as held:
        await runtime.accept(invocation())

    assert held.value.rule_id == rule.rule_id
    assert await ledger.load("run-1", "call-1") is None
    assert authorization.calls == 0
    assert dispatch.commands == []


@pytest.mark.parametrize("answer", ["ask", "deny"])
async def test_an_approved_call_skips_only_the_rule_check(answer):
    # The owner's answer decides this call even if the rule now says
    # otherwise: changed to deny, or still ask (row 11).
    runtime, ledger, authorization, _, _ = await setup()
    runtime.call_check = await _rules(RuleCreate(answer=answer))

    accepted = await runtime.accept(invocation(), rule_approved=True)

    assert accepted.invocation_id == "call-1"
    assert await ledger.load("run-1", "call-1") is not None
    assert authorization.calls == 1


async def test_an_approved_call_after_its_rule_was_deleted_is_accepted():
    rules = await _rules(RuleCreate(answer="ask"))
    (rule,) = (await rules.list_rules()).rules
    await rules.delete(rule.rule_id)
    runtime, ledger, _, _, _ = await setup()
    runtime.call_check = rules

    await runtime.accept(invocation(), rule_approved=True)

    assert await ledger.load("run-1", "call-1") is not None


async def test_an_approved_call_is_still_refused_when_the_run_is_canceling():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from execution.orchestrator.a2a_runtime.runtime import A2AAcceptanceDenied

    run_store = SimpleNamespace(
        load=AsyncMock(return_value=SimpleNamespace(status="canceling"))
    )
    runtime, ledger, _, _, _ = await setup(run_store=run_store)
    runtime.call_check = await _rules(RuleCreate(answer="ask"))

    with pytest.raises(A2AAcceptanceDenied, match="not accepting"):
        await runtime.accept(invocation(), rule_approved=True)

    assert await ledger.load("run-1", "call-1") is None


@pytest.mark.parametrize("auth", ["denied", "unavailable"])
async def test_an_approved_call_is_still_refused_when_authorization_fails(auth):
    from execution.orchestrator.a2a_runtime.runtime import A2AAcceptanceDenied

    runtime, ledger, _, _, _ = await setup(auth=auth)
    runtime.call_check = await _rules(RuleCreate(answer="ask"))

    with pytest.raises(A2AAcceptanceDenied, match="authorization"):
        await runtime.accept(invocation(), rule_approved=True)

    assert await ledger.load("run-1", "call-1") is None
