from __future__ import annotations

import pytest

from execution.model_loop.compaction import (
    DeterministicFakeCompactor,
)
from execution.model_loop.context import ContextCompiler, UnresolvedToolBatchError
from execution.orchestrator.models import (
    AssistantMessage,
    TextPart,
    ToolCall,
    ToolInteractionMessage,
    ToolInteractionQuestion,
    ToolResultMessage,
)
from execution.orchestrator.profiles import (
    ModelRouteConfiguration,
    ProfileConfiguration,
    PromptConfiguration,
    resolve_profile_snapshot,
)
from tests._orchestrator_helpers import NOW, NeverCancelled, make_run, user_message


def make_chat_run(*, context_window=4096, max_output_tokens=256):
    """A Run whose profile has a model route: the compiler reads its limits."""
    profile = resolve_profile_snapshot(
        ProfileConfiguration(
            profile_id="fast",
            max_model_turns=5,
            grace_model_turns=1,
            max_agent_calls=10,
            max_parallel_calls=3,
            max_transport_retries_per_call=1,
            max_compactions=1,
            deadline_seconds=120,
            initial_routing="explicit_agent_first",
            tool_execution="parallel",
            finalization="light",
        ),
        model=ModelRouteConfiguration(
            route="test_openai_native",
            provider="openai",
            model_id="gpt-test",
            api="chat_completions",
            supports_native_tools=True,
            supports_provider_strict_schema=True,
            supports_local_structured_action=False,
            context_window=context_window,
            max_output_tokens=max_output_tokens,
            temperature=0,
            provider_timeout_seconds=30,
            max_provider_retries=2,
        ),
        prompt=PromptConfiguration(
            prompt_id="test", version="1", rendered_system_prompt="Be useful."
        ),
    )
    return make_run().model_copy(update={"profile": profile})


def pair(index):
    call_id = f"call-{index}"
    return [
        AssistantMessage(
            message_id=f"assistant-{index}",
            content=[],
            tool_calls=[ToolCall(call_id=call_id, tool_name="echo", arguments={})],
            finish_reason="tool_calls",
            usage=None,
            created_at=NOW,
        ),
        ToolResultMessage(
            message_id=f"result-{index}",
            call_id=call_id,
            tool_name="echo",
            status="completed",
            content=[TextPart(text="x" * 200)],
            artifact_refs=[],
            is_error=False,
            created_at=NOW,
        ),
    ]


def test_context_compaction_is_deterministic_non_destructive_and_pair_safe():
    run = make_chat_run(context_window=500, max_output_tokens=100)
    transcript = [user_message("original"), *pair(1), *pair(2), *pair(3)]
    run = run.model_copy(update={"transcript": transcript})
    original = run.model_dump_json()
    compiler = ContextCompiler()

    first = compiler.compile(run, tools=[], summary="prior facts")
    second = compiler.compile(run, tools=[], summary="prior facts")

    assert first == second
    assert first.kind == "ready" and first.compacted is True
    assert (
        first.estimated_input_tokens + first.reserved_output_tokens
        <= run.profile.model.context_window
    )
    retained = set(first.retained_transcript_indexes)
    for index in (1, 3, 5):
        assert (index in retained) == (index + 1 in retained)
    assert run.model_dump_json() == original
    assert len(first.messages) < len(transcript) + 1


def test_oversized_transcript_requires_explicit_compaction_without_silent_tail():
    run = make_chat_run(context_window=500, max_output_tokens=100)
    transcript = [user_message("original"), *pair(1), *pair(2), *pair(3)]
    run = run.model_copy(update={"transcript": transcript})

    compiled = ContextCompiler().compile(run, tools=[])

    assert compiled.kind == "needs_compaction"
    assert compiled.retained_transcript_indexes == tuple(range(len(transcript)))


def test_compacted_view_requires_first_user_request_to_fit():
    run = make_chat_run(context_window=300, max_output_tokens=100)
    run = run.model_copy(update={"transcript": [user_message("x" * 1_000)]})

    compiled = ContextCompiler().compile(run, tools=[], summary="summary")

    assert compiled.kind == "context_unfit"
    assert compiled.retained_transcript_indexes == ()


def test_context_rejects_unresolved_tool_calls():
    run = make_chat_run()
    run = run.model_copy(update={"transcript": [user_message(), pair(1)[0]]})
    with pytest.raises(UnresolvedToolBatchError):
        ContextCompiler().compile(run, tools=[])


@pytest.mark.asyncio
async def test_deterministic_compactor_reduces_view_without_mutating_messages():
    messages = [object(), object(), object()]

    async def on_event(event):
        raise AssertionError(f"unexpected event {event}")

    result = await DeterministicFakeCompactor().compact(
        messages,
        turn_id="compaction-1",
        remaining_provider_retries=0,
        deadline_at=NOW,
        on_event=on_event,
        signal=NeverCancelled(),
    )
    assert result.summary == "Compacted 3 prior model messages."
    assert len(messages) == 3


