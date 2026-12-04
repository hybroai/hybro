"""Agent discovery lists exactly the tools a step's catalog offers.

Both read one registry: discovery through ``AgentNetworkService`` and the
catalog through the real candidate source and assembler. A client that picks
an agent and a ``skill_id`` from discovery names a tool the core accepts.
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent.facade import AgentFacade
from agent.network import AgentNetworkService
from agent.protocols import AgentGroupStore
from execution.adapters.agent_candidates import AgentServiceCandidateSource
from execution.orchestrator.a2a_runtime.catalog_assembler import (
    AgentToolCatalogAssembler,
)
from execution.orchestrator.models import (
    AuthorizationBasis,
    CandidateScopeSnapshot,
    RunResourceManifestSnapshot,
)
from execution.orchestrator.tools import deterministic_tool_name
from tests.orchestrator_harness.a2a_in_memory import (
    InMemoryAgentToolBindingStore,
    InMemoryRoomEpochStore,
)
from tests.test_agent_facade import Resolver, _doc
from tests.test_agent_repository import _repo

from ._orchestrator_helpers import NOW


def _docs() -> list[dict]:
    alpha = _doc("alpha", "Travel", description="Plans trips")
    alpha["agent_card"].pop("defaultInputModes")
    alpha["agent_card"].update(
        {
            "input_modes": ["text", "image/png"],
            "output_modes": ["text", 3],
            "skills": [
                {"id": "flights", "description": "Find flights"},
                {"id": "  ", "name": "Cars"},
                {"id": 42, "name": "Numbered"},
                {"id": "flights", "name": "Again"},
                {"description": "neither"},
                "not-an-object",
                {"id": "hotels", "name": "Hotels", "description": 7},
                {"id": " trains ", "name": "  "},
            ],
        }
    )
    bravo = _doc("bravo", "")
    bravo["agent_card"].pop("name")
    bravo["agent_card"].pop("description")
    bravo["agent_card"].update(
        {"defaultInputModes": [], "skills": [{}, None, {"id": "", "name": " "}]}
    )
    charlie = _doc("charlie", "   ", description="D" * 600)
    charlie["agent_card"].update(
        {
            "defaultInputModes": ["text", 5, True],
            "default_output_modes": ["application/json"],
            "skills": [{"id": "long", "name": "S" * 130}],
        }
    )
    delta = _doc("delta", "Delta")
    delta["agent_card"]["defaultInputModes"] = "text"
    return [
        alpha,
        bravo,
        charlie,
        delta,
        _doc("inactive", "Inactive", active=False),
        _doc("foreign", "Foreign", public=False, provider_id="other"),
        _doc("excluded", "Excluded"),
    ]


@pytest.mark.asyncio
async def test_discovery_and_the_catalog_offer_the_same_tools():
    docs = _docs()
    repository, _ = _repo(docs)
    exclusion = SimpleNamespace(
        get_excluded_agent_ids=AsyncMock(return_value=frozenset({"excluded"}))
    )
    registry = AgentFacade(
        repository=repository,
        card_resolver=Resolver(),
        exclusion_reader=exclusion,
        id_factory=lambda: "unused",
        now=lambda: datetime.now(UTC),
    )
    network = AgentNetworkService(
        registry,
        AsyncMock(spec=AgentGroupStore),
        registry,
        exclusion_reader=exclusion,
        requesting_user_id="owner",
    )
    epochs = InMemoryRoomEpochStore()
    await epochs.activate("room-1", "create-1", activated_at=NOW)
    assembler = AgentToolCatalogAssembler(
        candidate_source=AgentServiceCandidateSource(
            agents=registry, exclusion_reader=exclusion
        ),
        binding_store=InMemoryAgentToolBindingStore(),
        room_epoch_store=epochs,
    )
    scope_ids = [doc["agent_id"] for doc in docs]

    discovered = (await network.discover()).agents
    prepared = await assembler.prepare(
        run_id="run-1",
        conversation_id="room-1",
        room_epoch=1,
        requesting_subject_id="owner",
        candidate_scope=CandidateScopeSnapshot(
            snapshot_id="scope-1",
            revision=1,
            source="test",
            conversation_id="room-1",
            agent_ids=scope_ids,
            authorization_basis=AuthorizationBasis(kind="room_member"),
        ),
        resource_manifest=RunResourceManifestSnapshot(
            manifest_id="resources", refs=[], content_digest="empty"
        ),
        authorization_basis_digest="auth-basis",
        created_at=NOW,
    )

    assert sorted(agent.agent_id for agent in discovered) == [
        "alpha",
        "bravo",
        "charlie",
        "delta",
    ]
    discovered_pairs = [
        (agent.agent_id, skill_id)
        for agent in discovered
        for skill_id in ([s.skill_id for s in agent.skills] or [None])
    ]
    catalog_pairs = [
        (binding.agent_id, binding.skill_id) for binding in prepared.bindings
    ]
    assert set(discovered_pairs) == set(catalog_pairs)
    assert len(discovered_pairs) == len(catalog_pairs)

    entry_names = [entry.definition.name for entry in prepared.snapshot.entries]
    for agent in discovered:
        bindings = [b for b in prepared.bindings if b.agent_id == agent.agent_id]
        # Card order, so a step that names no skill gets discovery's first.
        assert [s.skill_id for s in agent.skills] == [
            b.skill_id for b in bindings if b.skill_id is not None
        ]
        for binding in bindings:
            assert binding.input_modes == agent.input_modes
            assert binding.output_modes == agent.output_modes
            assert binding.agent_display_name == (agent.name.strip()[:120] or None)
        for skill_id in [s.skill_id for s in agent.skills] or [None]:
            assert deterministic_tool_name(agent.agent_id, skill_id) in entry_names
