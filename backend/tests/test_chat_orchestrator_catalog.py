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
    accepts_text,
    build_catalog,
    scope_agent_ids,
)
from chat.orchestrator.contracts.models import (
    AuthorizationBasis,
    CandidateScopeSnapshot,
    RunResourceManifestSnapshot,
)
from chat.orchestrator.contracts.tools import deterministic_tool_name
from execution.adapters.agent_candidates import AgentServiceCandidateSource
from execution.orchestrator.a2a_runtime.catalog_assembler import (
    AgentToolCatalogAssembler,
)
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
    from tests._chat_model_helpers import make_run

    return make_run(profile_id="fast").model_copy(
        update={"run_id": TURN, "tool_catalog": catalog}
    )


def test_list_and_resolve_check_the_turn_and_its_catalog():
    built = build_catalog(TURN, [_agent("alpha", "a")], created_at=NOW)
    catalog = ChatToolCatalog(built.snapshot, TURN, frozenset)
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


# -- B6: the per-run schema --------------------------------------------------------


def _modes_agent(agent_id, modes):
    agent = _agent(agent_id)
    return agent.model_copy(update={"input_modes": modes})


def _manifest(*refs):
    from chat.orchestrator.contracts.models import PreparedResourceRef

    return RunResourceManifestSnapshot(
        manifest_id="manifest-1",
        refs=[
            PreparedResourceRef(
                ref_id=ref_id,
                kind=kind,
                source_message_id="user-1",
                mime_type=mime,
                content_digest="",
            )
            for ref_id, kind, mime in refs
        ],
        content_digest="digest-1",
    )


MANIFEST = _manifest(
    ("ctx:message:user-1", "context", "text/plain"),
    ("b" * 32, "attachment", "text/plain"),
    ("a" * 32, "attachment", "image/png"),
    ("/api/v1/files/r1/content", "artifact", "text/csv"),
    ("/api/v1/files/r2/content", "artifact", None),
)


@pytest.mark.parametrize(
    "modes",
    [["text", "file"], ["text"], ["image/*"], ["text/plain", "text/csv"], []],
)
def test_the_per_run_schema_is_the_frozen_catalogs_with_b6s_differences(modes):
    from execution.orchestrator.a2a_runtime.catalog import FrozenToolCatalog

    built = build_catalog(TURN, [_modes_agent("alpha", modes)], created_at=NOW)
    run = _run(built.snapshot).model_copy(update={"resource_manifest": MANIFEST})
    [ours] = ChatToolCatalog(built.snapshot, TURN, frozenset).list_tools(run)
    [today] = FrozenToolCatalog(built.snapshot).list_tools(run)

    expected = dict(today.input_schema)
    properties = dict(expected["properties"])
    # Q1: no context_refs; the task keeps the new path's limit and pattern.
    properties.pop("context_refs", None)
    properties["task"] = {
        "type": "string",
        "minLength": 1,
        "maxLength": TASK_MAX_LENGTH,
        "pattern": "\\S",
    }
    for field in ("artifact_refs", "attachment_refs"):
        if field in properties:
            properties[field] = {**properties[field], "maxItems": 10}
    expected["properties"] = properties
    assert ours.input_schema == expected
    assert ours.model_copy(update={"input_schema": {}}) == today.model_copy(
        update={"input_schema": {}}
    )
    # resolve gives the same per-run definition.
    resolved = ChatToolCatalog(built.snapshot, TURN, frozenset).resolve(run, ours.name)
    assert resolved.definition == ours


def test_a_mime_the_agent_refuses_is_not_listed_and_no_refs_means_no_field():
    built = build_catalog(TURN, [_modes_agent("alpha", ["image/*"])], created_at=NOW)
    run = _run(built.snapshot).model_copy(update={"resource_manifest": MANIFEST})

    [tool] = ChatToolCatalog(built.snapshot, TURN, frozenset).list_tools(run)

    assert tool.input_schema["properties"]["attachment_refs"]["items"]["enum"] == [
        "a" * 32
    ]
    assert "artifact_refs" not in tool.input_schema["properties"]

    text_only = build_catalog(TURN, [_modes_agent("bravo", ["text"])], created_at=NOW)
    run = _run(text_only.snapshot).model_copy(update={"resource_manifest": MANIFEST})
    [tool] = ChatToolCatalog(text_only.snapshot, TURN, frozenset).list_tools(run)
    assert set(tool.input_schema["properties"]) == {"task"}


def test_no_manifest_gives_the_base_schema():
    built = build_catalog(TURN, [_modes_agent("alpha", ["file"])], created_at=NOW)
    run = _run(built.snapshot)
    assert run.resource_manifest is None

    assert ChatToolCatalog(built.snapshot, TURN, frozenset).list_tools(run) == [
        built.snapshot.entries[0].definition
    ]


def test_each_target_carries_its_agent_name():
    agents = [_agent("alpha", "a", "b", name="Alpha  "), _agent("bravo", name="  ")]
    built = build_catalog(TURN, agents, created_at=NOW)

    assert [(t.tool_name, t.agent_name) for t in built.targets] == [
        (e.definition.name, e.agent_display_name) for e in built.snapshot.entries
    ]
    assert [t.agent_name for t in built.targets] == ["Alpha", "Alpha", None]


def test_an_artifact_of_another_session_is_left_out_on_every_call():
    built = build_catalog(TURN, [_modes_agent("alpha", ["file"])], created_at=NOW)
    run = _run(built.snapshot).model_copy(update={"resource_manifest": MANIFEST})
    other: set[str] = set()
    catalog = ChatToolCatalog(built.snapshot, TURN, lambda: frozenset(other))

    def artifacts():
        [tool] = catalog.list_tools(run)
        field = tool.input_schema["properties"].get("artifact_refs")
        return None if field is None else field["items"]["enum"]

    assert artifacts() == ["/api/v1/files/r1/content", "/api/v1/files/r2/content"]
    # A switch writes the new Session: the filter reads it again each call.
    other.add("/api/v1/files/r1/content")
    assert artifacts() == ["/api/v1/files/r2/content"]
    name = built.snapshot.entries[0].definition.name
    resolved = catalog.resolve(run, name).definition.input_schema
    assert resolved["properties"]["artifact_refs"]["items"]["enum"] == [
        "/api/v1/files/r2/content"
    ]
    other.add("/api/v1/files/r2/content")
    assert artifacts() is None
    # Attachments are never filtered.
    [tool] = catalog.list_tools(run)
    assert len(tool.input_schema["properties"]["attachment_refs"]["items"]["enum"]) == 2


@pytest.mark.parametrize(
    "modes",
    [["text"], ["TEXT/PLAIN"], ["file"], ["*/*"], ["image/*"], [], ["text/*"]],
)
def test_accepts_text_is_the_context_refs_rule(modes):
    from chat.orchestrator.contracts.resources import resource_is_compatible

    assert accepts_text(modes) is resource_is_compatible(
        kind="context", mime_type="text/plain", input_modes=modes
    )
