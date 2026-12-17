from __future__ import annotations

from hashlib import sha256

import pytest

from chat.orchestrator.contracts.profiles import UnsupportedProviderCapabilities
from chat.orchestrator.loop.profiles import (
    BASE_ORCHESTRATOR_SYSTEM_PROMPT,
    FAST_ORCHESTRATOR_SYSTEM_PROMPT,
    ULTIMATE_ORCHESTRATOR_SYSTEM_PROMPT,
    OrchestratorProfileResolutionError,
    OrchestratorProfileResolver,
    PromptAssetRegistry,
    resolve_chat_profiles,
)
from common.config.loader import Settings
from llm_gateway.errors import LLMModelRoutingError
from llm_gateway.model_registry import ModelRegistryImpl, ModelRouteInfo


def _route(**updates) -> ModelRouteInfo:
    values = {
        "logical_name": "supervisor_model",
        "provider": "openai",
        "model_id": "gpt-6.1-terra",
        "api": "chat_completions",
        "supports_native_tools": True,
        "supports_provider_strict_schema": True,
        "supports_local_structured_action": False,
        "context_window": 128000,
        "max_output_tokens": 8192,
        "default_temperature": None,
        "timeout_seconds": 60.0,
        "max_provider_retries": 1,
        "supported_thinking_levels": ("low", "medium", "high"),
    }
    values.update(updates)
    return ModelRouteInfo(**values)


class FakeModelRegistry:
    def __init__(self, routes: dict[str, ModelRouteInfo] | None = None) -> None:
        self._routes = dict(routes or {})

    def get_route_configuration(self, logical_name: str) -> ModelRouteInfo:
        try:
            return self._routes[logical_name]
        except KeyError as exc:
            raise LLMModelRoutingError(
                f"No orchestrator model route configured for {logical_name!r}"
            ) from exc


def test_parameter_table_defaults_are_pinned():
    fields = Settings.model_fields
    assert fields["orchestrator_fast_model_route"].default == "supervisor_model"
    assert fields["orchestrator_fast_prompt_id"].default == "orchestrator_fast"
    assert fields["orchestrator_fast_prompt_version"].default == "5"
    assert fields["orchestrator_fast_max_model_turns"].default == 12
    assert fields["orchestrator_fast_max_agent_calls"].default == 10

    assert fields["orchestrator_ultimate_model_route"].default == "supervisor_model"
    assert fields["orchestrator_ultimate_prompt_id"].default == "orchestrator_ultimate"
    assert fields["orchestrator_ultimate_prompt_version"].default == "5"
    assert fields["orchestrator_ultimate_max_model_turns"].default == 24
    assert fields["orchestrator_ultimate_max_agent_calls"].default == 20


def test_orchestrator_prompts_let_the_model_decide_when_tools_are_needed():
    for prompt in (
        FAST_ORCHESTRATOR_SYSTEM_PROMPT,
        ULTIMATE_ORCHESTRATOR_SYSTEM_PROMPT,
    ):
        assert "CONVERSATION CONTINUITY" in prompt
        assert "Preserve relevant facts, recommendations" in prompt
        assert "TOOL DECISION" in prompt
        assert "actually requires an Agent" in prompt
        assert "Agent availability alone is never a reason" in prompt
        assert "follow-ups answerable from existing context" in prompt
        assert "DELEGATION FIRST" not in prompt
        assert "MUST call" not in prompt


def test_orchestrator_prompts_treat_prior_answers_as_context_not_execution_proof():
    for prompt in (
        FAST_ORCHESTRATOR_SYSTEM_PROMPT,
        ULTIMATE_ORCHESTRATOR_SYSTEM_PROMPT,
    ):
        assert "relevant prior conversation are evidence" in prompt
        assert "authoritative records of what Hybro already told" in prompt
        assert "do not, by themselves, prove that a new external action" in prompt
        assert "Tool-call arguments are intentions, not results" in prompt


def test_openai_reasoning_routes_use_responses_api_for_native_tools():
    registry = ModelRegistryImpl(
        Settings(
            lead_ai_model="gpt-6.1-terra",
            classifier_ai_model="gpt-6-luna",
            supervisor_model="gpt-5.4-mini",
        ),
        generation_provider="openai",
    )

    assert registry.get_route_configuration("supervisor_model").api == "responses"
    assert registry.get_route_configuration("lead_ai_model").api == "responses"
    assert registry.get_route_configuration("classifier_ai_model").api == "responses"


