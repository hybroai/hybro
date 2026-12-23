"""A scripted model and loop states for the bundled orchestrator's tests."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta
from hashlib import sha256

from chat.orchestrator.contracts.models import (
    AuthorizationBasis,
    BudgetState,
    CandidateScopeSnapshot,
    ModelStreamEvent,
    OrchestratorProfile,
    OrchestratorRunState,
    PromptSnapshot,
    RecoveryClaim,
    ResolvedModelSnapshot,
    RunRequestSnapshot,
    TextPart,
    UserMessage,
)
from tests._kept_helpers import NOW


class ScriptedModelRuntime:
    def __init__(self, scripts: list[list[ModelStreamEvent]]) -> None:
        self.scripts = list(scripts)
        self.requests = []

    async def stream_turn(self, request, *, signal) -> AsyncIterator[ModelStreamEvent]:
        self.requests.append(request)
        if signal.cancelled:
            yield ModelStreamEvent(kind="error", error_class="aborted", retryable=False)
            return
        if not self.scripts:
            raise AssertionError("unexpected model turn")
        for event in self.scripts.pop(0):
            yield event


def final_events(text: str = "done") -> list[ModelStreamEvent]:
    return [
        ModelStreamEvent(kind="attempt_started", attempt=1),
        ModelStreamEvent(kind="text_delta", attempt=1, delta=text),
        ModelStreamEvent(kind="finish", attempt=1, finish_reason="stop"),
    ]


def tool_events(*calls: tuple[str, str, str]) -> list[ModelStreamEvent]:
    events = [ModelStreamEvent(kind="attempt_started", attempt=1)]
    for call_id, name, arguments_json in calls:
        events.extend(
            [
                ModelStreamEvent(
                    kind="tool_call_start",
                    attempt=1,
                    call_id=call_id,
                    tool_name=name,
                ),
                ModelStreamEvent(
                    kind="tool_call_arguments_delta",
                    attempt=1,
                    call_id=call_id,
                    delta=arguments_json,
                ),
                ModelStreamEvent(kind="tool_call_end", attempt=1, call_id=call_id),
            ]
        )
    events.append(
        ModelStreamEvent(kind="finish", attempt=1, finish_reason="tool_calls")
    )
    return events


def profile(
    profile_id: str = "fast",
    *,
    tool_execution: str = "parallel",
    max_model_turns: int = 5,
    grace_model_turns: int = 1,
    context_window: int = 4096,
    max_output_tokens: int = 256,
    max_agent_calls: int = 10,
    max_input_tokens_total: int | None = 10000,
    max_output_tokens_total: int | None = 5000,
) -> OrchestratorProfile:
    """A chat turn's profile, with a model route and a prompt."""
    prompt = "Be useful."
    return OrchestratorProfile(
        profile_id=profile_id,
        max_model_turns=max_model_turns,
        grace_model_turns=grace_model_turns,
        max_agent_calls=max_agent_calls,
        max_parallel_calls=min(3, max_agent_calls),
        max_transport_retries_per_call=1,
        max_provider_retries_total=4,
        max_input_tokens_total=max_input_tokens_total,
        max_output_tokens_total=max_output_tokens_total,
        max_compactions=1,
        deadline_seconds=120,
        initial_routing="explicit_agent_first",
        tool_execution=tool_execution,
        finalization="light",
        model=ResolvedModelSnapshot(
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
            structured_action_validation="unsupported",
            tool_strategy="native",
        ),
        prompt=PromptSnapshot(
            prompt_id="test",
            version="1",
            content_digest=sha256(prompt.encode()).hexdigest(),
            rendered_system_prompt=prompt,
        ),
    )


def user_message(text: str = "hello") -> UserMessage:
    return UserMessage(
        message_id="user-1", content=[TextPart(text=text)], created_at=NOW
    )


def make_run(profile_id: str = "fast", **limits) -> OrchestratorRunState:
    """A turn's loop state before its first model turn, in room-1 at epoch 1."""
    run_profile = profile(profile_id, **limits)
    message = user_message()
    fingerprint = sha256(
        f"room-1:1:user-1:{message.model_dump_json()}".encode()
    ).hexdigest()
    deadline = NOW + timedelta(seconds=run_profile.deadline_seconds)
    return OrchestratorRunState(
        run_id="run-1",
        session_id="session-1",
        conversation_id="room-1",
        client_request_id="request-1",
        request=RunRequestSnapshot(
            request_fingerprint=fingerprint,
            room_epoch=1,
            requesting_subject_id="user-1",
            user_message_id=message.message_id,
        ),
        profile=run_profile,
        candidate_scope=CandidateScopeSnapshot(
            snapshot_id="scope-1",
            source="test",
            conversation_id="room-1",
            agent_ids=[],
            authorization_basis=AuthorizationBasis(kind="room_member"),
        ),
        status="running",
        transcript=[message],
        tool_catalog=None,
        resource_manifest=None,
        tool_batches=[],
        artifact_refs=[],
        budget=BudgetState(deadline_at=deadline),
        proposed_final_message_id=None,
        terminal_reason=None,
        projection_state="pending",
        recovery_claim=RecoveryClaim(next_attempt_at=deadline),
        projection_outbox=[],
        processed_command_ids=[],
        state_version=0,
        created_at=NOW,
        updated_at=NOW,
    )


__all__ = [
    "ScriptedModelRuntime",
    "final_events",
    "make_run",
    "profile",
    "tool_events",
    "user_message",
]
