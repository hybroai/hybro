"""A registered agent's bearer token: stored on its record, never shown."""

from datetime import UTC, datetime

import pytest
from fastapi import HTTPException

from agent.catalog import AgentCatalogService
from agent.translators import agent_info_from_doc, registration_doc_from_card
from agent.views import agent_view
from api_gateway.routes.agent_routes import register_agent
from common.dto import AgentRouteResponse, AgentView
from tests.test_agent_golden import (
    GoldenRepository,
    _existing,
    _golden_facade,
    _writer_card,
)

TOKEN = "secret-token-123"


def _doc(*, bearer_token: str | None = None, **overrides):
    doc = registration_doc_from_card(
        agent_id="a1",
        provider_id="u1",
        card=_writer_card(),
        normalized_url="https://writer.example",
        public_url=None,
        now=datetime.now(UTC),
        bearer_token=bearer_token,
    )
    doc.update(overrides)
    return doc


def _request(payload: dict):
    from unittest.mock import AsyncMock, MagicMock

    request = MagicMock()
    request.json = AsyncMock(return_value=payload)
    return request


def _view(agent_id: str = "agent-1") -> AgentView:
    return AgentView(agent_id=agent_id, name="Test Agent", description="", version="1")


def test_registration_doc_always_writes_auth_bearer_token():
    assert _doc()["auth"] == {"bearer_token": None}
    assert _doc(bearer_token=TOKEN)["auth"] == {"bearer_token": TOKEN}


def test_agent_info_reads_bearer_token_from_auth():
    assert agent_info_from_doc(_doc(bearer_token=TOKEN)).bearer_token == TOKEN
    assert agent_info_from_doc(_doc()).bearer_token is None
    assert agent_info_from_doc(_doc(auth=None)).bearer_token is None
    legacy = _doc()
    del legacy["auth"]
    assert agent_info_from_doc(legacy).bearer_token is None


def test_agent_view_never_exposes_bearer_token():
    view = agent_view(agent_info_from_doc(_doc(bearer_token=TOKEN)))

    assert TOKEN not in view.model_dump_json()
    assert "bearer_token" not in view.model_dump_json()


@pytest.mark.asyncio
async def test_facade_register_stores_bearer_token_and_returns_it():
    repo = GoldenRepository([])
    facade = _golden_facade(repo, _writer_card())

    registered = await facade.register_agent(
        "https://writer.example", "u1", bearer_token=TOKEN
    )

    assert registered.bearer_token == TOKEN
    assert repo.docs["new-agent"]["auth"] == {"bearer_token": TOKEN}
    assert (await facade.get_agent("new-agent")).bearer_token == TOKEN
    assert (await facade.get_agent_by_url("https://writer.example")).bearer_token == (
        TOKEN
    )


@pytest.mark.asyncio
async def test_facade_register_takeover_writes_bearer_token():
    repo = GoldenRepository([])
    repo.docs["local-1"] = _existing()
    facade = _golden_facade(repo, _writer_card())

    registered = await facade.register_agent(
        "https://writer.example", "u1", bearer_token=TOKEN
    )

    assert registered.bearer_token == TOKEN
    assert repo.docs["local-1"]["auth"] == {"bearer_token": TOKEN}


@pytest.mark.asyncio
async def test_facade_register_without_token_records_none():
    repo = GoldenRepository([])
    facade = _golden_facade(repo, _writer_card())

    registered = await facade.register_agent("https://writer.example", "u1")

    assert registered.bearer_token is None
    assert repo.docs["new-agent"]["auth"] == {"bearer_token": None}


@pytest.mark.asyncio
async def test_catalog_register_forwards_token_but_view_hides_it():
    repo = GoldenRepository([])
    facade = _golden_facade(repo, _writer_card())

    async def liveness(info):
        return info

    catalog = AgentCatalogService(facade, liveness_checker=liveness)
    response = await catalog.register(
        agent_url="https://writer.example", provider_id="u1", bearer_token=TOKEN
    )

    assert response.success
    assert response.agent.agent_id == "new-agent"
    assert TOKEN not in response.model_dump_json()
    assert repo.docs["new-agent"]["auth"] == {"bearer_token": TOKEN}


@pytest.mark.asyncio
async def test_register_agent_route_forwards_bearer_token(mock_user, patch_agent_deps):
    patch_agent_deps.register.return_value = AgentRouteResponse(
        success=True, agent=_view()
    )

    response = await register_agent(
        _request({"agent_url": "https://agent.example", "bearer_token": TOKEN}),
        mock_user,
        catalog=patch_agent_deps,
    )

    assert response.agent.agent_id == "agent-1"
    patch_agent_deps.register.assert_awaited_once_with(
        agent_url="https://agent.example",
        provider_id=mock_user.user_id,
        bearer_token=TOKEN,
    )


@pytest.mark.asyncio
async def test_register_agent_route_treats_blank_token_as_none(
    mock_user, patch_agent_deps
):
    patch_agent_deps.register.return_value = AgentRouteResponse(
        success=True, agent=_view()
    )

    await register_agent(
        _request({"agent_url": "https://agent.example", "bearer_token": "  "}),
        mock_user,
        catalog=patch_agent_deps,
    )

    patch_agent_deps.register.assert_awaited_once_with(
        agent_url="https://agent.example",
        provider_id=mock_user.user_id,
        bearer_token=None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_token", [42, True, ["tok"], {"token": "tok"}])
async def test_register_agent_route_rejects_non_string_token(
    mock_user, patch_agent_deps, bad_token
):
    with pytest.raises(HTTPException) as exc_info:
        await register_agent(
            _request({"agent_url": "https://agent.example", "bearer_token": bad_token}),
            mock_user,
            catalog=patch_agent_deps,
        )

    assert exc_info.value.status_code == 400
    assert "bearer_token" in exc_info.value.detail
    patch_agent_deps.register.assert_not_awaited()
