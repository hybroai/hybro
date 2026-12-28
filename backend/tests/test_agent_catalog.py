"""AgentCatalogService serves the /agent/* routes over the agent facade."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from a2a_adapter.card_data import build_agent_card
from a2a_adapter.translators import a2a_card_to_snapshot
from agent.catalog import AgentCatalogService, OwnerName
from agent.facade import AgentFacade, AgentRegistrationConflict
from agent.liveness import AgentLivenessService
from common.dto import AgentCardSnapshot, AgentInfo
from models.agent import AgentStatus
from tests.fakes.a2a_v1 import make_v03_card_json


def _info(**overrides) -> AgentInfo:
    values = {
        "agent_id": "a1",
        "name": "Weather",
        "url": "https://private.example/a2a",
        "provider_id": "owner",
        "raw_card": {
            "name": "Weather",
            "url": "https://private.example/a2a",
            "provider": {"organization": "Acme"},
        },
    }
    values.update(overrides)
    return AgentInfo(**values)


async def _unchanged(info: AgentInfo) -> AgentInfo:
    return info


def _catalog(facade, liveness=_unchanged) -> AgentCatalogService:
    return AgentCatalogService(facade, liveness_checker=liveness)


async def test_register_returns_view_without_transport_url():
    facade = MagicMock(register_agent=AsyncMock(return_value=_info()))

    response = await _catalog(facade).register(
        agent_url="https://private.example", provider_id="owner"
    )

    assert response.success is True
    assert response.agent.agent_id == "a1"
    assert "private.example" not in response.model_dump_json()
    facade.register_agent.assert_awaited_once_with("https://private.example", "owner")


CARD_UNREADABLE = (
    "Hybro couldn't read an Agent Card at this address. Check the address and "
    "that the agent is running, then try again."
)
ADDRESS_TAKEN = "Hybro already has an agent at this address."
# Exception text can hold an address, a host name or a library's message.
OUTSIDE_TEXT = "https://private.example/a2a?token=abc refused"


@pytest.mark.parametrize(
    ("error", "status", "message"),
    [
        (
            AgentRegistrationConflict("already_registered"),
            409,
            "You already added an agent at this address. Look for it in Agents.",
        ),
        (AgentRegistrationConflict("owned_by_another_provider"), 409, ADDRESS_TAKEN),
        (
            AgentRegistrationConflict("active_local_discovery"),
            409,
            "Hybro already found an agent at this address. Look for it in Agents. "
            "If it isn't there, try again.",
        ),
        (ValueError(OUTSIDE_TEXT), 500, CARD_UNREADABLE),
        (RuntimeError(OUTSIDE_TEXT), 500, "The agent couldn't be added. Try again."),
    ],
)
async def test_register_maps_failures_to_fixed_text(error, status, message):
    facade = MagicMock(register_agent=AsyncMock(side_effect=error))

    response = await _catalog(facade).register(agent_url="u", provider_id="owner")

    assert (response.success, response.status_code) == (False, status)
    assert response.error == message
    assert response.error_code == getattr(error, "code", None)


@pytest.mark.parametrize("url", ["https://dead.example", "http://localhost:abc"])
async def test_register_says_what_to_check_when_the_address_has_no_card(url):
    """Through the real facade: no card there, or a port that is not a number."""
    facade = AgentFacade(
        repository=MagicMock(),
        card_resolver=MagicMock(resolve_card=AsyncMock(return_value=None)),
        id_factory=MagicMock(),
        now=MagicMock(),
    )

    response = await _catalog(facade).register(agent_url=url, provider_id="owner")

    assert (response.error, response.status_code) == (CARD_UNREADABLE, 500)


async def test_provider_name_is_the_owner_records_name_without_an_organization():
    async def owner():
        return OwnerName(user_id="owner", name="Ada")

    facade = MagicMock(
        list_agents=AsyncMock(
            return_value=[
                _info(),
                _info(agent_id="a2", raw_card={"name": "Bare"}),
                _info(agent_id="a3", raw_card={"name": "B"}, provider_id="other"),
            ]
        )
    )

    response = await AgentCatalogService(
        facade, liveness_checker=_unchanged, owner=owner
    ).list_for_provider(provider_id="owner")

    assert [view.provider_name for view in response.agents] == [None, "Ada", None]
    facade.list_agents.assert_awaited_once_with("owner")


async def test_provider_name_is_empty_before_the_owner_account_exists():
    facade = MagicMock(
        list_agents=AsyncMock(return_value=[_info(raw_card={"name": "Bare"})])
    )

    response = await _catalog(facade).list_for_provider(provider_id="owner")

    assert response.agents[0].provider_name is None


@pytest.mark.parametrize(
    ("info", "user_id"),
    [
        (None, "owner"),
        (_info(is_public=False), None),
        (_info(is_public=False), "someone-else"),
    ],
)
async def test_get_visible_hides_missing_and_private_agents(info, user_id):
    facade = MagicMock(get_agent=AsyncMock(return_value=info))
    liveness = AsyncMock()

    response = await _catalog(facade, liveness).get_visible(
        agent_id="a1", user_id=user_id
    )

    assert (response.success, response.status_code) == (False, 404)
    liveness.assert_not_awaited()


async def test_get_visible_returns_private_agent_to_owner_after_liveness():
    facade = MagicMock(get_agent=AsyncMock(return_value=_info(is_public=False)))

    async def mark_inactive(info: AgentInfo) -> AgentInfo:
        return info.model_copy(update={"status": "inactive"})

    response = await _catalog(facade, mark_inactive).get_visible(
        agent_id="a1", user_id="owner"
    )

    assert response.success is True
    assert response.agent.status == "inactive"


@pytest.mark.parametrize(
    "info", [_info(is_public=False), _info(provider_id="someone-else")]
)
async def test_the_address_of_an_agent_the_owner_sees_is_read_without_a_probe(info):
    facade = MagicMock(get_agent=AsyncMock(return_value=info))
    liveness = AsyncMock()

    address = await _catalog(facade, liveness).address(agent_id="a1", user_id="owner")

    assert address.model_dump() == {"address": "https://private.example/a2a"}
    facade.get_agent.assert_awaited_once_with("a1")
    liveness.assert_not_awaited()


@pytest.mark.parametrize(
    "info",
    [
        None,
        _info(is_public=False, provider_id="someone-else"),
        _info(url=None),
        _info(url=""),
    ],
)
async def test_there_is_no_address_of_a_hidden_agent_or_without_one(info):
    facade = MagicMock(get_agent=AsyncMock(return_value=info))
    liveness = AsyncMock()

    assert (
        await _catalog(facade, liveness).address(agent_id="a1", user_id="owner") is None
    )
    liveness.assert_not_awaited()


async def test_list_visible_passes_scope_and_reports_errors():
    facade = MagicMock(list_visible_agents=AsyncMock(return_value=[_info()]))

    response = await _catalog(facade).list_visible(user_id="owner", active_only=True)

    assert [view.agent_id for view in response.agents] == ["a1"]
    facade.list_visible_agents.assert_awaited_once_with(
        user_id="owner", active_only=True
    )

    facade.list_visible_agents.side_effect = RuntimeError(OUTSIDE_TEXT)
    failed = await _catalog(facade).list_visible(user_id=None)
    assert (failed.success, failed.status_code) == (False, 500)
    assert failed.error == "The agents couldn't load. Try again."


@pytest.mark.parametrize(
    ("existing", "deleted", "status"),
    [
        (None, False, 404),
        (_info(provider_id="other"), False, 403),
        (_info(), False, 404),
        (_info(), True, 200),
    ],
)
async def test_delete_checks_existence_and_ownership(existing, deleted, status):
    facade = MagicMock(
        get_agent=AsyncMock(return_value=existing),
        delete_agent=AsyncMock(return_value=deleted),
    )

    response = await _catalog(facade).delete(agent_id="a1", provider_id="owner")

    assert response.status_code == status
    assert response.success is (status == 200)


async def test_resolve_card_returns_card_view_or_404():
    snapshot = AgentCardSnapshot(
        agent_id="", url="https://private.example", raw_card={"name": "Weather"}
    )
    facade = MagicMock(resolve_agent_card_from_url=AsyncMock(return_value=snapshot))

    found = await _catalog(facade).resolve_card(agent_url="https://private.example")
    facade.resolve_agent_card_from_url.return_value = None
    missing = await _catalog(facade).resolve_card(agent_url="https://private.example")

    assert found.card.name == "Weather"
    assert "private.example" not in found.model_dump_json()
    assert (missing.success, missing.status_code) == (False, 404)
    assert missing.error == CARD_UNREADABLE


def _health(is_healthy: bool, card=None) -> MagicMock:
    return MagicMock(
        check_agent_health=AsyncMock(return_value=(is_healthy, card)),
        sync_agent_card=AsyncMock(),
        update_agent_status=AsyncMock(return_value=True),
        reactivate_agent=AsyncMock(return_value=True),
    )


async def test_liveness_marks_unreachable_cloud_agent_inactive():
    health = _health(False)

    result = await AgentLivenessService(health_service=health)(_info())

    assert result.status == "inactive"
    health.check_agent_health.assert_awaited_once()
    assert health.check_agent_health.await_args.args[:2] == (
        "a1",
        "https://private.example/a2a",
    )
    health.update_agent_status.assert_awaited_once_with("a1", AgentStatus.inactive)


async def test_liveness_recovers_and_syncs_card_for_reachable_agent():
    fetched = object()
    health = _health(True, fetched)

    result = await AgentLivenessService(health_service=health)(_info(status="inactive"))

    assert result.status == "active"
    health.sync_agent_card.assert_awaited_once_with("a1", _info().raw_card, fetched)
    health.reactivate_agent.assert_awaited_once_with("a1")


async def test_liveness_skips_local_agents():
    health = _health(False)
    info = _info(source="local")

    assert await AgentLivenessService(health_service=health)(info) is info
    health.check_agent_health.assert_not_awaited()


@pytest.mark.parametrize(
    "card_json",
    [
        make_v03_card_json(url="https://legacy.example/a2a"),
        make_v03_card_json(
            url="https://legacy.example/a2a",
            supportedInterfaces=[
                {
                    "url": "https://legacy.example/v03",
                    "protocolBinding": "JSONRPC",
                    "protocolVersion": "0.3.0",
                },
                {
                    "url": "https://legacy.example/v1",
                    "protocolBinding": "JSONRPC",
                    "protocolVersion": "1.0",
                },
            ],
        ),
    ],
    ids=["v03", "mixed"],
)
async def test_v03_and_mixed_cards_register_and_preview(card_json):
    snapshot = a2a_card_to_snapshot(
        build_agent_card(card_json), "https://legacy.example"
    )
    info = _info(url=snapshot.url, raw_card=snapshot.raw_card)
    facade = MagicMock(
        register_agent=AsyncMock(return_value=info),
        resolve_agent_card_from_url=AsyncMock(return_value=snapshot),
    )

    registered = await _catalog(facade).register(
        agent_url="https://legacy.example", provider_id="owner"
    )
    previewed = await _catalog(facade).resolve_card(agent_url="https://legacy.example")

    assert registered.success is True
    assert registered.agent.name == "Legacy Agent"
    assert previewed.success is True
    assert previewed.card.name == "Legacy Agent"
    assert [skill.id for skill in previewed.card.skills] == ["echo"]
    assert previewed.card.capabilities.streaming is True
