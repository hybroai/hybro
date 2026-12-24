"""Chat product operations: room settings, listing, membership, deletion."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from chat import ChatService
from common.dto import MembershipSeed, RoomInfo, RoomMembers
from common.errors import ExternalServiceError
from conversation import RoomDeletionService


def _file_lifecycle():
    return SimpleNamespace(
        begin_room_deletion=AsyncMock(return_value="deletion-1"),
        wait_for_room_writes=AsyncMock(return_value=True),
        set_deletion_phase=AsyncMock(return_value=True),
        delete_for_room=AsyncMock(return_value=0),
        delete_room_state=AsyncMock(return_value=True),
    )


@pytest.mark.asyncio
async def test_chat_service_delegated_methods_fail_before_bind():
    svc = ChatService()

    with pytest.raises(
        RuntimeError,
        match=r"ChatService\.bind_facade\(\) not called - startup incomplete",
    ):
        await svc.create_room(
            owner_id="owner",
            owner_name="Owner",
            room_name="Room",
            extend_info=None,
            membership_seed_input=None,
            room_agent_ids=None,
            seed_group_id=None,
            seed_all_current_agents=None,
        )


@pytest.mark.asyncio
async def test_chat_service_bind_facade_delegates_room_lifecycle_methods():
    svc = ChatService()
    facade = AsyncMock()
    facade.create_room.return_value = RoomInfo(
        conversation_id="r1",
        room_name="Room",
        owner_id="owner",
        owner_name="Owner",
        agent_ids=["a1"],
        agent_set={"a1": "Agent One"},
    )
    facade.get_room.return_value = facade.create_room.return_value
    facade.list_rooms_for_owner.return_value = [facade.create_room.return_value]
    facade.list_room_history_for_owner.return_value = [facade.create_room.return_value]
    facade.update_room.return_value = facade.create_room.return_value
    facade.get_room_owner.return_value = "owner"
    facade.delete_room.return_value = True

    members = RoomMembers(
        agent_set={"a1": "Agent One"},
        membership_origin="manual",
        membership_origin_status="manual",
    )
    resolve_members = AsyncMock(return_value=members)
    svc.bind_facade(facade)
    svc.bind_member_resolver(resolve_members)
    svc.bind_room_deletion(
        RoomDeletionService(
            room_lifecycle=facade,
            file_lifecycle=_file_lifecycle(),
            event_log=SimpleNamespace(delete_room=AsyncMock(return_value=0)),
        )
    )

    create_response = await svc.create_room(
        owner_id="owner",
        owner_name="Owner",
        room_name="Room",
        extend_info={"debateMode": True, "use_supervisor": True},
        membership_seed_input="manual",
        room_agent_ids=["a1"],
        seed_group_id=None,
        seed_all_current_agents=None,
    )
    inquiry_response = await svc.get_room("r1")
    list_response = await svc.list_rooms_for_owner("owner")
    history_response = await svc.list_room_history("owner")
    rename_response = await svc.rename_room("r1", "Renamed")
    delete_response = await svc.delete_room("r1", requesting_user_id="owner")

    assert create_response.success is True
    assert create_response.room.conversation_id == "r1"
    assert inquiry_response.room.room_agent_set == {"a1": "Agent One"}
    assert list_response.room_list[0].conversation_id == "r1"
    assert history_response.room_list[0].conversation_id == "r1"
    assert rename_response.success is True
    assert delete_response.success is True
    facade.create_room.assert_awaited_once()
    create_request = facade.create_room.await_args.args[0]
    assert create_request.extend_info == {"debateMode": True, "use_supervisor": True}
    assert create_request.membership == members
    seed = resolve_members.await_args.args[0]
    assert (seed.mode, list(seed.agent_ids)) == ("manual", ["a1"])
    facade.get_room.assert_awaited()
    facade.list_rooms_for_owner.assert_awaited_once_with("owner")
    facade.list_room_history_for_owner.assert_awaited_once_with("owner", limit=100)
    facade.update_room.assert_awaited_once_with("r1", {"room_name": "Renamed"})
    facade.delete_room.assert_awaited_once_with("r1", "owner")


async def _create(resolve_members, **fields):
    svc = ChatService()
    facade = AsyncMock()
    facade.create_room.return_value = RoomInfo(
        conversation_id="r1", room_name="Room", owner_id="owner"
    )
    svc.bind_facade(facade)
    svc.bind_member_resolver(resolve_members)
    response = await svc.create_room(
        **{
            "owner_id": "owner",
            "owner_name": "Owner",
            "room_name": "Room",
            "extend_info": None,
            "membership_seed_input": None,
            "room_agent_ids": None,
            "seed_group_id": None,
            "seed_all_current_agents": None,
            **fields,
        }
    )
    return response, facade


@pytest.mark.parametrize(
    ("fields", "seed"),
    [
        ({}, MembershipSeed(mode="manual")),
        (
            {"membership_seed_input": "manual", "room_agent_ids": ["a1"]},
            MembershipSeed(mode="manual", agent_ids=["a1"]),
        ),
        (
            {"membership_seed_input": "saved_group", "seed_group_id": "g1"},
            MembershipSeed(mode="saved_group", group_id="g1"),
        ),
        ({"seed_all_current_agents": True}, MembershipSeed(mode="all_current_agents")),
    ],
)
async def test_a_room_is_created_with_the_members_its_seed_resolves_to(fields, seed):
    members = RoomMembers(
        agent_set={"a1": "One"},
        membership_origin="manual",
        membership_origin_status="manual",
    )
    asked = []

    async def resolve_members(given):
        asked.append(given)
        return members

    response, facade = await _create(resolve_members, **fields)

    assert response.success is True
    [given] = asked
    assert (given.mode, given.group_id) == (seed.mode, seed.group_id)
    assert given.agent_ids == seed.agent_ids
    assert facade.create_room.await_args.args[0].membership == members


@pytest.mark.parametrize(
    ("failed", "status_code"),
    [
        (ExternalServiceError("Agent selection failed. Please try again."), 503),
        (ValueError("These agents are not available: a1"), 400),
        (ValueError("Saved group g1 not found"), 404),
        (ValueError("You do not have permission to use this saved group"), 403),
    ],
)
async def test_a_room_whose_members_are_refused_is_not_created(failed, status_code):
    response, facade = await _create(AsyncMock(side_effect=failed))

    assert response.success is False
    assert (response.status_code, response.error) == (status_code, str(failed))
    facade.create_room.assert_not_awaited()


@pytest.mark.asyncio
async def test_chat_service_room_setting_returns_room_metadata_only():
    svc = ChatService()
    facade = AsyncMock()
    facade.get_room.return_value = RoomInfo(
        conversation_id="r1",
        room_name="Room",
        owner_id="owner",
        owner_name="Owner",
    )
    svc.bind_facade(facade)

    response = await svc.get_room("r1")

    assert response.success is True
    assert response.active_runs is None
    facade.get_room.assert_awaited_once_with("r1")


@pytest.mark.asyncio
async def test_delete_room_does_not_cleanup_when_requester_is_not_owner():
    svc = ChatService()
    facade = AsyncMock()
    facade.get_room_owner.return_value = "owner"
    facade.delete_room.return_value = True
    svc.bind_facade(facade)
    svc.bind_room_deletion(
        RoomDeletionService(
            room_lifecycle=facade,
            file_lifecycle=_file_lifecycle(),
            event_log=SimpleNamespace(delete_room=AsyncMock(return_value=0)),
        )
    )

    response = await svc.delete_room("r1", requesting_user_id="intruder")

    assert response.success is False
    assert response.status_code == 403
    assert response.error == "Forbidden"
    facade.delete_room.assert_not_awaited()


@pytest.mark.asyncio
async def test_room_response_passes_stored_membership_status_through():
    svc = ChatService()
    facade = AsyncMock()
    facade.get_room.return_value = RoomInfo(
        conversation_id="r1",
        room_name="Room",
        owner_id="owner",
        membership_origin="saved_group",
        membership_origin_status="seeded_edited",
    )
    svc.bind_facade(facade)

    response = await svc.get_room("r1")

    assert response.room.membership_origin_status == "seeded_edited"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("call", "error", "status_code"),
    [
        (
            lambda svc: svc.create_room(
                owner_id="owner",
                owner_name="Owner",
                room_name=None,
                extend_info=None,
                membership_seed_input=None,
                room_agent_ids=None,
                seed_group_id=None,
                seed_all_current_agents=None,
            ),
            "Room name is required",
            400,
        ),
        (
            lambda svc: svc.create_room(
                owner_id="owner",
                owner_name=None,
                room_name="Room",
                extend_info=None,
                membership_seed_input=None,
                room_agent_ids=None,
                seed_group_id=None,
                seed_all_current_agents=None,
            ),
            "Room owner name is required",
            400,
        ),
        (
            lambda svc: svc.update_history_fields("r1", is_pinned=None, pin_order=None),
            "No history fields supplied",
            400,
        ),
    ],
)
async def test_room_operations_reject_missing_inputs(call, error, status_code):
    svc = ChatService()
    svc.bind_facade(AsyncMock())

    response = await call(svc)

    assert response.success is False
    assert response.error == error
    assert response.status_code == status_code


@pytest.mark.asyncio
async def test_rename_maps_facade_errors_through_the_room_error_envelope():
    svc = ChatService()
    facade = AsyncMock()
    facade.update_room.side_effect = ValueError("Access denied for room")
    svc.bind_facade(facade)

    response = await svc.rename_room("r1", "Renamed")

    assert response.success is False
    assert response.status_code == 403
    assert response.conversation_id == "r1"


@pytest.mark.asyncio
async def test_unpinning_clears_pin_order():
    svc = ChatService()
    facade = AsyncMock()
    facade.update_room.return_value = RoomInfo(
        conversation_id="r1", room_name="Room", owner_id="owner"
    )
    svc.bind_facade(facade)

    response = await svc.update_history_fields("r1", is_pinned=False, pin_order=None)

    assert response.success is True
    facade.update_room.assert_awaited_once_with(
        "r1", {"is_pinned": False, "pin_order": None}
    )


def test_missing_required_bindings_reports_each_unbound_dependency():
    svc = ChatService()
    assert svc.missing_required_bindings() == [
        "facade",
        "member_resolver",
        "room_deletion",
        "message_reader",
    ]

    svc.bind_facade(object())
    svc.bind_member_resolver(object())
    svc.bind_room_deletion(object())
    assert svc.missing_required_bindings() == ["message_reader"]

    svc.bind_message_reader(object())
    assert svc.missing_required_bindings() == []

    # A new lifespan's orchestrator resolves members, never the last one's.
    svc.reset_bindings()
    assert "member_resolver" in svc.missing_required_bindings()
