"""The bundled orchestrator's tool catalog, built from agent discovery.

Expected values come from today's assembler over the fixtures of
``tests/test_agent_discovery_agreement.py``: discovery and the assembler read
one registry, so the catalog built from discovery must name, label and
describe each tool as the assembler does.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent.facade import AgentFacade
from agent.network import AgentNetworkService
from agent.protocols import AgentGroupStore
from chat.orchestrator.catalog import (
    TASK_MAX_LENGTH,
    ChatToolCatalog,
    build_catalog,
    scope_agent_ids,
)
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
from models.agent_network import DiscoveredAgent, DiscoveredSkill
from tests.orchestrator_harness.a2a_in_memory import (
    InMemoryAgentToolBindingStore,
    InMemoryRoomEpochStore,
)
from tests.test_agent_discovery_agreement import _docs
from tests.test_agent_facade import Resolver
from tests.test_agent_repository import _repo

NOW = datetime(2030, 1, 1, tzinfo=UTC)
TURN = "turn_" + "a" * 32


async def _discovery_and_assembler():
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
    discovered = (await network.discover()).agents
    prepared = await assembler.prepare(
        run_id="run-1",
        conversation_id="room-1",
        room_epoch=1,
        requesting_subject_id="owner",
        candidate_scope=CandidateScopeSnapshot(
            snapshot_id="scope-1",
            source="test",
            conversation_id="room-1",
            agent_ids=[doc["agent_id"] for doc in docs],
            authorization_basis=AuthorizationBasis(kind="room_member"),
        ),
        resource_manifest=RunResourceManifestSnapshot(
            manifest_id="resources", refs=[], content_digest="empty"
        ),
        authorization_basis_digest="auth-basis",
        created_at=NOW,
    )
    return discovered, prepared.snapshot


@pytest.mark.asyncio
async def test_names_labels_descriptions_and_card_fields_equal_the_assemblers():
    discovered, assembled = await _discovery_and_assembler()

    # Discovery lists agents in its own order; the catalog sorts by id.
    built = build_catalog(TURN, list(reversed(discovered)), created_at=NOW)

    def view(entries):
        return [
            (
                entry.definition.name,
                entry.definition.label,
                entry.definition.description,
                entry.agent_display_name,
                entry.input_modes,
                entry.definition.execution_mode,
                entry.definition.side_effect_level,
            )
            for entry in entries
        ]

    assert view(built.snapshot.entries) == view(assembled.entries)
    assert built.snapshot.created_at == NOW
    # One target per tool, naming the agent and skill a Step is sent to.
    assert [t.tool_name for t in built.targets] == [
        e.definition.name for e in built.snapshot.entries
    ]
    for target in built.targets:
        assert target.tool_name == deterministic_tool_name(
            target.agent_id, target.skill_id
        )
    labels = {t.tool_name: t.label for t in built.targets}
    assert labels == {e.definition.name: e.definition.label for e in assembled.entries}


def _agent(agent_id, *skills, name=None):
    return DiscoveredAgent(
        agent_id=agent_id,
        agent_card={},
        name=name or agent_id.title(),
        description=f"{agent_id} does things",
        input_modes=["text"],
        output_modes=["text"],
        skills=[
            DiscoveredSkill(skill_id=skill, name=skill.title(), description="")
            for skill in skills
        ],
    )


def test_the_task_schema_is_todays_with_a_10000_limit_and_no_refs():
    built = build_catalog(TURN, [_agent("alpha")], created_at=NOW)
    [entry] = built.snapshot.entries

    assert TASK_MAX_LENGTH == 10_000
    assert entry.definition.input_schema == {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "additionalProperties": False,
        "required": ["task"],
        "properties": {
            "task": {
                "type": "string",
                "minLength": 1,
                "maxLength": 10_000,
                "pattern": "\\S",
            }
        },
    }


def test_bindings_hash_the_turn_tool_agent_and_skill():
    first = build_catalog(TURN, [_agent("alpha", "a", "b")], created_at=NOW)
    again = build_catalog(TURN, [_agent("alpha", "a", "b")], created_at=NOW)
    other = build_catalog(
        "turn_" + "b" * 32, [_agent("alpha", "a", "b")], created_at=NOW
    )

    assert first.snapshot == again.snapshot
    ids = [e.binding.binding_id for e in first.snapshot.entries]
    assert len(set(ids)) == 2
    assert ids != [e.binding.binding_id for e in other.snapshot.entries]
    assert first.snapshot.catalog_id != other.snapshot.catalog_id
    for entry in first.snapshot.entries:
        assert entry.binding.binding_id == "binding-" + entry.binding.binding_digest


def test_an_empty_listing_gives_an_empty_catalog():
    built = build_catalog(TURN, [], created_at=NOW)

    assert built.snapshot.entries == [] and built.targets == []


@pytest.mark.parametrize(
    ("source", "mention", "room", "expected"),
    [
        ("mention", ["charlie", "zulu", "alpha"], [], ["alpha", "charlie"]),
        ("room_default", [], ["bravo", "alpha", "zulu"], ["alpha", "bravo"]),
        ("all_agents", [], [], ["alpha", "bravo", "charlie"]),
        ("saved_group", [], [], ["alpha", "bravo", "charlie"]),
    ],
)
def test_the_four_scopes_narrow_the_listing(source, mention, room, expected):
    listed = [_agent("charlie"), _agent("alpha"), _agent("bravo")]

    kept = scope_agent_ids(source, listed, mention_ids=mention, room_agent_ids=room)

    assert kept == expected


def test_an_unknown_scope_is_refused():
    with pytest.raises(ValueError):
        scope_agent_ids("room_team", [], mention_ids=[], room_agent_ids=[])


def _run(catalog):
    from tests._orchestrator_helpers import make_run

    return make_run().model_copy(update={"run_id": TURN, "tool_catalog": catalog})


def test_list_and_resolve_check_the_turn_and_its_catalog():
    built = build_catalog(TURN, [_agent("alpha", "a")], created_at=NOW)
    catalog = ChatToolCatalog(built.snapshot, TURN)
    run = _run(built.snapshot)
    name = built.snapshot.entries[0].definition.name

    assert catalog.list_tools(run) == [built.snapshot.entries[0].definition]
    resolved = catalog.resolve(run, name)
    assert resolved.definition.name == name
    assert resolved.binding == built.snapshot.entries[0].binding
    with pytest.raises(KeyError):
        catalog.resolve(run, "agent_unknown")
    with pytest.raises(ValueError):
        catalog.list_tools(run.model_copy(update={"run_id": "turn_other"}))
    other = build_catalog(TURN, [_agent("bravo")], created_at=NOW).snapshot
    with pytest.raises(ValueError):
        catalog.resolve(_run(other), name)
