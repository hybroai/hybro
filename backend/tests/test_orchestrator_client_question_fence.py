"""The owner fence for a Run that holds questions for its client."""

from __future__ import annotations

from execution.orchestrator.models import ToolBatchEntry, ToolCallBatch
from execution.orchestrator_routing import _publication_visible
from tests._orchestrator_helpers import make_run


def _run(*, kinds=("questionnaire",), entry_state="input_required"):
    run = make_run()
    run = run.model_copy(
        update={
            "request": run.request.model_copy(
                update={"client_question_kinds": list(kinds)}
            )
        }
    )
    if entry_state is None:
        return run
    entry = ToolBatchEntry(
        call_id="call-1",
        assistant_message_id="assistant-1",
        source_index=0,
        tool_name="surface_agent_questions",
        state=entry_state,
        interaction_id="inter-1",
    )
    batch = ToolCallBatch(assistant_message_id="assistant-1", entries=[entry])
    return run.model_copy(update={"tool_batches": [batch]})


def test_a_run_without_held_kinds_shows_every_question():
    assert _publication_visible(_run(kinds=()), False, "inter-1") is True


def test_an_unpublished_held_question_is_not_visible():
    assert _publication_visible(_run(), False, "inter-1") is False


def test_a_published_question_with_a_pending_surface_entry_is_not_visible():
    assert _publication_visible(_run(entry_state="pending"), True, "inter-1") is False


def test_a_published_question_with_a_suspended_surface_entry_is_visible():
    assert _publication_visible(_run(), True, "inter-1") is True


def test_another_questions_pending_entry_does_not_hide_this_one():
    run = _run(entry_state="pending")

    assert _publication_visible(run, True, "inter-2") is True
