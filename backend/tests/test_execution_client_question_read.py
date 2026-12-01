"""The client read keeps questions in full and never exposes secrets."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from common.dto.hitl import (
    A2AInteractionSpec,
    HITLAnswerKind,
    HITLChoiceOption,
    HITLInteractionKind,
    HITLQuestionSpec,
)
from execution.orchestrator.models import (
    FrozenToolCatalogEntry,
    FrozenToolCatalogSnapshot,
    ToolBindingRef,
    ToolDefinition,
)
from execution.orchestrator_routing import DualRuntimeRouter
from tests.orchestrator_harness.a2a_in_memory import InMemoryHITLApplicationPort
from tests.orchestrator_harness.in_memory import InMemoryOrchestratorRunStore
from tests.test_orchestrator_client_question_action import (
    CALL_RECORD_ID,
    INTERACTION_ID,
    held_run,
)


async def _load_call(_id):
    return SimpleNamespace(
        tool_name="agent_travel",
        state="input_required",
        pending_interaction_id=INTERACTION_ID,
        interaction_revision=1,
    )


def _run():
    run = held_run()
    definition = ToolDefinition(
        name="agent_travel",
        label="Travel",
        description="Travel Agent",
        input_schema={"type": "object"},
        execution_mode="parallel",
        side_effect_level="external",
    )
    catalog = FrozenToolCatalogSnapshot(
        catalog_id="catalog-1",
        entries=[
            FrozenToolCatalogEntry(
                definition=definition,
                binding=ToolBindingRef(
                    binding_id="fake:agent_travel", binding_digest="digest"
                ),
                agent_display_name="Travel",
            )
        ],
        created_at=run.created_at,
    )
    return run.model_copy(
        update={
            "tool_catalog": catalog,
            "request": run.request.model_copy(
                update={"client_question_kinds": ["questionnaire"]}
            ),
        }
    )


async def _router(run, question: HITLQuestionSpec, *, secrets=("secret-token",)):
    hitl = InMemoryHITLApplicationPort()
    spec = A2AInteractionSpec(
        schema_version=1,
        interaction_id=INTERACTION_ID,
        questions=[question],
    )
    call = SimpleNamespace(
        run_id=run.run_id,
        call_record_id=CALL_RECORD_ID,
        invocation_id="call-1",
        conversation_id="room-1",
        room_epoch=1,
        binding_id="binding-1",
        agent_id="agent-1",
        a2a_task_id=None,
        a2a_context_id=None,
        state="input_required",
        pending_interaction_id=INTERACTION_ID,
        interaction_fingerprint="fp:inter",
    )
    await hitl.create_or_replay(
        call=call, interaction=spec, interaction_fingerprint="fp:inter"
    )
    store = InMemoryOrchestratorRunStore()
    store.runs[run.run_id] = run
    runtime = SimpleNamespace(
        run_store=store,
        hitl_port=hitl,
        observation_sink=SimpleNamespace(),
        public_secret_values=secrets,
        call_ledger=SimpleNamespace(load_by_record_id=_load_call),
    )
    return DualRuntimeRouter(runtime=runtime)


@pytest.mark.asyncio
async def test_the_client_read_sanitizes_secrets():
    run = _run()
    router = await _router(
        run,
        HITLQuestionSpec(
            question_id="q-1",
            interaction_kind=HITLInteractionKind.QUESTIONNAIRE,
            header="Secret header secret-token",
            prompt="Use secret-token to continue",
            answer_kind=HITLAnswerKind.TEXT,
        ),
    )

    [question] = await router.get_client_questions("room-1", [run.run_id])

    assert "secret-token" not in question.items[0].text
    assert "[REDACTED]" in question.items[0].text
    assert question.items[0].label is not None
    assert "secret-token" not in question.items[0].label


@pytest.mark.asyncio
async def test_a_prompt_over_4000_characters_is_read_in_full():
    run = _run()
    prompt = "x" * 5_000
    router = await _router(
        run,
        HITLQuestionSpec(
            question_id="q-1",
            interaction_kind=HITLInteractionKind.QUESTIONNAIRE,
            prompt=prompt,
            answer_kind=HITLAnswerKind.TEXT,
        ),
    )

    [question] = await router.get_client_questions("room-1", [run.run_id])

    assert question.items[0].text == prompt


@pytest.mark.asyncio
async def test_more_than_20_choices_keep_their_labels_and_descriptions():
    run = _run()
    values = [f"choice-{index}" for index in range(25)]
    options = [
        HITLChoiceOption(
            value=value, label=f"Label {value}", description=f"About {value}"
        )
        for value in values
    ]
    router = await _router(
        run,
        HITLQuestionSpec(
            question_id="q-1",
            interaction_kind=HITLInteractionKind.QUESTIONNAIRE,
            prompt="Pick many",
            answer_kind=HITLAnswerKind.SINGLE_CHOICE,
            choices=values,
            choice_options=options,
        ),
    )

    [question] = await router.get_client_questions("room-1", [run.run_id])

    item = question.items[0]
    assert item.choices == values
    assert item.choice_options is not None
    assert item.choice_options[-1].label == "Label choice-24"
    assert item.choice_options[-1].description == "About choice-24"