def test_fast_and_ultimate_profiles_resolve_from_defaults():
    registry = FakeModelRegistry({"supervisor_model": _route()})
    resolver = OrchestratorProfileResolver(
        model_registry=registry, settings_obj=Settings()
    )

    fast = resolver.resolve("fast")
    ultimate = resolver.resolve("ultimate")

    assert fast.profile_id == "fast"
    assert fast.model.route == "supervisor_model"
    assert fast.model.model_id == "gpt-6.1-terra"
    assert fast.prompt.prompt_id == "orchestrator_fast"
    assert fast.prompt.version == "5"
    assert fast.prompt.rendered_system_prompt == FAST_ORCHESTRATOR_SYSTEM_PROMPT
    assert fast.initial_routing == "explicit_agent_first"
    assert fast.finalization == "pass_through"
    assert fast.max_model_turns == 12
    assert fast.max_agent_calls == 10
    assert fast.max_parallel_calls == 3
    assert fast.max_transport_retries_per_call == 2
    assert fast.max_compactions == 2

    assert ultimate.profile_id == "ultimate"
    assert ultimate.prompt.prompt_id == "orchestrator_ultimate"
    assert ultimate.prompt.version == "5"
    assert ultimate.initial_routing == "explicit_agent_first"
    assert ultimate.finalization == "pass_through"
    assert ultimate.max_model_turns == 24
    assert ultimate.max_agent_calls == 20
    assert ultimate.max_parallel_calls == 4
    assert ultimate.max_transport_retries_per_call == 3
    assert ultimate.max_compactions == 3


@pytest.mark.parametrize(
    ("profile_id", "agent_calls", "parallel_calls"),
    [
        ("fast", 1, 1),
        ("fast", 3, 3),
        ("fast", 4, 3),
        ("ultimate", 2, 2),
        ("ultimate", 4, 4),
        ("ultimate", 5, 4),
    ],
)
def test_parallel_calls_stay_within_the_call_limit(
    profile_id, agent_calls, parallel_calls
):
    # The profile refuses a parallel limit above the call limit.
    settings = Settings(**{f"orchestrator_{profile_id}_max_agent_calls": agent_calls})
    resolver = OrchestratorProfileResolver(
        model_registry=FakeModelRegistry({"supervisor_model": _route()}),
        settings_obj=settings,
    )

    profile = resolver.resolve(profile_id)

    assert profile.max_agent_calls == agent_calls
    assert profile.max_parallel_calls == parallel_calls


def test_default_prompts_share_truth_and_resource_contracts():
    for prompt in (
        FAST_ORCHESTRATOR_SYSTEM_PROMPT,
        ULTIMATE_ORCHESTRATOR_SYSTEM_PROMPT,
    ):
        assert prompt.startswith(BASE_ORCHESTRATOR_SYSTEM_PROMPT)
        assert "A successful Tool call proves only that the call completed" in prompt
        assert "minimal verified scalar facts" in prompt
        assert "Never reproduce or reconstruct a bulk or structured Artifact" in prompt
        assert "Keep conflicting evidence unresolved" in prompt
        assert "do not add units, currency symbols" in prompt
        assert "if the user wrote 1.5M, write 1.5M, not $1.5M" in prompt
        assert "including retries" in prompt
        assert "Files that a platform record lists from earlier turns" in prompt
        assert "naming the Agent and the work you did in its place" in prompt
        assert "whether or not the user named that Agent" in prompt
        assert "A2A AND HYBRO RUNTIME REFERENCE" in prompt
        assert "interaction_id" in prompt
        assert "answer_kind" in prompt
        assert "request_user_input" in prompt
        assert "mutually exclusive answers" in prompt
        assert "free text belong in question instead" in prompt
        assert "highest revision as the authoritative current state" in prompt
        assert (
            "do not carry forward blockers, missing fields, or status values" in prompt
        )
        assert "same batch only when they are mutually independent" in prompt
        assert "must wait for and consume the latest successful result" in prompt
        assert "A numeric target being met is not evidence of acceptance" in prompt
        assert "obtain authoritative successful evidence" in prompt
        assert "If revision identity or ordering is ambiguous, do not guess" in prompt
        assert "evidence from the responsible authority" in prompt
        assert "proposed, reviewed, accepted, authorized, and executed" in prompt
        assert "verbatim copy" not in prompt

    assert "shortest sufficient path" in FAST_ORCHESTRATOR_SYSTEM_PROMPT
    assert "bounded review-and-revision cycle" in (ULTIMATE_ORCHESTRATOR_SYSTEM_PROMPT)


