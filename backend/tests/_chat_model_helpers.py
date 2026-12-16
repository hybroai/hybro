"""A scripted model and loop states for the bundled orchestrator's tests."""

from __future__ import annotations

from collections.abc import AsyncIterator

from chat.orchestrator.contracts.models import (
    ModelStreamEvent,
    OrchestratorProfile,
    OrchestratorRunState,
    UserMessage,
)
from tests import _orchestrator_helpers as core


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


def profile(profile_id: str = "fast", **limits) -> OrchestratorProfile:
    """A chat turn's profile, with a model route and a prompt."""
    return OrchestratorProfile.model_validate(
        core.profile(profile_id, **limits).model_dump()
    )


def make_run(profile_id: str = "fast", **limits) -> OrchestratorRunState:
    """A turn's loop state before its first model turn."""
    run = core.make_run(profile_id=profile_id, **limits)
    return OrchestratorRunState.model_validate(run.model_dump())


def user_message(text: str = "hello") -> UserMessage:
    return UserMessage.model_validate(core.user_message(text).model_dump())


__all__ = [
    "ScriptedModelRuntime",
    "final_events",
    "make_run",
    "profile",
    "tool_events",
    "user_message",
]
