"""A saved agent group whose read fails is a 503, never "no such group".

Each test goes over HTTP to the real ``AgentRuntimeStore``; only its MongoDB
collection is a stand-in.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from pymongo.errors import ServerSelectionTimeoutError

from agent.repository import AgentRuntimeStore
from api_gateway.dependencies import get_api_gateway_deps
from chat import ChatFacade
from chat.service import ChatService
from client import ClientService
from conversation import ConversationFacade
from conversation.membership_source import RepositoryRoomMembershipSeedSource
from tests.fakes.account import build_service, store_with_owner
from tests.fakes.client import store_with_requirement

SECRET = "mongodb://root:hunter2@db.internal:27017"
UNAVAILABLE = {
    "detail": {
        "code": "agent_groups_unavailable",
        "message": "Saved agent groups are unavailable. Try again shortly.",
    }
}


def _group(group_id: str, owner_id: str) -> dict:
    return {
        "group_id": group_id,
        "name": "Team",
        "type": "user",
        "owner_id": owner_id,
        "agents": ["a1"],
    }


@pytest.fixture
def collection():
    """The ``agent_groups`` collection; a set ``side_effect`` fails its reads."""
    docs = [_group("foreign", "someone-else")]

    async def find(query):
        return [d for d in docs if query.items() <= d.items()]

    async def find_one(query):
        return next(iter(await find(query)), None)

    return MagicMock(
        find=AsyncMock(wraps=find),
        find_one=AsyncMock(wraps=find_one),
        insert_one=AsyncMock(),
        update_one=AsyncMock(),
        delete_one=AsyncMock(),
    )


@pytest.fixture
def broken(collection):
    error = ServerSelectionTimeoutError(SECRET)
    collection.find.side_effect = collection.find_one.side_effect = error
    return collection


@pytest.fixture
async def client(app, collection, monkeypatch, make_api_gateway_deps):
    store = AgentRuntimeStore(agent_groups=collection, agent_repository=MagicMock())
    registry = MagicMock(
        list_visible_agents=AsyncMock(
            return_value=[
                SimpleNamespace(
                    agent_id="a1",
                    name="A",
                    description="",
                    raw_card={},
                    status="active",
                )
            ]
        ),
        match_agents=AsyncMock(return_value=[]),
    )
    source = RepositoryRoomMembershipSeedSource(membership_store=store)
    conversation = ConversationFacade(
        repository=MagicMock(),
        message_repository=MagicMock(),
        agent_registry=registry,
        membership_source=source,
        id_factory=MagicMock(),
        now=MagicMock(),
    )
    rooms = ChatService()
    rooms.bind_facade(ChatFacade(conversation=conversation, repository=MagicMock()))
    deps = make_api_gateway_deps(
        agent_service=registry,
        agent_matcher=registry,
        agent_group_store=store,
        chat_rooms=rooms,
    )
    monkeypatch.setattr(app, "dependency_overrides", app.dependency_overrides.copy())
    app.dependency_overrides[get_api_gateway_deps] = lambda: deps
    for name, value in (
        (
            "client_registry",
            ClientService(store_with_requirement(required=False), auth_mode="mock"),
        ),
        ("owner_account", build_service(store=store_with_owner())),
    ):
        monkeypatch.setattr(app.state, name, value, raising=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://hybro.test/api/v1"
    ) as http:
        yield http


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/agents/discovery?group_id=team", None),
        ("GET", "/agents/groups", None),
        ("GET", "/agents/search?query=review&group_id=team", None),
        ("GET", "/agents/search?query=review", None),
        ("GET", "/agents/a1/profile", None),
        ("GET", "/agentGroups", None),
        ("GET", "/agentGroups/team", None),
        ("POST", "/agentGroups", {"name": "Team", "preset_key": "p"}),
        ("PUT", "/agentGroups/team", {"name": "New"}),
        ("DELETE", "/agentGroups/team", None),
        (
            "POST",
            "/rooms",
            {
                "room_name": "Room",
                "room_owner_name": "Owner",
                "membership_seed_input": "saved_group",
                "seed_group_id": "team",
            },
        ),
    ],
)
async def test_a_failed_group_read_is_a_logged_503(
    client, broken, caplog, method, path, body
):
    response = await client.request(method, path, json=body)

    assert response.status_code == 503, response.text
    assert response.json() == UNAVAILABLE
    [record] = [
        r
        for r in caplog.records
        if r.getMessage() == "agent_runtime_store_operation_failed"
    ]
    assert record.error_type == "ServerSelectionTimeoutError"
    assert SECRET not in caplog.text
    broken.insert_one.assert_not_awaited()
    broken.update_one.assert_not_awaited()
    broken.delete_one.assert_not_awaited()


async def test_an_unknown_group_stays_404(client):
    discovery = await client.get("/agents/discovery?group_id=nope")
    assert discovery.status_code == 404
    assert discovery.json()["detail"]["code"] == "NOT_FOUND"
    assert (await client.get("/agentGroups/nope")).json()["status_code"] == 404


async def test_someone_elses_group_stays_403(client):
    discovery = await client.get("/agents/discovery?group_id=foreign")
    assert discovery.status_code == 403
    assert discovery.json()["detail"]["code"] == "FORBIDDEN"
    assert (await client.get("/agentGroups/foreign")).json()["status_code"] == 403


async def test_an_owner_without_groups_gets_an_empty_list(client):
    network = await client.get("/agents/groups")
    assert (network.status_code, network.json()) == (200, {"groups": []})
    listed = (await client.get("/agentGroups")).json()
    assert listed["success"] is True
    assert {group["type"] for group in listed["groups"]} == {"builtin"}
