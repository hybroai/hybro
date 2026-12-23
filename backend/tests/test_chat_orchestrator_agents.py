"""The one agent lookup of a chat send and of a new room."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx
import pytest

from chat.orchestrator import agents
from chat.orchestrator.agents import AgentLookup, ScopeRefusal
from chat.orchestrator.client import ClientApi
from common.dto import MembershipSeed, RoomInfo, RoomMembers
from common.dto.execution import (
    AgentScopeInput,
    AllAgentsScope,
    MentionAgentScope,
    RoomDefaultAgentScope,
    SavedGroupAgentScope,
)
from common.errors import ExternalServiceError
from models.agent_network import AgentDiscoveryResponse
from tests._chat_orchestrator_helpers import events, five_second_limit  # noqa: F401
from tests._chat_turn_harness import agent
from tests.test_chat_orchestrator_client import (
    ORIGIN,
    PREFIX,
    TOKEN,
    Server,
    coded,
    ok,
)

GROUP = SavedGroupAgentScope(source="saved_group", group_id="group-1")
ALL = AllAgentsScope(source="all_agents")
ROOM_DEFAULT = RoomDefaultAgentScope(source="room_default")
FAILED = "Agent selection failed. Please try again."


def listed(*names: str) -> httpx.Response:
    """A discovery answer: ``id`` or ``id=Name`` each."""

    found = []
    for item in names:
        agent_id, _, name = item.partition("=")
        found.append(agent(agent_id, name=name or None))
    return ok(AgentDiscoveryResponse(agents=found).model_dump(mode="json"))


def groups(**names: str) -> httpx.Response:
    return ok(
        {
            "groups": [
                {"group_id": group_id.replace("_", "-"), "name": name, "agent_count": 1}
                for group_id, name in names.items()
            ]
        }
    )


def room(*agent_ids: str) -> RoomInfo:
    return RoomInfo(
        conversation_id="room-1",
        room_name="Room",
        owner_id="owner-1",
        agent_ids=list(agent_ids),
        agent_set={agent_id: agent_id for agent_id in agent_ids},
    )


class Scripted:
    """The lookup over a real client whose server answers ``responses``."""

    def __init__(self, *responses: Any) -> None:
        self.server = Server(*responses)
        self.client = ClientApi(
            origin=ORIGIN,
            api_prefix=PREFIX,
            token=TOKEN,
            transport=httpx.MockTransport(self.server),
        )
        self.lookup = AgentLookup(self.client)

    @property
    def calls(self) -> list[str]:
        return [
            str(request.url).removeprefix(ORIGIN + PREFIX)
            for request in self.server.requests
        ]

    async def send(self, scope: AgentScopeInput, in_room: RoomInfo | None = None):
        return await self.lookup.for_send(
            scope, in_room or room("agent-a"), client_request_id="request-1"
        )

    async def members(self, mode: str, **fields: Any) -> RoomMembers:
        return await self.lookup.resolve_members(
            MembershipSeed(mode=mode, **fields)  # type: ignore[arg-type]
        )


# What the client makes of a core that does not answer the question.
FAILURES = {
    "a core that is down": httpx.ConnectError("refused"),
    "saved groups unavailable": coded(503, "agent_groups_unavailable"),
    "an internal error": httpx.Response(500, text="Internal Server Error"),
    "a refused token": httpx.Response(401, json={"detail": "Unauthorized"}),
    "a 404 of another program": httpx.Response(404, text="nginx"),
    "a 403 of another program": httpx.Response(403, text="nginx"),
    "a 200 of another program": ok({"hello": "world"}),
}


@pytest.fixture(params=FAILURES)
def failure(request, monkeypatch):
    # No retry fits, so each case ends at once.
    monkeypatch.setattr(agents, "LOOKUP_SECONDS", 0.2)
    return FAILURES[request.param]


# -- a send --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("scope", "call"),
    [
        (ROOM_DEFAULT, "/agents/discovery"),
        (ALL, "/agents/discovery"),
        (
            MentionAgentScope(source="mention", agent_ids=["agent-a"]),
            "/agents/discovery",
        ),
        (GROUP, "/agents/discovery?group_id=group-1"),
    ],
)
async def test_a_send_gets_the_listing_with_one_request(scope, call):
    core = Scripted(listed("agent-a", "agent-b"))

    listing = await core.send(scope)

    assert [found.agent_id for found in listing.agents] == ["agent-a", "agent-b"]
    assert core.calls == [call]


async def test_a_mention_that_is_not_listed_is_refused():
    core = Scripted(listed("agent-a"))
    scope = MentionAgentScope(
        source="mention", agent_ids=["agent-x", "agent-a", "agent-y", "agent-x"]
    )

    assert await core.send(scope) == ScopeRefusal(
        400,
        "Invalid or unauthorized selected candidate targets: agent-x, agent-y",
        "unauthorized_candidate_scope",
    )


@pytest.mark.parametrize(
    "answer",
    [
        coded(404, "NOT_FOUND"),
        coded(422, "VALIDATION"),
        httpx.Response(422, json={"detail": [{"loc": ["query", "group_id"]}]}),
    ],
)
async def test_an_unknown_group_is_refused(answer, caplog):
    assert await Scripted(answer).send(GROUP) == ScopeRefusal(
        404,
        "The selected agent group no longer exists. Please choose a different group.",
        "group_not_usable",
    )
    assert events(caplog, "chat_agent_lookup_failed") == []


async def test_someone_elses_group_is_refused():
    assert await Scripted(coded(403, "FORBIDDEN")).send(GROUP) == ScopeRefusal(
        403, "You do not have permission to use this saved group"
    )


async def test_a_group_without_available_agents_is_refused():
    assert await Scripted(listed()).send(GROUP) == ScopeRefusal(
        400, "The selected agent group has no available agents.", "empty_scope"
    )


async def test_a_room_without_agents_is_refused_without_a_lookup():
    core = Scripted(listed("agent-a"))

    assert await core.send(ROOM_DEFAULT, room()) == ScopeRefusal(
        400,
        "This room has no agents. Add agents before sending a message.",
        "empty_scope",
    )
    assert core.calls == []


@pytest.mark.parametrize("scope", [ROOM_DEFAULT, ALL])
async def test_an_empty_listing_is_left_to_the_turn(scope):
    listing = await Scripted(listed()).send(scope)

    assert listing.agents == []


# -- a failed lookup -----------------------------------------------------------------


async def test_a_failed_lookup_of_a_send_raises_and_is_logged(failure, caplog):
    with pytest.raises(ExternalServiceError) as raised:
        await Scripted(failure).send(GROUP)

    assert raised.value.message == FAILED
    (record,) = events(caplog, "chat_agent_lookup_failed")
    assert record.levelno == logging.WARNING
    assert record.error_class.startswith("ClientApi")
    assert record.room_id == "room-1"
    assert record.client_request_id == "request-1"
    assert TOKEN not in caplog.text


async def test_the_log_of_a_failed_lookup_has_its_status_and_no_free_text(
    monkeypatch, caplog
):
    monkeypatch.setattr(agents, "LOOKUP_SECONDS", 0.2)
    core = Scripted(coded(503, "agent_groups_unavailable"))

    with pytest.raises(ExternalServiceError):
        await core.lookup.for_send(
            GROUP, room("agent-a"), client_request_id="my secret words"
        )

    (record,) = events(caplog, "chat_agent_lookup_failed")
    assert (record.status, record.client_request_id) == (503, "invalid")
    assert "secret" not in caplog.text


async def test_a_lookup_that_hangs_is_cut(monkeypatch, caplog):
    assert agents.LOOKUP_SECONDS == 5.0
    monkeypatch.setattr(agents, "LOOKUP_SECONDS", 0.05)
    cut = asyncio.Event()

    async def hang(request):
        try:
            await asyncio.Event().wait()
        finally:
            cut.set()

    with pytest.raises(ExternalServiceError):
        await Scripted(hang).send(ALL)

    assert cut.is_set()
    (record,) = events(caplog, "chat_agent_lookup_failed")
    assert (record.error_class, record.status) == ("TimeoutError", None)


async def test_the_limit_covers_both_calls_of_a_group_room(monkeypatch):
    monkeypatch.setattr(agents, "LOOKUP_SECONDS", 0.2)

    async def slow_listing(request):
        await asyncio.sleep(0.15)
        return listed("agent-a")

    async def slow_groups(request):
        await asyncio.sleep(0.15)
        return groups(group_1="Research")

    with pytest.raises(ExternalServiceError):
        await Scripted(slow_listing, slow_groups).members(
            "saved_group", group_id="group-1"
        )


async def test_a_canceled_lookup_stays_canceled(caplog):
    async def hang(request):
        await asyncio.Event().wait()

    running = asyncio.create_task(Scripted(hang).send(ALL))
    await asyncio.sleep(0.01)
    running.cancel()

    with pytest.raises(asyncio.CancelledError):
        await running
    assert events(caplog, "chat_agent_lookup_failed") == []


# -- a new room ----------------------------------------------------------------------


async def test_a_manual_room_takes_the_listed_names_in_the_order_asked():
    core = Scripted(listed("agent-a=Atlas", "agent-b=Borg", "agent-c"))

    members = await core.members("manual", agent_ids=["agent-b", "agent-a"])

    assert list(members.agent_set.items()) == [
        ("agent-b", "Borg"),
        ("agent-a", "Atlas"),
    ]
    assert members == RoomMembers(
        agent_set={"agent-b": "Borg", "agent-a": "Atlas"},
        membership_origin="manual",
        membership_origin_status="manual",
    )
    assert core.calls == ["/agents/discovery"]


@pytest.mark.parametrize("agent_ids", [None, []])
async def test_a_manual_room_without_agents_needs_no_lookup(agent_ids):
    core = Scripted(httpx.ConnectError("refused"))

    members = await core.members("manual", agent_ids=agent_ids)

    assert members.agent_set == {}
    assert core.calls == []


async def test_a_manual_room_with_an_unlisted_agent_is_refused():
    with pytest.raises(ValueError) as refused:
        await Scripted(listed("agent-a")).members(
            "manual", agent_ids=["agent-x", "agent-a", "agent-y"]
        )

    assert str(refused.value) == "These agents are not available: agent-x, agent-y"


async def test_a_group_room_takes_the_groups_listing_and_name():
    core = Scripted(
        listed("agent-b=Borg", "agent-a=Atlas"),
        groups(group_0="Other", group_1="Research"),
    )

    members = await core.members("saved_group", group_id="group-1")

    assert list(members.agent_set) == ["agent-b", "agent-a"]
    assert members == RoomMembers(
        agent_set={"agent-b": "Borg", "agent-a": "Atlas"},
        membership_origin="saved_group",
        membership_origin_status="seeded_never_edited",
        source_group_id="group-1",
        source_group_name="Research",
    )
    assert core.calls == ["/agents/discovery?group_id=group-1", "/agents/groups"]


async def test_a_group_room_without_a_group_id_is_refused_without_a_lookup():
    core = Scripted(listed("agent-a"))

    with pytest.raises(ValueError, match="group_id is required"):
        await core.members("saved_group")

    assert core.calls == []


@pytest.mark.parametrize(
    ("answers", "text"),
    [
        ([coded(404, "NOT_FOUND")], "Saved group group-1 not found"),
        ([coded(422, "VALIDATION")], "Saved group group-1 not found"),
        (
            [listed("agent-a"), groups(group_0="Other")],
            "Saved group group-1 not found",
        ),
        (
            [coded(403, "FORBIDDEN")],
            "You do not have permission to use this saved group",
        ),
    ],
)
async def test_a_group_room_refusals(answers, text):
    with pytest.raises(ValueError) as refused:
        await Scripted(*answers).members("saved_group", group_id="group-1")

    assert str(refused.value) == text


async def test_a_room_of_all_agents_takes_the_listing():
    core = Scripted(listed("agent-b=Borg", "agent-a=Atlas"))

    members = await core.members("all_current_agents")

    assert list(members.agent_set) == ["agent-b", "agent-a"]
    assert members == RoomMembers(
        agent_set={"agent-b": "Borg", "agent-a": "Atlas"},
        membership_origin="all_current_agents",
        membership_origin_status="seeded_never_edited",
    )
    assert core.calls == ["/agents/discovery"]


async def test_a_failed_lookup_of_a_new_room_raises_and_is_logged(failure, caplog):
    with pytest.raises(ExternalServiceError) as raised:
        await Scripted(failure).members("all_current_agents")

    assert raised.value.message == FAILED
    (record,) = events(caplog, "chat_agent_lookup_failed")
    assert not hasattr(record, "client_request_id")


async def test_a_failed_read_of_the_groups_name_raises(failure):
    with pytest.raises(ExternalServiceError):
        await Scripted(listed("agent-a"), failure).members(
            "saved_group", group_id="group-1"
        )
