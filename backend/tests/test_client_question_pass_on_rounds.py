"""A pass on belongs to its round: exact ids, the call entry only (R16, R18)."""

from __future__ import annotations

from execution.orchestrator.models import ToolBatchEntry
from execution.orchestrator.run_state import (
    SURFACE_AGENT_QUESTIONS_TOOL_NAME,
    client_question_action_observation,
    pass_on_in_round,
    pass_on_observation_id,
    pass_on_receipt,
)
from tests._orchestrator_helpers import NOW
from tests.test_orchestrator_passthrough import make_passthrough_run


def _entry(**updates) -> ToolBatchEntry:
    values = {
        "call_id": "call-1",
        "assistant_message_id": "assistant-1",
        "source_index": 0,
        "tool_name": "agent_travel",
        "state": "input_required",
        "suspended_call_record_id": "parent-1",
        "interaction_id": "X",
        "interaction_fingerprint": "fp-x",
    }
    values.update(updates)
    return ToolBatchEntry(**values)


def _surface() -> ToolBatchEntry:
    return ToolBatchEntry(
        call_id="call-surface",
        assistant_message_id="assistant-1",
        source_index=0,
        tool_name=SURFACE_AGENT_QUESTIONS_TOOL_NAME,
        state="input_required",
        surface_for_call_record_id="parent-1",
        suspended_call_record_id="parent-1",
        interaction_id="X",
        interaction_fingerprint="fp-x",
    )


def _run(call_entry: ToolBatchEntry, *, surface: bool = True):
    from execution.orchestrator.models import ToolCallBatch

    run = make_passthrough_run()
    entries = [call_entry]
    if surface:
        entries.append(_surface())
    batch = ToolCallBatch(assistant_message_id="assistant-1", entries=entries)
    return run.model_copy(update={"tool_batches": [batch]})


def test_round_zero_ids_are_todays():
    assert pass_on_observation_id("X", 1, 0) == "pass_on:X:1"
    assert pass_on_observation_id("X", 1, 2) == "pass_on:X:1:2"
    observation = client_question_action_observation(
        call_id="call-1",
        interaction_id="X",
        interaction_revision=1,
        observed_at=NOW,
    )
    assert observation.observation_id == "pass_on:X:1"
    later = client_question_action_observation(
        call_id="call-1",
        interaction_id="X",
        interaction_revision=1,
        observed_at=NOW,
        round=1,
    )
    assert later.observation_id == "pass_on:X:1:1"


def test_rule_one_counts_only_the_current_rounds_id():
    at_zero = _entry(processed_observation_ids=["pass_on:X:1"])
    assert pass_on_in_round(at_zero, "X", 1) is True

    at_one = at_zero.model_copy(update={"client_question_round": 1})
    assert pass_on_in_round(at_one, "X", 1) is False

    passed_at_one = at_one.model_copy(
        update={"processed_observation_ids": ["pass_on:X:1", "pass_on:X:1:1"]}
    )
    assert pass_on_in_round(passed_at_one, "X", 1) is True


def test_rule_one_needs_the_exact_interaction_and_revision():
    entry = _entry(processed_observation_ids=["pass_on:X:2"])
    assert pass_on_in_round(entry, "X", 1) is False

    # ``pass_on:X:2:1`` is the round-0 id of the interaction ``X:2``; the
    # prefix match of today counted it for X.
    entry = _entry(client_question_round=1, processed_observation_ids=["pass_on:X:2:1"])
    assert pass_on_in_round(entry, "X", 1) is False

    on_x1 = _entry(interaction_id="X:1", processed_observation_ids=["pass_on:X:1"])
    assert pass_on_in_round(on_x1, "X:1", 1) is False


def test_rule_one_reads_the_call_entry_not_a_surface_entry():
    run = _run(_entry(processed_observation_ids=[]))
    # The surface entry carries X and no pass-on ids; it never counts.
    assert pass_on_receipt(run, "X", 1) == "none"
    assert pass_on_in_round(run.tool_batches[0].entries[1], "X", 1) is False


def test_rule_two_keeps_the_receipt_after_the_agent_moved_on():
    for recorded in ("pass_on:X:1", "pass_on:X:1:1"):
        moved = _entry(
            interaction_id="Y",
            interaction_fingerprint="fp-y",
            processed_observation_ids=[recorded],
        )
        assert pass_on_receipt(_run(moved), "X", 1) == "recorded"


def test_rule_two_a_pass_on_of_a_round_that_is_over_is_superseded():
    later = _entry(
        client_question_round=1,
        held_interaction_id=None,
        processed_observation_ids=["pass_on:X:1"],
    )
    assert pass_on_receipt(_run(later), "X", 1) == "superseded"

    holding = later.model_copy(update={"held_interaction_id": "X"})
    assert pass_on_receipt(_run(holding), "X", 1) == "none"


def test_rule_two_in_round_is_recorded():
    entry = _entry(processed_observation_ids=["pass_on:X:1"])
    assert pass_on_receipt(_run(entry), "X", 1) == "recorded"
    assert pass_on_receipt(_run(_entry()), "X", 1) == "none"
