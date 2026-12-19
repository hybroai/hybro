"""Agent discovery lists exactly the tools a chat turn's catalog offers.

Discovery reads the registry through ``AgentNetworkService``; the bundled
orchestrator builds its catalog from that listing (``build_catalog``). A Step
that names an agent and a ``skill_id`` from discovery names a tool of the
catalog. The discovered values are frozen from the core's candidate source and
assembler, which read the same registry before the old step path was removed.
The Agent call reads the card it fetches through the same rules
(``agent_card_skills``), so it accepts each skill discovery lists.
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent.facade import AgentFacade
from agent.network import AgentNetworkService
from agent.protocols import AgentGroupStore
from chat.orchestrator.catalog import build_catalog
from chat.orchestrator.contracts.tools import deterministic_tool_name
from models.agent_network import DiscoveredAgent
from tests._kept_helpers import NOW
from tests.test_agent_facade import Resolver, _doc
from tests.test_agent_repository import _repo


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


async def discover() -> list[DiscoveredAgent]:
    """Discovery over ``_docs``, with ``excluded`` excluded for the owner."""

    repository, _ = _repo(_docs())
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
    return (await network.discover()).agents


@pytest.mark.asyncio
async def test_discovery_lists_the_agents_and_skills_the_core_catalog_offered():
    discovered = await discover()

    assert [
        (
            agent.agent_id,
            agent.name,
            [skill.skill_id for skill in agent.skills],
            agent.input_modes,
            agent.output_modes,
        )
        for agent in discovered
    ] == [
        (
            "alpha",
            "Travel",
            ["flights", "Cars", "Numbered", "hotels", " trains "],
            ["text", "image/png"],
            ["text", "3"],
        ),
        ("bravo", "bravo", [], [], []),
        ("charlie", "   ", ["long"], ["text", "5", "True"], ["application/json"]),
        ("delta", "Delta", [], ["text"], []),
    ]


@pytest.mark.asyncio
async def test_discovery_and_the_catalog_offer_the_same_tools():
    discovered = await discover()
    built = build_catalog("turn-1", discovered, created_at=NOW)

    discovered_pairs = [
        (agent.agent_id, skill_id)
        for agent in discovered
        for skill_id in ([s.skill_id for s in agent.skills] or [None])
    ]
    catalog_pairs = [(target.agent_id, target.skill_id) for target in built.targets]
    assert set(discovered_pairs) == set(catalog_pairs)
    assert len(discovered_pairs) == len(catalog_pairs)

    entries = {entry.definition.name: entry for entry in built.snapshot.entries}
    for agent in discovered:
        targets = [t for t in built.targets if t.agent_id == agent.agent_id]
        # Card order, so a step that names no skill gets discovery's first.
        assert [s.skill_id for s in agent.skills] == [
            t.skill_id for t in targets if t.skill_id is not None
        ]
        for target in targets:
            entry = entries[target.tool_name]
            assert entry.input_modes == agent.input_modes
            assert entry.agent_display_name == (agent.name.strip()[:120] or None)
        for skill_id in [s.skill_id for s in agent.skills] or [None]:
            assert deterministic_tool_name(agent.agent_id, skill_id) in entries


@pytest.mark.asyncio
async def test_a_step_reaches_the_skill_discovery_named():
    """The call reads the card it fetches as discovery read the stored one.

    Every skill id discovery lists is one the call accepts, a Step that names
    none gets discovery's first, and one discovery does not list is refused.
    """
    from a2a_adapter.step_call import StepCard
    from execution.call import CallFailed, _skill

    cards = {doc["agent_id"]: doc["agent_card"] for doc in _docs()}
    for agent in await discover():
        card = StepCard(card=cards[agent.agent_id], policy=None)  # type: ignore[arg-type]
        ids = [skill.skill_id for skill in agent.skills]

        def chosen(skill_id, agent_id=agent.agent_id, card=card):
            return _skill(card, SimpleNamespace(agent_id=agent_id, skill_id=skill_id))

        assert [chosen(skill_id) for skill_id in ids] == ids
        assert chosen(None) == (ids[0] if ids else None)
        with pytest.raises(CallFailed) as refused:
            chosen("not-on-the-card")
        assert refused.value.error.code == "skill_not_found"
