from __future__ import annotations

from datetime import UTC, datetime

from a2a_bridge.cards import build_harness_card, harness_agent_id, harness_id_of
from a2a_bridge.registration import A2ABridgeRegistrar
from tests.fakes.a2a_bridge import FakeAgentRepository

BRIDGE_URL = "http://127.0.0.1:8000/api/v1/a2a/bridge"


def _harness(**overrides) -> dict:
    harness = {
        "id": "chrn_dev",
        "name": "Dev Full Stack",
        "base": "kimi",
        "baseLabel": "kimi-k2",
    }
    harness.update(overrides)
    return harness


def test_harness_agent_id_is_deterministic_and_namespaced() -> None:
    first = harness_agent_id(" chrn_dev ")
    second = harness_agent_id("chrn_dev")

    assert first == second
    assert len(first) == 32
    assert first != harness_agent_id("chrn_other")


def test_harness_id_of_accepts_alias_keys_and_rejects_blank_values() -> None:
    assert harness_id_of({"id": "a"}) == "a"
    assert harness_id_of({"harnessId": " b "}) == "b"
    assert harness_id_of({"harness_id": "c"}) == "c"
    assert harness_id_of({"id": "   "}) == ""
    assert harness_id_of({}) == ""


def test_build_harness_card_prefixes_non_kimi_names_and_keeps_card_minimal() -> None:
    agent_id = harness_agent_id("chrn_dev")
    card = build_harness_card(
        _harness(name="Dev Full Stack", systemPrompt="SECRET PROMPT"),
        agent_id=agent_id,
        card_url=f"{BRIDGE_URL}/{agent_id}",
    )

    assert card["name"] == "Kimi — Dev Full Stack"
    # A 1.0 card names its endpoint only through supportedInterfaces; the
    # legacy top-level url/protocolVersion fields are rejected by protobuf.
    assert "url" not in card
    assert "protocolVersion" not in card
    assert card["supportedInterfaces"] == [
        {
            "url": f"{BRIDGE_URL}/{agent_id}",
            "protocolBinding": "JSONRPC",
            "protocolVersion": "1.0",
        }
    ]
    assert card["capabilities"] == {
        "streaming": False,
        "pushNotifications": False,
    }
    skill = card["skills"][0]
    assert skill["id"] == "converse"
    assert "kimi" in skill["tags"]
    assert "systemPrompt" not in card
    assert "SECRET PROMPT" not in str(card)


def test_build_harness_card_keeps_kimi_prefixed_names() -> None:
    agent_id = harness_agent_id("chrn_dev")
    card = build_harness_card(
        _harness(name="Kimi Studio"), agent_id=agent_id, card_url=BRIDGE_URL
    )

    assert card["name"] == "Kimi Studio"
    assert "a2a" in card["skills"][0]["tags"]


async def test_reconcile_registers_only_kimi_harnesses() -> None:
    agents = FakeAgentRepository()
    registrar = A2ABridgeRegistrar(agents, bridge_base_url=BRIDGE_URL)
    kimi = _harness(id="kimi-1")
    other = _harness(id="openai-1", base="openai")
    blank = _harness(id="", base="kimi")

    result = await registrar.reconcile([kimi, other, blank])

    agent_id = harness_agent_id("kimi-1")
    assert result == {"registered": 1, "updated": 0, "inactive": 0}
    assert set(agents.agents) == {agent_id}
    doc = agents.agents[agent_id]
    assert doc["source"] == "cloud"
    assert doc["agent_status"] == "active"
    assert doc["bridge"] == {"kind": "harness", "harness_id": "kimi-1"}
    card_url = f"{BRIDGE_URL}/{agent_id}"
    assert doc["agent_card"]["supportedInterfaces"][0]["url"] == card_url
    assert doc["agent_card"]["name"] == "Kimi — Dev Full Stack"
    # Stored under the same normalization registration applies, so outbound
    # credential lookups by URL find the record.
    assert (
        doc["normalized_url"] == "http://localhost:8000/api/v1/a2a/bridge/" + agent_id
    )
    assert doc["public_url"] is None
    assert doc["is_public"] is True


async def test_reconcile_is_idempotent_and_preserves_created_at_and_call_count() -> (
    None
):
    agents = FakeAgentRepository()
    registrar = A2ABridgeRegistrar(agents, bridge_base_url=BRIDGE_URL)
    harness = _harness(id="kimi-1")
    agent_id = harness_agent_id("kimi-1")
    created = datetime(2026, 1, 1, tzinfo=UTC)
    await registrar.reconcile([harness], now=created)
    agents.agents[agent_id]["call_count"] = 7

    result = await registrar.reconcile([harness], now=datetime(2026, 2, 1, tzinfo=UTC))

    assert result == {"registered": 0, "updated": 1, "inactive": 0}
    assert agents.agents[agent_id]["created_at"] == created
    assert agents.agents[agent_id]["call_count"] == 7
    assert agents.agents[agent_id]["updated_at"] == datetime(2026, 2, 1, tzinfo=UTC)


async def test_reconcile_marks_stale_bridge_agents_inactive() -> None:
    agents = FakeAgentRepository()
    registrar = A2ABridgeRegistrar(agents, bridge_base_url=BRIDGE_URL)
    stale_id = harness_agent_id("gone")
    agents.agents[stale_id] = {
        "agent_id": stale_id,
        "agent_status": "active",
        "source": "cloud",
        "bridge": {"kind": "harness", "harness_id": "gone"},
    }
    foreign_id = harness_agent_id("foreign")
    agents.agents[foreign_id] = {
        "agent_id": foreign_id,
        "agent_status": "active",
        "source": "cloud",
        "bridge": {"kind": "other"},
    }

    result = await registrar.reconcile([_harness(id="kimi-1")])

    assert result["inactive"] == 1
    assert agents.agents[stale_id]["agent_status"] == "inactive"
    assert agents.agents[foreign_id]["agent_status"] == "active"
    assert agents.agents[harness_agent_id("kimi-1")]["agent_status"] == "active"


def test_card_url_for_strips_trailing_slash() -> None:
    registrar = A2ABridgeRegistrar(
        FakeAgentRepository(), bridge_base_url=f"{BRIDGE_URL}/"
    )

    assert registrar.card_url_for("abc") == f"{BRIDGE_URL}/abc"
