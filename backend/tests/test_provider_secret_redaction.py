"""Stored and live provider credentials in the public-text redaction list (#306)."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import SecretStr

from approval.factory import create_hitl_service
from common.config.loader import Settings
from common.config.runtime_config import (
    ApiKeyCredential,
    OAuthCredential,
    RuntimeConfig,
    RuntimeModels,
    RuntimeProvider,
)
from common.config.runtime_store import RuntimeConfigStore
from common.dto.delivery import DeliveryEmitStatus
from common.dto.hitl import (
    A2AInteractionSpec,
    HITLAnswerKind,
    HITLInteractionKind,
    HITLQuestionSpec,
)
from execution.model_loop import model_loop_for
from execution.model_loop.context import ContextCompiler
from execution.orchestrator.a2a_runtime.interaction_outcome import (
    emit_hitl_request_events,
)
from execution.orchestrator.a2a_runtime.models import NormalizedA2AObservation
from execution.orchestrator.budget import BudgetPolicy
from execution.orchestrator.kernel import OrchestratorKernel
from execution.orchestrator.lifecycle import SessionEvent
from execution.orchestrator.models import (
    AssistantMessage,
    FrozenToolCatalogEntry,
    FrozenToolCatalogSnapshot,
    ModelStreamEvent,
    ToolBindingRef,
    ToolDefinition,
)
from execution.orchestrator.public_projection import PublicProjectionTranslator
from execution.orchestrator.public_summaries import PublicSummaryRegistry
from execution.orchestrator.public_text import (
    REDACTION,
    PublicTextSanitizer,
    sanitize_public_text,
)
from execution.orchestrator_routing import DualRuntimeRouter
from llm_gateway.gateway import LLMGatewayImpl
from llm_gateway.model_registry import ModelRouteInfo
from llm_gateway.provider_runtime import ProviderRuntime
from models.hitl import HITLEventType, HITLPromptType, HITLRequest
from orchestrator_composition import (
    agent_error_text_policy,
    create_orchestrator_runtime,
    public_secret_values_getter,
)
from tests._orchestrator_a2a_helpers import ledger_record
from tests._orchestrator_helpers import (
    NOW,
    FixedClock,
    FixedIDs,
    NeverCancelled,
    ScriptedModelRuntime,
    final_events,
    make_kernel,
    make_run,
)
from tests.fakes.llm_runtime import oauth_config
from tests.orchestrator_harness.a2a_in_memory import (
    InMemoryHITLApplicationPort,
    InMemoryRoomEpochStore,
)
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
from tests.test_orchestrator_client_question_action import (
    CALL_RECORD_ID,
    INTERACTION_ID,
    held_run,
)
from tests.test_orchestrator_passthrough import (
    AGENT,
    _final_text,
    answer,
    make_passthrough_kernel,
)


def _save_api_key(store: RuntimeConfigStore, provider: str, key: str) -> None:
    models = {"openai": "gpt-6-luna", "deepseek": "deepseek-flash"}
    store.save(
        RuntimeConfig(
            provider=RuntimeProvider(id=provider, auth="api_key"),
            models=RuntimeModels(text=models[provider]),
        ),
        ApiKeyCredential(provider=provider, api_key=SecretStr(key)),
        {},
    )


def _oauth_token_pair(
    account: str,
    *,
    tag: str,
    expires_at: float | None = None,
) -> OAuthCredential:
    payload = (
        base64.urlsafe_b64encode(
            json.dumps(
                {"https://api.openai.com/auth": {"chatgpt_account_id": account}}
            ).encode()
        )
        .decode()
        .rstrip("=")
    )
    return OAuthCredential(
        access_token=SecretStr(f"fixture-{tag}.{payload}.sig-{tag}"),
        refresh_token=SecretStr(f"fixture-refresh-{tag}"),
        account_id=account,
        expires_at=float(expires_at if expires_at is not None else time.time() + 3600),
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

    run = make_run(max_model_turns=1)
    run_store = InMemoryOrchestratorRunStore()
    await run_store.create(run, command_id="create-stream")
    kernel = OrchestratorKernel(
        model_loop=model_loop_for,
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

    # Verify setter reassignment on OrchestratorKernel is picked up by ModelLoop.
    reassigned = "fixture-kernel-setter-reassigned-9999"
    kernel2, store2, _, _ = await make_kernel([final_events(f"Leak {reassigned}")])
    kernel2.public_secret_values = (s for s in [reassigned])
    assert kernel2.public_secret_values == (reassigned,)
    res2 = await kernel2.run(next(iter(store2.runs)), signal=NeverCancelled())
    msg2 = next(
        item for item in res2.run.transcript if isinstance(item, AssistantMessage)
    )
    assert msg2.content[0].text == f"Leak {REDACTION}"

    # Verify a mid-stream rotation inside PublicTextSanitizer directly.
    sanitizer = PublicTextSanitizer(secret_values=live_secrets)
    third_key = "fixture-live-midstream-rotated-key-3333"
    _save_api_key(store, "openai", third_key)
    await provider_runtime.reload()
    sanitizer.feed(f"Mid={third_key[:10]}")
    sanitizer.feed(f"{third_key[10:]}!")
    assert sanitizer.finish() == f"Mid={REDACTION}!"


async def test_live_and_replaced_provider_keys_are_redacted_in_a_steps_answer(
    tmp_path,
):
    store = RuntimeConfigStore(tmp_path / "hybro")
    now = [100.0]
    provider_runtime = ProviderRuntime(store, clock=lambda: now[0])
    kernel, _, _, agent, history, run_id = await make_passthrough_kernel()
    kernel.public_secret_values = public_secret_values_getter(
        Settings(), provider_secret_values=provider_runtime.secret_values
    )
    first_key = "fixture-step-first-provider-key-1111"
    second_key = "fixture-step-second-provider-key-2222"
    agent.answers[AGENT] = [answer(f"Old={first_key} and New={second_key} done.")]

    # Both keys are saved after the kernel was built.
    _save_api_key(store, "openai", first_key)
    await provider_runtime.reload()
    now[0] = 120.0
    _save_api_key(store, "deepseek", second_key)
    await provider_runtime.reload()
    result = await kernel.run(
        run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )

    assert result.outcome == "final_answer"
    expected = f"Old={REDACTION} and New={REDACTION} done."
    assert _final_text(result.run) == expected
    room = json.dumps(history.records, default=str)
    assert expected in room
    assert first_key not in room
    assert second_key not in room


async def test_the_kernel_takes_a_one_use_secret_source():
    kernel, _, _, agent, _, run_id = await make_passthrough_kernel()
    secret = "fixture-kernel-setter-reassigned-9999"
    kernel.public_secret_values = (value for value in [secret])
    agent.answers[AGENT] = [answer(f"Leak {secret}")]

    # The first read must not use the source up.
    assert kernel.public_secret_values == (secret,)
    result = await kernel.run(run_id, signal=NeverCancelled())

    assert _final_text(result.run) == f"Leak {REDACTION}"


async def test_a_key_saved_after_the_sanitizer_was_built_is_redacted(tmp_path):
    store = RuntimeConfigStore(tmp_path / "hybro")
    provider_runtime = ProviderRuntime(store)
    sanitizer = PublicTextSanitizer(
        secret_values=public_secret_values_getter(
            Settings(), provider_secret_values=provider_runtime.secret_values
        )
    )
    key = "fixture-live-midstream-rotated-key-3333"
    _save_api_key(store, "openai", key)
    await provider_runtime.reload()

    sanitizer.feed(f"Mid={key[:10]}")
    sanitizer.feed(f"{key[10:]}!")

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

    emitted_events: list[object] = []

    class _Delivery:
        async def emit(self, event) -> None:
            emitted_events.append(event)

    # Wrap live_secrets in a generator-yielding callable with non-str noise to
    # verify HITLService materializes and filters values across prompt, choices,
    # and agent_label without exhausting a single-use iterator.
    hitl_service = create_hitl_service(
        persistence=_persistence_mock(),
        delivery=_Delivery(),
        canonical_run_state_reader=AsyncMock(return_value="waiting_user"),
        public_secret_values=lambda: (item for item in ["", None, 123, *live_secrets]),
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

    # Single-use generator source passed to agent_error_text_policy stays active
    # across repeated invocations.
    gen_secret = "fixture-generator-error-secret-9090"
    policy = agent_error_text_policy(s for s in [gen_secret])
    assert policy(f"First {gen_secret}") == f"First {REDACTION}"
    assert policy(f"Second {gen_secret}") == f"Second {REDACTION}"


@pytest.mark.asyncio
async def test_live_rotation_in_public_projection_and_summary_registry(tmp_path):
    home = tmp_path / "hybro"
    store = RuntimeConfigStore(home)
    key_1 = "fixture-projection-initial-key-1010"
    _save_api_key(store, "openai", key_1)
    provider_runtime = ProviderRuntime(store)
    live_secrets = public_secret_values_getter(
        Settings(), provider_secret_values=provider_runtime.secret_values
    )

    registry = PublicSummaryRegistry(secret_values=live_secrets)
    translator = PublicProjectionTranslator(
        summary_registry=registry, secret_values=live_secrets
    )

    definition = ToolDefinition(
        name="agent_helper",
        label="Helper",
        description="Helper Agent",
        input_schema={
            "type": "object",
            "properties": {"task": {"type": "string"}},
        },
        execution_mode="parallel",
        side_effect_level="external",
    )
    catalog = FrozenToolCatalogSnapshot(
        catalog_id="cat-proj-1",
        entries=[
            FrozenToolCatalogEntry(
                definition=definition,
                binding=ToolBindingRef(
                    binding_id="bind:agent_helper", binding_digest="dig"
                ),
                agent_display_name="Helper",
            )
        ],
        created_at=NOW,
    )
    registry.register_catalog(catalog)

    key_2 = "fixture-projection-rotated-key-2020"
    _save_api_key(store, "deepseek", key_2)
    await provider_runtime.reload()

    assert registry.input_summary(
        "agent_helper",
        {"task": f"Run with {key_2} and {key_1}"},
        catalog=catalog,
    ) == {"task": f"Run with {REDACTION} and {REDACTION}"}
    assert (
        registry.result_summary(
            "agent_helper",
            f"Output {key_2} after {key_1}",
            catalog=catalog,
        )
        == f"Output {REDACTION} after {REDACTION}"
    )

    def _session_event(
        sequence: int, event_type: str, payload: dict[str, object]
    ) -> SessionEvent:
        return SessionEvent(
            session_id="sess-proj",
            run_id="run-proj",
            causation_id=f"cause-{sequence}",
            sequence=sequence,
            event_type=event_type,  # type: ignore[arg-type]
            timestamp=NOW,
            conversation_id="conv-proj",
            user_message_id="msg-proj",
            client_request_id="req-proj",
            payload=payload,
        )

    start_ev = translator.translate(
        _session_event(
            1,
            "tool_execution_started",
            {
                "internal_turn_id": "turn-1",
                "public_call_id": "call-1",
                "tool_name": "agent_helper",
                "arguments": {"task": f"Task {key_2} / {key_1}"},
            },
        ),
        catalog=catalog,
    )
    assert start_ev is not None
    assert start_ev.payload["input"] == {"task": f"Task {REDACTION} / {REDACTION}"}
    assert start_ev.payload["request_summary"] == f"Task {REDACTION} / {REDACTION}"

    end_ev = translator.translate(
        _session_event(
            2,
            "tool_execution_completed",
            {
                "internal_turn_id": "turn-1",
                "public_call_id": "call-1",
                "tool_name": "agent_helper",
                "result_status": "failed",
                "result_error_code": "agent_failed",
                "result_error_message": f"Failed using {key_2} ({key_1})",
            },
        ),
        catalog=catalog,
    )
    assert end_ev is not None
    assert end_ev.payload["error_message"] == f"Failed using {REDACTION} ({REDACTION})"

    decision_ev = translator.translate(
        _session_event(
            3,
            "model_decision",
            {
                "internal_turn_id": "turn-1",
                "decision": "delegate",
                "agent_label": f"Agent-{key_2}",
                "question_summary": f"Summary {key_2} {key_1}",
                "reason": f"Reason {key_2}",
            },
        ),
        catalog=catalog,
    )
    assert decision_ev is not None
    assert decision_ev.payload["agent_label"] == f"Agent-{REDACTION}"
    assert decision_ev.payload["question_summary"] == f"Summary {REDACTION} {REDACTION}"
    assert decision_ev.payload["reason"] == f"Reason {REDACTION}"


@pytest.mark.asyncio
async def test_live_rotation_in_router_client_questions_and_pending_hitl(tmp_path):
    home = tmp_path / "hybro"
    store = RuntimeConfigStore(home)
    key_1 = "fixture-router-initial-key-3030"
    _save_api_key(store, "openai", key_1)
    provider_runtime = ProviderRuntime(store)
    composed = _compose_runtime_with_store(provider_runtime)

    key_2 = "fixture-router-rotated-key-4040"
    _save_api_key(store, "deepseek", key_2)
    await provider_runtime.reload()

    base_run = held_run()
    definition = ToolDefinition(
        name="agent_travel",
        label=f"Travel-{key_2}",
        description="Travel Agent",
        input_schema={"type": "object"},
        execution_mode="parallel",
        side_effect_level="external",
    )
    catalog = FrozenToolCatalogSnapshot(
        catalog_id="cat-router-1",
        entries=[
            FrozenToolCatalogEntry(
                definition=definition,
                binding=ToolBindingRef(
                    binding_id="fake:agent_travel", binding_digest="dig"
                ),
                agent_display_name=f"Travel-{key_2}",
            )
        ],
        created_at=base_run.created_at,
    )
    first_batch = base_run.tool_batches[0]
    first_entry = first_batch.entries[0].model_copy(
        update={"opaque_public_call_id": "pub-call-router-1"}
    )
    patched_batches = [
        first_batch.model_copy(update={"entries": [first_entry]}),
        *base_run.tool_batches[1:],
    ]
    run = base_run.model_copy(
        update={
            "tool_catalog": catalog,
            "tool_batches": patched_batches,
            "request": base_run.request.model_copy(
                update={"client_question_kinds": ["questionnaire"]}
            ),
        }
    )

    hitl = InMemoryHITLApplicationPort()
    question_spec = HITLQuestionSpec(
        question_id="q-router-1",
        interaction_kind=HITLInteractionKind.QUESTIONNAIRE,
        header=f"Header {key_2}",
        prompt=f"Continue with {key_2} (was {key_1})?",
        answer_kind=HITLAnswerKind.SINGLE_CHOICE,
        choices=[f"Choice {key_2}", f"Choice {key_1}"],
    )
    spec = A2AInteractionSpec(
        schema_version=1,
        interaction_id=INTERACTION_ID,
        questions=[question_spec],
    )
    call_row = SimpleNamespace(
        run_id=run.run_id,
        call_record_id=CALL_RECORD_ID,
        invocation_id="call-1",
        tool_name="agent_travel",
        conversation_id="room-1",
        room_epoch=1,
        binding_id="binding-1",
        agent_id="agent-1",
        a2a_task_id=None,
        a2a_context_id=None,
        state="input_required",
        pending_interaction_id=INTERACTION_ID,
        interaction_revision=1,
        # The Run entry's fingerprint (``held_run``), so the round gate holds.
        interaction_fingerprint=f"fp:{INTERACTION_ID}",
        client_replies=[],
    )
    await hitl.create_or_replay(
        call=call_row,
        interaction=spec,
        interaction_fingerprint=call_row.interaction_fingerprint,
    )
    await hitl.publish(INTERACTION_ID, call_record_id=CALL_RECORD_ID)

    run_store = InMemoryOrchestratorRunStore()
    run_store.runs[run.run_id] = run
    router = DualRuntimeRouter(
        runtime=SimpleNamespace(
            run_store=run_store,
            hitl_port=hitl,
            observation_sink=SimpleNamespace(),
            public_secret_values=composed.public_secret_values,
            call_ledger=SimpleNamespace(
                load_by_record_id=AsyncMock(return_value=call_row)
            ),
        )
    )

    [client_q] = await router.get_client_questions("room-1", [run.run_id])
    assert client_q.agent_label == f"Travel-{REDACTION}"
    assert client_q.items[0].label == f"Header {REDACTION}"
    assert client_q.items[0].text == f"Continue with {REDACTION} (was {REDACTION})?"

    # Clear client_question_kinds on a published owner-visible run to exercise
    # get_pending_hitl through the same live public_secret_values view.
    owner_run = run.model_copy(
        update={"request": run.request.model_copy(update={"client_question_kinds": []})}
    )
    run_store.runs[run.run_id] = owner_run
    [pending_q] = await router.get_pending_hitl("room-1")
    assert pending_q.agent_name == f"Travel-{REDACTION}"
    assert pending_q.prompt == f"Continue with {REDACTION} (was {REDACTION})?"
    assert pending_q.choices == [f"Choice {REDACTION}", f"Choice {REDACTION}"]


@pytest.mark.asyncio
async def test_gateway_oauth_resolve_promotes_current_pair_and_guards_stale_pair_race(
    tmp_path, monkeypatch
):
    home = tmp_path / "hybro"
    store = RuntimeConfigStore(home)
    now = [1_000.0]

    # 1. Normal live OAuth refresh while `runtime.current is pair`: refreshed
    # tokens become active and survive past the 1-hour retired TTL.
    cred_1 = _oauth_token_pair(
        "acct_live", tag="initial1111", expires_at=time.time() + 60
    )
    store.save(oauth_config(), cred_1, {})
    provider_runtime = ProviderRuntime(store, clock=lambda: now[0])
    gateway = LLMGatewayImpl(settings_obj=Settings(), provider_runtime=provider_runtime)

    cred_2 = _oauth_token_pair(
        "acct_live", tag="refreshed2222", expires_at=time.time() + 3600
    )
    monkeypatch.setattr(
        "llm_gateway.openai_oauth.refresh", AsyncMock(return_value=cred_2)
    )

    pair_1 = provider_runtime.current
    resolve_1 = gateway._adapters(pair_1).text._resolve
    assert resolve_1 is not None
    returned = await resolve_1()
    assert returned == cred_2

    access_1 = cred_1.access_token.get_secret_value()
    access_2 = cred_2.access_token.get_secret_value()
    assert access_1 in gateway.provider_secret_values()
    assert access_2 in gateway.provider_secret_values()

    now[0] = 1_000.0 + 3_601.0
    assert access_2 in gateway.provider_secret_values()
    assert access_1 not in gateway.provider_secret_values()

    # 2. Race: an in-flight OAuth call's `resolve_oauth` finishes AFTER Settings
    # switched the active provider to `new_api_key` and ran `reload()`. The new
    # active API key must NOT be demoted to `_retired_secrets` (so it remains
    # redacted past 1 hour), while stale OAuth tokens enter `_retired_secrets`.
    entered = asyncio.Event()
    release = asyncio.Event()
    cred_stale = _oauth_token_pair(
        "acct_live", tag="stale3333", expires_at=time.time() + 3600
    )

    async def slow_resolve_oauth(expected, account, environment, refresh):
        del expected, account, environment, refresh
        entered.set()
        await release.wait()
        return cred_stale

    pair_2 = await provider_runtime.reload()
    resolve_2 = gateway._adapters(pair_2).text._resolve
    assert resolve_2 is not None
    monkeypatch.setattr(store, "resolve_oauth", slow_resolve_oauth)

    inflight = asyncio.create_task(resolve_2())
    await entered.wait()

    now[0] = 5_000.0
    new_api_key = "fixture-active-api-key-after-oauth-swap-7777"
    _save_api_key(store, "openai", new_api_key)
    await provider_runtime.reload()
    assert provider_runtime.current is not pair_2

    now[0] = 5_010.0
    release.set()
    await inflight

    stale_access = cred_stale.access_token.get_secret_value()
    stale_refresh = cred_stale.refresh_token.get_secret_value()
    assert new_api_key in gateway.provider_secret_values()
    assert stale_access in gateway.provider_secret_values()
    assert stale_refresh in gateway.provider_secret_values()

    # Advance past the 1-hour retired window: `new_api_key` is still active and
    # MUST still be redacted, while the stale OAuth tokens age out cleanly.
    now[0] = 5_010.0 + 3_601.0
    assert new_api_key in gateway.provider_secret_values()
    assert stale_access not in gateway.provider_secret_values()
    assert stale_refresh not in gateway.provider_secret_values()
