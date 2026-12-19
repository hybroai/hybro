"""C2 step 2: the first-generation orchestration run store is retired."""

from __future__ import annotations

import importlib
import inspect

import pytest


def test_first_generation_run_models_are_gone():
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("models.orchestration")


def test_candidate_scope_snapshot_types_live_in_conversation():
    from conversation.candidate_scope import (
        AuthorizationBasis,
        CandidateAgentSnapshot,
        CandidateScopeSnapshot,
    )

    for model in (AuthorizationBasis, CandidateAgentSnapshot, CandidateScopeSnapshot):
        assert model.__module__ == "conversation.candidate_scope"


def test_container_no_longer_references_the_first_generation_run_store():
    import container

    source = inspect.getsource(container)

    assert "orchestration_runs" not in source
    assert "orchestration_run_events" not in source
    assert "MongoOrchestrationRunStore" not in source
