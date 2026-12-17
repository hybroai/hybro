"""Composition-root tests: the dark-launch graph binds and degrades safely."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from orchestrator_composition import (
    OrchestratorCompositionError,
    create_orchestrator_runtime,
    validate_orchestrator_runtime,
)
from tests.orchestrator_harness.a2a_in_memory import InMemoryRoomEpochStore


def _deps(**settings_fields):
    mongo = MagicMock()
    mongo.collection.return_value = MagicMock()
    settings = SimpleNamespace(
        orchestrator_passthrough_deadline_seconds=120.0,
        orchestrator_passthrough_max_transport_retries_per_call=2,
        a2a_push_callback_base_url="",
        api_prefix="/api/v1",
    )
    for name, value in settings_fields.items():
        setattr(settings, name, value)
    return SimpleNamespace(
        mongo=mongo,
        settings=settings,
        llm_gateway=MagicMock(),
        agent_registry=MagicMock(),
        exclusion_reader=MagicMock(),
        room_ownership_reader=MagicMock(),
        epoch_store=InMemoryRoomEpochStore(),
        room_files=MagicMock(),
    )


def test_composition_binds_the_full_graph_without_io():
    deps = _deps()
    runtime = create_orchestrator_runtime(
        mongo=deps.mongo,
        settings_obj=deps.settings,
        llm_gateway=deps.llm_gateway,
        agent_registry=deps.agent_registry,
        exclusion_reader=deps.exclusion_reader,
        room_ownership_reader=deps.room_ownership_reader,
        epoch_store=deps.epoch_store,
        room_files=deps.room_files,
        message_writer=MagicMock(),
    )

    assert validate_orchestrator_runtime(runtime) == []
    assert set(runtime.profiles) == {"passthrough"}
    assert runtime.profiles["passthrough"].model is None
    assert runtime.profiles["passthrough"].max_model_turns == 0
    assert runtime.session_host is not None
    assert runtime.observation_sink is not None
    assert runtime.dispatch is not None
    assert runtime.continuation is not None
    assert runtime.hitl_delivery is not None
    assert runtime.tool_runtime.hitl is not None


def test_a_bad_passthrough_setting_is_a_composition_error():
    deps = _deps(orchestrator_passthrough_deadline_seconds=0)
    with pytest.raises(OrchestratorCompositionError, match="profile resolution"):
        create_orchestrator_runtime(
            mongo=deps.mongo,
            settings_obj=deps.settings,
            llm_gateway=deps.llm_gateway,
            agent_registry=deps.agent_registry,
            exclusion_reader=deps.exclusion_reader,
            room_ownership_reader=deps.room_ownership_reader,
            epoch_store=deps.epoch_store,
            room_files=deps.room_files,
            message_writer=MagicMock(),
        )


def test_validate_lists_every_missing_binding():
    from dataclasses import fields

    from orchestrator_composition import OrchestratorRuntime

    assert validate_orchestrator_runtime(None) == ["runtime"]
    expected = {field.name for field in fields(OrchestratorRuntime)}
    missing = SimpleNamespace()
    assert set(validate_orchestrator_runtime(missing)) == expected
