"""A Run an older build ended because a check rule denied its call still reads so.

The Session's Step keeps that end today, so nothing writes such a Run; the
settlement, its contract and the Step's state keep reading the stored ones.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from common.dto import RunSettledPayload
from execution.orchestrator.public_projection import canonical_settlement_payload
from session.projection import resolve_state
from session.waiter import CorrelatedOutcome
from tests._orchestrator_helpers import make_run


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
    assert _settled(cancellation_code="policy", rule_id="rule_1").rule_id == "rule_1"
    assert _settled(cancellation_code="policy").rule_id is None
    with pytest.raises(ValidationError):
        _settled(cancellation_code="user_requested", rule_id="rule_1")


def test_a_stored_denied_run_reads_denied_with_its_rule():
    denied = make_run().model_copy(
        update={
            "status": "canceled",
            "cancellation_cause": "policy",
            "terminal_reason": "agent_call_denied",
            "denied_rule_id": "rule_deny_travel",
        }
    )
    outcome = CorrelatedOutcome(
        seen=True,
        run_id=denied.run_id,
        settlement=canonical_settlement_payload(denied),
    )

    assert resolve_state(outcome, closed=False) == (
        "denied",
        "The owner's check rule rule_deny_travel denied this agent call.",
    )
