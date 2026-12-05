"""Stored and live provider credentials in the public-text redaction list (#306)."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import SecretStr

from approval.factory import create_hitl_service
from common.config.loader import Settings
from common.config.runtime_config import (
    ApiKeyCredential,
    RuntimeConfig,
    RuntimeModels,
    RuntimeProvider,
)
from common.config.runtime_store import RuntimeConfigStore
from common.dto.delivery import DeliveryEmitStatus
from common.dto.hitl import A2AInteractionSpec
from execution.model_loop.context import ContextCompiler
from execution.orchestrator.a2a_runtime.interaction_outcome import (
    emit_hitl_request_events,
)
from execution.orchestrator.a2a_runtime.models import NormalizedA2AObservation
from execution.orchestrator.budget import BudgetPolicy
from execution.orchestrator.kernel import OrchestratorKernel
from execution.orchestrator.models import AssistantMessage, ModelStreamEvent
from execution.orchestrator.public_text import (
    REDACTION,
    PublicTextSanitizer,
    sanitize_public_text,
)
from llm_gateway.gateway import LLMGatewayImpl
from llm_gateway.model_registry import ModelRouteInfo
from llm_gateway.provider_runtime import ProviderRuntime
from models.hitl import HITLEventType, HITLPromptType, HITLRequest
from orchestrator_composition import (
    create_orchestrator_runtime,
    public_secret_values_getter,
)
from tests._orchestrator_a2a_helpers import ledger_record
from tests._orchestrator_helpers import (
    FixedClock,
    FixedIDs,
    NeverCancelled,
    ScriptedModelRuntime,
    make_run,
)
from tests.fakes.llm_runtime import oauth_config, oauth_credential
from tests.orchestrator_harness.a2a_in_memory import InMemoryRoomEpochStore
from tests.orchestrator_harness.fake_tools import (
    RecordingFakeToolRuntime,
    StaticFakeToolCatalog,
)
from tests.orchestrator_harness.in_memory import (
    InMemoryOrchestratorRunStore,
    InMemoryProjectionDriver,
)
from tests.test_agent_error_fields import _failed_task, _kwargs
from tests.test_orchestration_hitl_contract import _persistence_mock


def _save_api_key(store: RuntimeConfigStore, provider: str, key: str) -> None:
    models = {"openai": "gpt-4o-mini", "deepseek": "deepseek-v4-flash"}
    store.save(
        RuntimeConfig(
            provider=RuntimeProvider(id=provider, auth="api_key"),
            models=RuntimeModels(text=models[provider]),
        ),
        ApiKeyCredential(provider=provider, api_key=SecretStr(key)),
        {},
    )


def _route_info() -> ModelRouteInfo:
    return ModelRouteInfo(
        logical_name="orchestrator_fast",
        provider="openai",
        model_id="gpt-test",
        api="chat_completions",
        supports_native_tools=True,
        supports_provider_strict_schema=True,
        supports_local_structured_action=False,
        context_window=8192,
        max_output_tokens=1024,
        default_temperature=0.0,
        timeout_seconds=60.0,
        max_provider_retries=2,
        supported_thinking_levels=[],
    )


def _compose_runtime_with_store(
    provider_runtime: ProviderRuntime,
    *,
    settings_obj: Settings | None = None,
):
    settings = settings_obj or Settings()
    model_registry = MagicMock()
    model_registry.get_route_configuration.return_value = _route_info()
    gateway = LLMGatewayImpl(
        model_registry=model_registry,
        settings_obj=settings,
        provider_runtime=provider_runtime,
    )
    mongo = MagicMock()
    mongo.collection.return_value = MagicMock()
    return create_orchestrator_runtime(
        mongo=mongo,
        settings_obj=settings,
        llm_gateway=gateway,
        model_registry=model_registry,
        agent_registry=MagicMock(),
        exclusion_reader=MagicMock(),
        room_ownership_reader=MagicMock(),
        epoch_store=InMemoryRoomEpochStore(),
        room_files=MagicMock(),
        message_writer=MagicMock(),
    )


def test_stored_provider_key_is_redacted_by_composed_runtime_secret_values(
    tmp_path, caplog
):
    home = tmp_path / "hybro"
    store = RuntimeConfigStore(home)
    stored_key = "fixture-stored-only-provider-secret-0001"
    _save_api_key(store, "openai", stored_key)

    settings = Settings()
    assert settings.openai_api_key == ""

    caplog.set_level(logging.DEBUG)
    provider_runtime = ProviderRuntime(store)
    runtime = _compose_runtime_with_store(provider_runtime, settings_obj=settings)

    assert stored_key in runtime.public_secret_values
    assert repr(runtime.public_secret_values) == "<_LiveSecretValues>"
    assert (
        sanitize_public_text(
            f"Upstream echoed {stored_key} in reply.",
            secret_values=runtime.public_secret_values,
        )
        == f"Upstream echoed {REDACTION} in reply."
    )
    assert all(stored_key not in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_live_and_replaced_provider_keys_are_redacted_in_streamed_replies(
    tmp_path,
):
    home = tmp_path / "hybro"
    store = RuntimeConfigStore(home)
    now = [100.0]
    provider_runtime = ProviderRuntime(store, clock=lambda: now[0])
    live_secrets = public_secret_values_getter(
        Settings(), provider_secret_values=provider_runtime.secret_values
    )

    first_key = "fixture-live-first-provider-key-1111"
    second_key = "fixture-live-second-provider-key-2222"
    raw_reply = f"Old={first_key} and New={second_key} done."
    stream_events = [
        ModelStreamEvent(kind="attempt_started", attempt=1),
        ModelStreamEvent(kind="text_delta", attempt=1, delta=raw_reply[:14]),
        ModelStreamEvent(kind="text_delta", attempt=1, delta=raw_reply[14:42]),
        ModelStreamEvent(kind="text_delta", attempt=1, delta=raw_reply[42:]),
        ModelStreamEvent(kind="finish", attempt=1, finish_reason="stop"),
    ]

    # Build the kernel while no provider key is configured yet, then save and
    # rotate keys in Settings to verify the kernel's stream sanitizer follows.
    run = make_run(max_model_turns=1)
    run_store = InMemoryOrchestratorRunStore()
    await run_store.create(run, command_id="create-stream")
    kernel = OrchestratorKernel(
        run_store=run_store,
        model_runtime=ScriptedModelRuntime([stream_events]),
        tool_runtime=RecordingFakeToolRuntime(),
        tool_catalog=StaticFakeToolCatalog(),
        context_compiler=ContextCompiler(),
        budget_policy=BudgetPolicy(),
        projection_driver=InMemoryProjectionDriver(run_store),
        clock=FixedClock(),
        id_factory=FixedIDs(),
        public_secret_values=live_secrets,
    )

    _save_api_key(store, "openai", first_key)
    await provider_runtime.reload()

    now[0] = 120.0
    _save_api_key(store, "deepseek", second_key)
    await provider_runtime.reload()

    settled = await kernel.run(run.run_id, signal=NeverCancelled())
    assert settled.outcome == "final_answer"
    assistant_msgs = [
        item for item in settled.run.transcript if isinstance(item, AssistantMessage)
    ]
    assert len(assistant_msgs) == 1
    final_text = assistant_msgs[0].content[0].text
    assert first_key not in final_text
    assert second_key not in final_text
    assert final_text == f"Old={REDACTION} and New={REDACTION} done."

    # Verify a mid-stream rotation inside PublicTextSanitizer directly.
    sanitizer = PublicTextSanitizer(secret_values=live_secrets)
    third_key = "fixture-live-midstream-rotated-key-3333"
    _save_api_key(store, "openai", third_key)
    await provider_runtime.reload()
    sanitizer.feed(f"Mid={third_key[:10]}")
    sanitizer.feed(f"{third_key[10:]}!")
    assert sanitizer.finish() == f"Mid={REDACTION}!"


@pytest.mark.asyncio
async def test_live_and_replaced_provider_keys_are_redacted_in_questions_and_choices(
    tmp_path,
):
    home = tmp_path / "hybro"
    store = RuntimeConfigStore(home)
    initial_key = "fixture-question-initial-key-4444"
    _save_api_key(store, "openai", initial_key)
    provider_runtime = ProviderRuntime(store)
    live_secrets = public_secret_values_getter(
        Settings(), provider_secret_values=provider_runtime.secret_values
    )

    # 1. Supervisor / rule HITL service built at boot, then key rotated live.
    emitted_events: list[object] = []

    class _Delivery:
        async def emit(self, event) -> None:
            emitted_events.append(event)

    hitl_service = create_hitl_service(
        persistence=_persistence_mock(),
        delivery=_Delivery(),
        canonical_run_state_reader=AsyncMock(return_value="waiting_user"),
        public_secret_values=live_secrets,
        public_text_sanitizer=sanitize_public_text,
    )

    rotated_key = "fixture-question-rotated-key-5555"
    _save_api_key(store, "openai", rotated_key)
    await provider_runtime.reload()

    hitl_req = HITLRequest(
        schema_version=3,
        request_id="hitl-req-1",
        interaction_id="int-q-1",
        question_index=0,
        question_count=1,
        conversation_id="conv-q",
        user_message_id="msg-q",
        application_route="supervisor_run",
        public_source="supervisor",
        evidence_origin="supervisor",
        prompt=f"Approve key {rotated_key} replacing {initial_key}?",
        prompt_type=HITLPromptType.SINGLE_CHOICE,
        choices=[f"Use {rotated_key}", f"Keep {initial_key}"],
        agent_name=f"Agent-{rotated_key}",
        orchestration_run_id="run-q-1",
        client_request_id="client-req-1",
    )
    await hitl_service._emit_hitl_event(
        "conv-q", HITLEventType.INPUT_REQUESTED, hitl_req
    )

    assert len(emitted_events) == 1
    hitl_event = emitted_events[0]
    assert hitl_event.prompt == f"Approve key {REDACTION} replacing {REDACTION}?"
    assert hitl_event.choices == [f"Use {REDACTION}", f"Keep {REDACTION}"]
    assert hitl_event.agent_label == f"Agent-{REDACTION}"

    # 2. A2A agent input-required question path via composed OrchestratorRuntime.
    composed = _compose_runtime_with_store(provider_runtime)
    later_key = "fixture-question-later-agent-key-6666"
    _save_api_key(store, "deepseek", later_key)
    await provider_runtime.reload()

    record = ledger_record()
    delivered_a2a: list[object] = []

    class _A2ADelivery:
        async def emit(self, event) -> None:
            delivered_a2a.append(event)

        async def emit_checked(self, event):
            delivered_a2a.append(event)
            return DeliveryEmitStatus.DELIVERED

        async def emit_checked_identified(self, event, **kwargs):
            del kwargs
            delivered_a2a.append(event)
            return DeliveryEmitStatus.DELIVERED, "evt-1"

    spec = A2AInteractionSpec.model_validate(
        {
            "schema_version": 1,
            "interaction_id": "interaction-a2a-1",
            "questions": [
                {
                    "question_id": "q1",
                    "interaction_kind": "questionnaire",
                    "prompt": f"Pick {later_key} or {rotated_key}",
                    "answer_kind": "single_choice",
                    "choices": [f"Option {later_key}", f"Option {initial_key}"],
                }
            ],
        }
    )
    run_stub = SimpleNamespace(
        run_id=record.run_id,
        conversation_id=record.conversation_id,
        request=SimpleNamespace(user_message_id="msg-a2a"),
        client_request_id="req-a2a",
        transcript=[],
        tool_batches=[
            SimpleNamespace(
                entries=[
                    SimpleNamespace(
                        call_id=record.invocation_id,
                        opaque_public_call_id="pub-call-1",
                    )
                ]
            )
        ],
        tool_catalog=SimpleNamespace(
            entries=[
                SimpleNamespace(
                    definition=SimpleNamespace(
                        name=record.tool_name, label=f"Agent {later_key}"
                    ),
                    agent_display_name=f"Agent {later_key}",
                )
            ]
        ),
    )
    run_store = MagicMock()
    run_store.load = AsyncMock(return_value=run_stub)
    await emit_hitl_request_events(
        record=record,
        interaction=spec,
        interaction_id="interaction-a2a-1",
        hitl_delivery=_A2ADelivery(),
        run_store=run_store,
        canonical_control=AsyncMock(),
        public_secret_values=composed.tool_runtime.public_secret_values,
    )
    assert len(delivered_a2a) == 1
    ev = delivered_a2a[0]
    assert ev.prompt == f"Pick {REDACTION} or {REDACTION}"
    assert ev.choices == [f"Option {REDACTION}", f"Option {REDACTION}"]
    assert ev.agent_label == f"Agent {REDACTION}"


@pytest.mark.asyncio
async def test_live_and_replaced_provider_keys_are_redacted_in_agent_error_messages(
    tmp_path,
):
    home = tmp_path / "hybro"
    store = RuntimeConfigStore(home)
    provider_runtime = ProviderRuntime(store)
    composed = _compose_runtime_with_store(provider_runtime)

    agent_error_text = composed.dispatch.client._agent_error_text

    startup_key = "fixture-error-added-after-boot-7777"
    _save_api_key(store, "openai", startup_key)
    await provider_runtime.reload()

    rotated_key = "fixture-error-rotated-second-8888"
    _save_api_key(store, "openai", rotated_key)
    await provider_runtime.reload()

    kwargs = _kwargs(
        _failed_task(
            "upstream_auth_failed",
            f"Provider rejected {rotated_key} (previous {startup_key})",
        ),
        agent_error_text=agent_error_text,
    )
    observation = NormalizedA2AObservation(**kwargs)
    assert (
        observation.agent_error_message
        == f"Provider rejected {REDACTION} (previous {REDACTION})"
    )


@pytest.mark.asyncio
async def test_oauth_provider_tokens_and_retired_ttl_expiry(tmp_path):
    home = tmp_path / "hybro"
    store = RuntimeConfigStore(home)
    now = [1_000.0]
    cred_1 = oauth_credential(account="acct_one", refresh="refresh-alpha-1111")
    store.save(oauth_config(), cred_1, {})

    provider_runtime = ProviderRuntime(store, clock=lambda: now[0])
    access_1 = cred_1.access_token.get_secret_value()
    refresh_1 = cred_1.refresh_token.get_secret_value()
    assert access_1 in provider_runtime.secret_values()
    assert refresh_1 in provider_runtime.secret_values()

    now[0] = 1_010.0
    cred_2 = oauth_credential(account="acct_two", refresh="refresh-bravo-2222")
    provider_runtime.record_credential(cred_2)
    access_2 = cred_2.access_token.get_secret_value()
    refresh_2 = cred_2.refresh_token.get_secret_value()
    assert access_2 in provider_runtime.secret_values()
    assert refresh_2 in provider_runtime.secret_values()
    assert access_1 in provider_runtime.secret_values()
    assert refresh_1 in provider_runtime.secret_values()

    # After the 1-hour retention window, retired tokens age out while active remain.
    now[0] = 1_010.0 + 3_601.0
    assert access_2 in provider_runtime.secret_values()
    assert refresh_2 in provider_runtime.secret_values()
    assert access_1 not in provider_runtime.secret_values()
    assert refresh_1 not in provider_runtime.secret_values()