def test_context_compaction_with_multi_round_interactions():
    run = make_chat_run(context_window=4000, max_output_tokens=100)

    agent_call = AssistantMessage(
        message_id="a1",
        content=[],
        tool_calls=[
            ToolCall(
                call_id="call-1",
                tool_name="travel_planner",
                arguments={"task": "Plan trip"},
            )
        ],
        finish_reason="tool_calls",
        usage=None,
        created_at=NOW,
    )
    interaction1 = ToolInteractionMessage(
        message_id="interaction:call-1:fp1",
        call_id="call-1",
        tool_name="travel_planner",
        presentation_id="prs_1",
        interaction_id="interaction-1",
        interaction_fingerprint="fp1",
        questions=[
            ToolInteractionQuestion(
                question_id="q-1",
                interaction_kind="questionnaire",
                prompt="Destination?",
                answer_kind="text",
                required=True,
            )
        ],
        created_at=NOW,
    )
    surface_call = AssistantMessage(
        message_id="assistant-surface",
        content=[],
        tool_calls=[
            ToolCall(
                call_id="call-surface",
                tool_name="surface_agent_questions",
                arguments={},
            )
        ],
        finish_reason="tool_calls",
        usage=None,
        created_at=NOW,
    )
    surface_result = ToolResultMessage(
        message_id="result-surface",
        call_id="call-surface",
        tool_name="surface_agent_questions",
        status="completed",
        content=[TextPart(text="Answers applied")],
        artifact_refs=[],
        is_error=False,
        created_at=NOW,
    )
    interaction2 = ToolInteractionMessage(
        message_id="interaction:call-1:fp2",
        call_id="call-1",
        tool_name="travel_planner",
        presentation_id="prs_2",
        interaction_id="interaction-2",
        interaction_fingerprint="fp2",
        questions=[
            ToolInteractionQuestion(
                question_id="q-2",
                interaction_kind="questionnaire",
                prompt="Duration?",
                answer_kind="text",
                required=True,
            )
        ],
        created_at=NOW,
    )
    completed = ToolResultMessage(
        message_id="result-final",
        call_id="call-1",
        tool_name="travel_planner",
        status="completed",
        content=[TextPart(text="Here is your travel plan")],
        artifact_refs=[],
        is_error=False,
        created_at=NOW,
    )

    transcript = [
        user_message("Plan trip"),
        agent_call,
        interaction1,
        surface_call,
        surface_result,
        interaction2,
        completed,
    ]

    run = run.model_copy(update={"transcript": transcript})
    compiled = ContextCompiler().compile(run, tools=[], summary="Previous summary")
    assert compiled.kind == "ready"
    assert compiled.compacted is True
    # Verify summary message is first and all parts of the multi-round interaction are preserved
    assert len(compiled.messages) == 4
    assert compiled.messages[0].role == "user"
    assert "[summary] Previous summary" in compiled.messages[0].content[0].text
    assert compiled.messages[1].role == "user"
    assert "Plan trip" in compiled.messages[1].content[0].text
    assert compiled.messages[2].role == "assistant"
    assert compiled.messages[3].role == "tool"


def test_context_compaction_with_terminal_flush_order():
    run = make_chat_run(context_window=4000, max_output_tokens=100)

    parent_assistant = AssistantMessage(
        message_id="a-parent",
        content=[],
        tool_calls=[
            ToolCall(
                call_id="call-parent",
                tool_name="travel_planner",
                arguments={"task": "Plan trip"},
            )
        ],
        finish_reason="tool_calls",
        usage=None,
        created_at=NOW,
    )
    interaction = ToolInteractionMessage(
        message_id="interaction:call-parent:fp1",
        call_id="call-parent",
        tool_name="travel_planner",
        presentation_id="prs_1",
        interaction_id="interaction-1",
        interaction_fingerprint="fp1",
        questions=[
            ToolInteractionQuestion(
                question_id="q-1",
                interaction_kind="questionnaire",
                prompt="Destination?",
                answer_kind="text",
                required=True,
            )
        ],
        created_at=NOW,
    )
    surface_assistant = AssistantMessage(
        message_id="a-surface",
        content=[],
        tool_calls=[
            ToolCall(
                call_id="call-surface",
                tool_name="surface_agent_questions",
                arguments={},
            )
        ],
        finish_reason="tool_calls",
        usage=None,
        created_at=NOW,
    )
    parent_result = ToolResultMessage(
        message_id="result-parent",
        call_id="call-parent",
        tool_name="travel_planner",
        status="completed",
        content=[TextPart(text="Travel plan generated")],
        artifact_refs=[],
        is_error=False,
        created_at=NOW,
    )
    surface_result = ToolResultMessage(
        message_id="result-surface",
        call_id="call-surface",
        tool_name="surface_agent_questions",
        status="completed",
        content=[TextPart(text="Answers applied")],
        artifact_refs=[],
        is_error=False,
        created_at=NOW,
    )

    # Actual terminal flush order: parent assistant -> interaction -> surface assistant -> parent result -> surface result
    transcript = [
        user_message("Plan trip"),
        parent_assistant,
        interaction,
        surface_assistant,
        parent_result,
        surface_result,
    ]

    run = run.model_copy(update={"transcript": transcript})
    compiled = ContextCompiler().compile(run, tools=[], summary="Previous summary")
    assert compiled.kind == "ready"
    assert compiled.compacted is True
    assert len(compiled.messages) == 4
