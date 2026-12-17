"""What the kernel does with a held call, frozen before the wait moves.

``tests/fixtures/held_calls`` holds the owner's Question for each kind of call
and one stored Run that waits for the owner.
"""

from __future__ import annotations

import pytest

from common.dto.hitl import HITLRouteSnapshot
from execution.orchestrator.models import OrchestratorRunState, ToolCall
from tests._held_calls import QUESTION_TEXTS, held_call_document
from tests.test_orchestrator_rule_ask import passthrough


@pytest.mark.parametrize("name", QUESTION_TEXTS)
async def test_the_kernel_writes_the_frozen_question_text(name):
    case = QUESTION_TEXTS[name]
    kernel, store, _runtime, _port, _room, run_id = await passthrough()
    kernel.public_secret_values = tuple(case["secrets"])
    call = ToolCall(
        call_id="call-1", tool_name=case["label"], arguments=case["arguments"]
    )

    text = kernel._rule_ask_question(store.runs[run_id], call)

    assert text == case["text"]


def test_the_frozen_texts_show_no_secret():
    """The cases would prove nothing about masking if none had a secret."""
    masked = [case for case in QUESTION_TEXTS.values() if case["secrets"]]
    assert len(QUESTION_TEXTS) == 21
    assert len(masked) == 5
    for case in masked:
        shown = case["text"].replace("\u00a0", " ")
        assert not any(secret in shown for secret in case["secrets"])


def test_the_stored_held_run_and_its_question_load():
    frozen = held_call_document("passthrough_rule_hold")

    run = OrchestratorRunState.model_validate(frozen["run"])

    assert run.model_dump(mode="json") == frozen["run"]
    assert (run.status, run.profile.profile_id) == ("awaiting_user", "passthrough")
    (entry,) = run.tool_batches[0].entries
    assert entry.rule_hold.state == "asked"
    interaction, request = frozen["interaction"], frozen["request"]
    route = HITLRouteSnapshot.model_validate(interaction["route_snapshot"])
    assert route.orchestration_run_id == run.run_id
    assert route.fingerprint == interaction["route_fingerprint"]
    assert (interaction["status"], request["status"]) == ("open", "pending")
    assert request["source_step_id"] == entry.call_id
