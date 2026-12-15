"""A Run that fails for want of a usable model Provider.

Its public settlement says ``provider_error`` with the gateway's text, which
directs the owner to Settings, Model provider; every other failure keeps the
generic ``internal_error``.
"""

from __future__ import annotations

import pytest

from common.dto import RunSettledPayload
from execution.orchestrator.public_projection import canonical_settlement_payload
from execution.orchestrator.settlement import (
    TerminalStatusCommitRequest,
    commit_terminal_status,
)
from llm_gateway.errors import ProviderNotConfigured
from tests._orchestrator_helpers import NOW, make_run


def _failed_run(reason: str):
    run = make_run()
    request = TerminalStatusCommitRequest(
        expected_state_version=run.state_version,
        command_id="terminate:failed",
        event_id="event-1",
        event_sequence=1,
        event_intent_id="intent-event-1",
        public_run_intent_id="intent-run-1",
        public_run_target=run.run_id,
        status="failed",
        terminal_reason=reason,
        cancellation_cause=None,
        created_at=NOW,
    )
    committed = commit_terminal_status(run, request=request)
    assert committed.outcome == "accepted"
    return committed.run


@pytest.mark.parametrize("code", ["provider_not_configured", "credential_invalid"])
def test_an_unusable_provider_settles_provider_error_with_the_gateways_text(code):
    payload = canonical_settlement_payload(_failed_run(code))

    assert payload["status"] == "failed"
    assert payload["failure_code"] == "provider_error"
    assert payload["error_summary"] == str(ProviderNotConfigured(code))
    assert "Settings, Model provider" in payload["error_summary"]
    RunSettledPayload.model_validate(payload)


@pytest.mark.parametrize("reason", ["interrupted", "internal_error", "model_failed"])
def test_any_other_failure_stays_internal_error(reason):
    payload = canonical_settlement_payload(_failed_run(reason))

    assert payload["failure_code"] == "internal_error"
    assert payload["error_summary"] == "The run could not be completed."
    RunSettledPayload.model_validate(payload)