def test_missing_model_route_fails_with_clear_message():
    resolver = OrchestratorProfileResolver(
        model_registry=FakeModelRegistry(), settings_obj=Settings()
    )
    with pytest.raises(
        OrchestratorProfileResolutionError, match="No orchestrator model route"
    ):
        resolver.resolve("fast")


def test_missing_prompt_asset_fails():
    registry = FakeModelRegistry({"supervisor_model": _route()})
    settings = Settings(orchestrator_fast_prompt_id="missing_prompt")
    resolver = OrchestratorProfileResolver(
        model_registry=registry, settings_obj=settings
    )
    with pytest.raises(OrchestratorProfileResolutionError, match="prompt asset"):
        resolver.resolve("fast")


def test_route_without_any_tool_capability_is_rejected():
    registry = FakeModelRegistry(
        {
            "supervisor_model": _route(
                supports_native_tools=False,
                supports_provider_strict_schema=False,
                supports_local_structured_action=False,
            )
        }
    )
    resolver = OrchestratorProfileResolver(
        model_registry=registry, settings_obj=Settings()
    )
    with pytest.raises(UnsupportedProviderCapabilities):
        resolver.resolve("fast")


def test_prompt_digest_mismatch_is_rejected():
    registry = FakeModelRegistry({"supervisor_model": _route()})
    prompts = PromptAssetRegistry()
    prompts.register(
        "orchestrator_fast",
        FAST_ORCHESTRATOR_SYSTEM_PROMPT,
        content_digest="0" * 64,
    )
    resolver = OrchestratorProfileResolver(
        model_registry=registry, prompt_registry=prompts, settings_obj=Settings()
    )
    with pytest.raises(ValueError, match="digest"):
        resolver.resolve("fast")


def test_prompt_digest_match_resolves_and_freezes_digest():
    digest = sha256(FAST_ORCHESTRATOR_SYSTEM_PROMPT.encode()).hexdigest()
    prompts = PromptAssetRegistry()
    prompts.register(
        "orchestrator_fast",
        FAST_ORCHESTRATOR_SYSTEM_PROMPT,
        content_digest=digest,
    )
    resolver = OrchestratorProfileResolver(
        model_registry=FakeModelRegistry({"supervisor_model": _route()}),
        prompt_registry=prompts,
        settings_obj=Settings(),
    )

    fast = resolver.resolve("fast")
    assert fast.prompt.content_digest == digest


# -- both chat profiles at the start -------------------------------------------


def test_the_chat_profiles_are_fast_and_ultimate_only():
    profiles = resolve_chat_profiles(
        FakeModelRegistry({"supervisor_model": _route()}), Settings()
    )

    assert profiles("fast").profile_id == "fast"
    assert profiles("ultimate").profile_id == "ultimate"
    with pytest.raises(KeyError):
        profiles("passthrough")


def test_a_lookup_follows_the_live_provider():
    registry = FakeModelRegistry({"supervisor_model": _route()})
    profiles = resolve_chat_profiles(registry, Settings())
    before = profiles("fast")

    registry._routes["supervisor_model"] = _route(model_id="gpt-next")

    assert before.model.model_id == "gpt-6.1-terra"
    assert profiles("fast").model.model_id == "gpt-next"


@pytest.mark.parametrize("profile_id", ["fast", "ultimate"])
@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("model_route", "missing_route", "No orchestrator model route"),
        ("prompt_id", "missing_prompt", "prompt asset"),
    ],
)
def test_one_bad_profile_is_refused_when_both_are_resolved(
    profile_id, field, value, message
):
    registry = FakeModelRegistry({"supervisor_model": _route()})
    settings = Settings(**{f"orchestrator_{profile_id}_{field}": value})

    # container.py turns any ValueError into the composition error.
    with pytest.raises(OrchestratorProfileResolutionError, match=message):
        resolve_chat_profiles(registry, settings)


def test_a_route_with_no_tool_support_is_refused_as_a_value_error():
    registry = FakeModelRegistry(
        {
            "supervisor_model": _route(
                supports_native_tools=False,
                supports_provider_strict_schema=False,
                supports_local_structured_action=False,
            )
        }
    )

    with pytest.raises(ValueError):
        resolve_chat_profiles(registry, Settings())
