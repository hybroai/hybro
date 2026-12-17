from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from hashlib import sha256

from execution.orchestrator.models import (
    AuthorizationBasis,
    CandidateScopeSnapshot,
    OrchestratorProfile,
    OrchestratorRunState,
    PromptSnapshot,
    ResolvedModelSnapshot,
    TextPart,
    UserMessage,
)
from execution.orchestrator.profiles import (
    ProfileConfiguration,
    resolve_profile_snapshot,
)
from execution.orchestrator.session import (
    DefaultRunFactory,
    EventCancellationSignal,
    RoomAgentSessionConfig,
)
from tests.orchestrator_harness.fake_tools import (
    StaticFakeToolCatalog,
)

NOW = datetime(2030, 1, 1, tzinfo=UTC)


class FixedClock:
    def now(self) -> datetime:
        return NOW


class FixedIDs:
    def __init__(self) -> None:
        self.value = 0

    def new_id(self, prefix: str) -> str:
        self.value += 1
        return f"{prefix}-{self.value}"


class NeverCancelled:
    cancelled = False

    async def wait(self) -> None:
        await asyncio.Event().wait()


def profile(profile_id: str = "passthrough", **limits) -> OrchestratorProfile:
    """A Step's profile, or with ``fast`` or ``ultimate`` a chat Run's."""
    if profile_id != "passthrough":
        return _chat_profile(profile_id, **limits)
    assert not limits, "a Step's limits are fixed"
    return resolve_profile_snapshot(
        ProfileConfiguration(
            profile_id="passthrough",
            max_model_turns=0,
            grace_model_turns=0,
            max_agent_calls=1,
            max_parallel_calls=1,
            max_transport_retries_per_call=2,
            max_compactions=0,
            deadline_seconds=300,
            initial_routing="explicit_agent_first",
            tool_execution="sequential",
            finalization="pass_through",
        )
    )


def _chat_profile(
    profile_id: str,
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


def session_config(**profile_kwargs) -> RoomAgentSessionConfig:
    return RoomAgentSessionConfig(
        session_id="session-1",
        conversation_id="room-1",
        profile=profile(**profile_kwargs),
        candidate_scope=CandidateScopeSnapshot(
            snapshot_id="scope-1",
            source="test",
            conversation_id="room-1",
            agent_ids=[],
            authorization_basis=AuthorizationBasis(kind="room_member"),
        ),
        room_epoch=1,
        requesting_subject_id="user-1",
        tool_catalog=StaticFakeToolCatalog(),
    )


def user_message(text: str = "hello") -> UserMessage:
    return UserMessage(
        message_id="user-1", content=[TextPart(text=text)], created_at=NOW
    )


def make_run(**profile_kwargs) -> OrchestratorRunState:
    config = session_config(**profile_kwargs)
    return DefaultRunFactory(
        clock=FixedClock(),
        id_factory=FixedIDs(),
    ).create_run(config=config, message=user_message(), client_request_id="request-1")


__all__ = [
    "EventCancellationSignal",
    "FixedClock",
    "FixedIDs",
    "NOW",
    "NeverCancelled",
    "make_run",
    "profile",
    "session_config",
    "user_message",
]


async def drain_pass_end_hooks(hooks) -> None:
    """Wait until every hook ``hooks`` started, and any it started, ran."""
    for _ in range(100):
        pending = list(hooks._tasks)
        if not pending:
            return
        await asyncio.gather(*pending, return_exceptions=True)
        # Let a finished task's done callback drop it from ``hooks._tasks``.
        await asyncio.sleep(0)
    raise AssertionError("pass-end hooks kept scheduling more hooks")


def patch_fake_projectors(monkeypatch, composition) -> list[str]:
    """Replace the composition's Mongo projectors with recording fakes.

    A composed runtime over Mongo mocks then settles a Run it projects.
    Returns the kinds projected, in order.
    """
    projected: list[str] = []

    class FakeProjector:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        async def project(self, intent, _run):
            projected.append(intent.kind)
            return "accepted"

    for name in ("MongoAppendEventProjector", "MongoFinalMessageProjector"):
        monkeypatch.setattr(composition, name, FakeProjector)
    return projected
