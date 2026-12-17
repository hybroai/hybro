from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field

from agent.protocols import AgentSuggestionService, serialize_agent_suggestion_result
from api_gateway.dependencies import (
    get_agent_selection_service,
    get_chat_orchestrator,
    get_chat_rooms,
    get_execution_engine,
    get_room_store,
)
from api_gateway.errors import require_chat_room
from api_gateway.owner_session import get_current_user
from api_gateway.registry import mark_declared_owner as _mark_declared_owner
from chat.protocols import ChatOrchestratorPort, ChatRooms
from common.auth import ClerkUser
from common.dto import ExecutionRequest, RunInfo
from common.idempotency import (
    MAX_CLIENT_REQUEST_ID_LENGTH,
    normalize_client_request_id,
)
from common.observability import events as E
from common.observability import log_id
from common.protocols import ExecutionEngine, RoomRouteReader
from common.utils.logger import get_logger
from models.file_upload import MAX_ATTACHMENT_REFS_PER_REQUEST
from models.response import (
    ActiveRunRef,
    RoomCenterActiveRunsResponse,
    RoomCenterUserMessageResponse,
    RoomHistoryItem,
    RoomHistoryResponse,
)

router = APIRouter()
logger = get_logger(__name__)

AGENT_SUGGESTION_FAILED_DETAIL = "Agent suggestion failed."


class RoomHistoryUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=80)
    is_pinned: bool | None = None


class PinnedRoomOrderUpdate(BaseModel):
    conversation_ids: list[str] = Field(max_length=100)


class CreateRoomBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    room_name: str | None = None
    room_owner_name: str | None = None
    extend_info: dict | None = None
    membership_seed_input: (
        Literal["manual", "saved_group", "all_current_agents"] | None
    ) = None
    room_agent_ids: list[str] | None = None
    seed_group_id: str | None = None
    seed_all_current_agents: bool | None = None


class AgentSuggestionBody(BaseModel):
    message_text: str = ""
    top_k: int = 3


def _run_info_to_active_run_ref(run: RunInfo) -> ActiveRunRef:
    return ActiveRunRef(
        state=str(getattr(run.state, "value", run.state)),
        trigger_message_id=run.trigger_message_id,
        agent_id=run.agent_id,
        updated_at=run.updated_at,
    )


def _message_text_len(message: dict | None) -> int:
    if not isinstance(message, dict):
        return 0
    message_content = message.get("message_content")
    if isinstance(message_content, dict):
        text = message_content.get("message_text")
    else:
        text = message.get("message_text")
    return len(text) if isinstance(text, str) else 0


def _raise_room_error(response) -> None:
    if response.success:
        return
    raise HTTPException(
        status_code=response.status_code or 500,
        detail=response.error or "Room operation failed",
    )


async def _active_run_refs_for_room(
    conversation_id: str,
    engine: ExecutionEngine,
    orchestrator: ChatOrchestratorPort,
) -> list[ActiveRunRef]:
    """The room's open chat turn, then its open Runs (a pre-switch chat Run, a
    Session room's). Each read that fails is logged and reads as empty."""
    try:
        turns = await orchestrator.active_turns([conversation_id])
    except Exception as exc:
        logger.emit(
            E.ACTIVE_RUN_LOOKUP_FAILED,
            conversation_id=log_id(conversation_id),
            error_class=type(exc).__name__,
        )
        turns = []
    try:
        runs = await engine.get_runs_for_room(conversation_id)
    except Exception as exc:
        logger.emit(
            E.ACTIVE_RUN_LOOKUP_FAILED, exc=exc, conversation_id=conversation_id
        )
        runs = []
    return [_run_info_to_active_run_ref(run) for run in [*turns, *runs]]


def _extract_attachments(request_data: dict, message: dict | None):
    """Extract attachment info from both top-level and inline sources.

    Returns (attachments_list_or_None, inline_file_ids_or_None, error_response_or_None).
    If error_response is not None, the caller should return it immediately.
    """
    attachments = request_data.get("attachments")

    msg_content = (message if isinstance(message, dict) else {}).get("message_content")
    msg_content = msg_content if isinstance(msg_content, dict) else {}
    raw_inline_attachments = msg_content.pop("attachments", None)

    top_level_count = len(attachments) if isinstance(attachments, list) else 0
    inline_count = (
        len(raw_inline_attachments) if isinstance(raw_inline_attachments, list) else 0
    )
    if top_level_count + inline_count > MAX_ATTACHMENT_REFS_PER_REQUEST:
        return (
            None,
            None,
            RoomCenterUserMessageResponse(
                message_id=None,
                message=None,
                success=False,
                error=(
                    f"Too many attachment references ({top_level_count + inline_count}); "
                    f"maximum {MAX_ATTACHMENT_REFS_PER_REQUEST} per request"
                ),
                status_code=400,
            ),
        )

    inline_file_ids: list[str] = []
    if raw_inline_attachments and isinstance(raw_inline_attachments, list):
        for item in raw_inline_attachments:
            fid = item.get("file_id") if isinstance(item, dict) else None
            if fid and isinstance(fid, str):
                inline_file_ids.append(fid)

    return attachments, inline_file_ids or None, None


async def verify_room_ownership(
    conversation_id: str,
    user: ClerkUser,
    store: RoomRouteReader,
) -> None:
    """
    Verify that the current user owns the specified room.
    Raises HTTPException if the room doesn't exist or user is not the owner.
    """
    await _get_verified_room(conversation_id, user, store)


async def _get_verified_room(
    conversation_id: str,
    user: ClerkUser,
    store: RoomRouteReader,
):
    if not conversation_id:
        raise HTTPException(status_code=400, detail="conversation_id is required")

    room = await store.get_room_by_room_id(conversation_id)

    if not room:
        raise HTTPException(status_code=404, detail="Room not found")

    if room.room_owner_id != user.user_id:
        raise HTTPException(
            status_code=403, detail="You do not have permission to access this room"
        )

    return room


async def _persist_room_mode_if_changed(
    *,
    conversation_id: str,
    room,
    mode: str,
    rooms: ChatRooms,
) -> None:
    room_extend_info = getattr(room, "extend_info", None)
    extend_info = room_extend_info if isinstance(room_extend_info, dict) else {}
    current_uses_supervisor = extend_info.get("use_supervisor") is not False
    requested_uses_supervisor = mode == "supervisor"
    if current_uses_supervisor == requested_uses_supervisor:
        return

    updated = await rooms.update_room_default_mode(
        conversation_id,
        use_supervisor=requested_uses_supervisor,
    )
    if not updated:
        raise HTTPException(
            status_code=500,
            detail="Failed to persist the room execution mode",
        )


@router.post("/rooms")
async def create_new_room(
    payload: CreateRoomBody,
    user: ClerkUser = Depends(get_current_user),
    rooms: ChatRooms = Depends(get_chat_rooms),
):
    return await rooms.create_room(
        owner_id=user.user_id,
        owner_name=payload.room_owner_name,
        room_name=payload.room_name,
        extend_info=payload.extend_info,
        membership_seed_input=payload.membership_seed_input,
        room_agent_ids=payload.room_agent_ids,
        seed_group_id=payload.seed_group_id,
        seed_all_current_agents=payload.seed_all_current_agents,
    )


@router.get("/rooms/{conversation_id}")
async def inquiry_room_setting(
    conversation_id: str,
    user: ClerkUser = Depends(get_current_user),
    store: RoomRouteReader = Depends(get_room_store),
    engine: ExecutionEngine = Depends(get_execution_engine),
    orchestrator: ChatOrchestratorPort = Depends(get_chat_orchestrator),
    rooms: ChatRooms = Depends(get_chat_rooms),
):
    """Get room settings - PROTECTED (requires room ownership)"""
    # Verify user owns the room
    await verify_room_ownership(conversation_id, user, store)

    response = await rooms.get_room(conversation_id)
    if response.success and conversation_id:
        response.active_runs = await _active_run_refs_for_room(
            conversation_id, engine, orchestrator
        )
    return response


@router.get("/rooms/{conversation_id}/active-runs")
async def inquiry_active_runs(
    conversation_id: str,
    user: ClerkUser = Depends(get_current_user),
    store: RoomRouteReader = Depends(get_room_store),
    engine: ExecutionEngine = Depends(get_execution_engine),
    orchestrator: ChatOrchestratorPort = Depends(get_chat_orchestrator),
):
    """List a room's open chat turn and non-terminal orchestration runs — same
    auth as room settings."""
    await verify_room_ownership(conversation_id, user, store)

    return RoomCenterActiveRunsResponse(
        conversation_id=conversation_id,
        active_runs=await _active_run_refs_for_room(
            conversation_id, engine, orchestrator
        ),
        success=True,
        error=None,
        status_code=200,
    )


@router.get("/rooms", response_model=RoomHistoryResponse)
async def get_room_history(
    user: ClerkUser = Depends(get_current_user),
    engine: ExecutionEngine = Depends(get_execution_engine),
    orchestrator: ChatOrchestratorPort = Depends(get_chat_orchestrator),
    rooms: ChatRooms = Depends(get_chat_rooms),
):
    response = await rooms.list_room_history(user.user_id)
    _raise_room_error(response)
    history = list(response.room_list or [])
    room_ids = [room.conversation_id for room in history if room.conversation_id]
    latest_runs = dict(await engine.get_latest_runs_for_rooms(room_ids))
    try:
        turns = await orchestrator.active_turns(room_ids)
    except Exception as exc:
        logger.emit(
            E.ACTIVE_TURNS_LOOKUP_FAILED,
            error_class=type(exc).__name__,
            room_count=len(room_ids),
        )
        turns = []
    # A room's open chat turn wins over its latest Run.
    latest_runs.update({turn.conversation_id: turn for turn in turns})
    allowed_statuses = {"queued", "processing", "awaiting_input"}
    items = []
    for room in history:
        if not room.conversation_id:
            continue
        run = latest_runs.get(room.conversation_id)
        state = str(
            getattr(getattr(run, "state", None), "value", getattr(run, "state", ""))
        )
        status = state if state in allowed_statuses else "idle"
        items.append(
            RoomHistoryItem(
                conversation_id=room.conversation_id,
                title=room.room_name or "Unnamed Room",
                last_activity_at=room.last_activity_at or room.room_created_at,
                is_pinned=room.is_pinned,
                pin_order=room.pin_order,
                status=status,
            )
        )
    return RoomHistoryResponse(items=items)


@router.patch("/rooms/{conversation_id}", response_model=RoomHistoryItem)
async def update_room_history_item(
    conversation_id: str,
    payload: RoomHistoryUpdate,
    user: ClerkUser = Depends(get_current_user),
    store: RoomRouteReader = Depends(get_room_store),
    rooms: ChatRooms = Depends(get_chat_rooms),
):
    room = await _get_verified_room(conversation_id, user, store)
    require_chat_room(room)
    if payload.title is None and payload.is_pinned is None:
        raise HTTPException(status_code=400, detail="No history fields supplied")
    if payload.title is not None:
        title = payload.title.strip()
        if not title:
            raise HTTPException(status_code=400, detail="Room title cannot be empty")
        response = await rooms.rename_room(conversation_id, title)
        _raise_room_error(response)
        room = response.room or room
    if payload.is_pinned is not None:
        pin_order = None
        if payload.is_pinned:
            listed = await rooms.list_rooms_for_owner(user.user_id)
            _raise_room_error(listed)
            pinned_rooms = [r for r in listed.room_list or [] if r.is_pinned]
            if len(pinned_rooms) >= 100:
                raise HTTPException(
                    status_code=409,
                    detail="At most 100 conversations can be pinned",
                )
            pin_order = float(1 + max([r.pin_order or 0 for r in pinned_rooms] or [0]))
        response = await rooms.update_history_fields(
            conversation_id,
            is_pinned=payload.is_pinned,
            pin_order=pin_order,
        )
        _raise_room_error(response)
        room = response.room or room
    return RoomHistoryItem(
        conversation_id=conversation_id,
        title=room.room_name or "Unnamed Room",
        last_activity_at=room.last_activity_at or room.room_created_at,
        is_pinned=room.is_pinned,
        pin_order=room.pin_order,
        status="idle",
    )


@router.put("/rooms/pinned-order")
async def reorder_pinned_rooms(
    payload: PinnedRoomOrderUpdate,
    user: ClerkUser = Depends(get_current_user),
    store: RoomRouteReader = Depends(get_room_store),
    rooms: ChatRooms = Depends(get_chat_rooms),
):
    if len(payload.conversation_ids) != len(set(payload.conversation_ids)):
        raise HTTPException(
            status_code=400, detail="Duplicate room ids are not allowed"
        )

    listed = await rooms.list_rooms_for_owner(user.user_id)
    _raise_room_error(listed)
    pinned_room_ids = {
        room.conversation_id
        for room in listed.room_list or []
        if room.is_pinned and room.conversation_id
    }
    if set(payload.conversation_ids) != pinned_room_ids:
        raise HTTPException(
            status_code=409,
            detail="Pinned order must include every pinned room exactly once",
        )

    for conversation_id in payload.conversation_ids:
        room = await _get_verified_room(conversation_id, user, store)
        require_chat_room(room)
        if not room.is_pinned:
            raise HTTPException(
                status_code=409, detail="Only pinned rooms can be reordered"
            )
    for index, conversation_id in enumerate(payload.conversation_ids):
        response = await rooms.update_history_fields(
            conversation_id,
            is_pinned=True,
            pin_order=float(index + 1),
        )
        _raise_room_error(response)
    return {"success": True}


@router.delete("/rooms/{conversation_id}")
async def delete_room_history_item(
    conversation_id: str,
    user: ClerkUser = Depends(get_current_user),
    store: RoomRouteReader = Depends(get_room_store),
    rooms: ChatRooms = Depends(get_chat_rooms),
):
    room = await _get_verified_room(conversation_id, user, store)
    require_chat_room(room)
    response = await rooms.delete_room(conversation_id, requesting_user_id=user.user_id)
    _raise_room_error(response)
    return {"success": True}


@router.get(
    "/rooms/{conversation_id}/agent-calls/{run_id}/{public_call_id}/detail",
    response_model=None,
)
async def get_canonical_agent_call_detail(
    conversation_id: str,
    run_id: str,
    public_call_id: str,
    request: Request,
    user: ClerkUser = Depends(get_current_user),
    store: RoomRouteReader = Depends(get_room_store),
):
    """Return authenticated private Tool output by opaque canonical identity."""

    await verify_room_ownership(conversation_id, user, store)
    if not public_call_id.startswith("inv_"):
        raise HTTPException(status_code=404, detail="Agent call output not found")
    reader = getattr(request.app.state, "canonical_agent_call_detail_reader", None)
    if reader is None:
        raise HTTPException(status_code=503, detail="Agent call detail is unavailable")
    detail = await reader.get(
        conversation_id=conversation_id,
        run_id=run_id,
        public_call_id=public_call_id,
    )
    if detail is None:
        raise HTTPException(status_code=404, detail="Agent call output not found")
    return detail


@router.get("/rooms/{conversation_id}/messages")
async def inquiry_room_messages(
    conversation_id: str,
    limit: int | None = None,
    cursor: str | None = None,
    user: ClerkUser = Depends(get_current_user),
    store: RoomRouteReader = Depends(get_room_store),
    rooms: ChatRooms = Depends(get_chat_rooms),
):
    """Read room messages - PROTECTED (requires room ownership)"""

    # Authorization precedes cursor and limit-range validation so an invalid
    # cursor cannot reveal whether another user's room has timeline data. A
    # non-integer limit is rejected by FastAPI first; that reveals nothing.
    await verify_room_ownership(conversation_id, user, store)

    return await rooms.read_messages(conversation_id, limit=limit, cursor=cursor)


@router.post("/rooms/{conversation_id}/messages")
async def send_message(
    conversation_id: str,
    request: Request,
    user: ClerkUser = Depends(get_current_user),
    store: RoomRouteReader = Depends(get_room_store),
    orchestrator: ChatOrchestratorPort = Depends(get_chat_orchestrator),
    rooms: ChatRooms = Depends(get_chat_rooms),
) -> RoomCenterUserMessageResponse:
    """Send message to room - PROTECTED (requires room ownership)

    This endpoint:
    1. Checks the body and the room, as before the bundled orchestrator
    2. Persists a changed request mode as the room's next-message default
    3. Hands the send to the bundled orchestrator's ``accept``, which stores
       the user message and starts its turn, or refuses it

    The mode write completes before a successful acknowledgement is returned.
    """
    request_data = await request.json()
    message = request_data.get("message")
    client_request_id = request_data.get("client_request_id")
    mode = request_data.get("mode")
    if mode not in {"direct", "supervisor"}:
        return RoomCenterUserMessageResponse(
            message_id=None,
            message=None,
            success=False,
            error="mode is required and must be one of: direct, supervisor",
            status_code=400,
        )

    if not isinstance(client_request_id, str) or not client_request_id.strip():
        return RoomCenterUserMessageResponse(
            message_id=None,
            message=None,
            success=False,
            error="client_request_id is required",
            status_code=400,
        )
    client_request_id = normalize_client_request_id(client_request_id)
    if len(client_request_id) > MAX_CLIENT_REQUEST_ID_LENGTH:
        return RoomCenterUserMessageResponse(
            message_id=None,
            message=None,
            success=False,
            error=(
                "client_request_id exceeds maximum length of "
                f"{MAX_CLIENT_REQUEST_ID_LENGTH} characters"
            ),
            status_code=400,
        )

    raw_scope = request_data.get("agent_scope")
    if not isinstance(raw_scope, dict):
        return RoomCenterUserMessageResponse(
            message_id=None,
            message=None,
            success=False,
            error="agent_scope is required",
            status_code=400,
        )
    source = raw_scope.get("source")
    if source not in {"mention", "room_default", "all_agents", "saved_group"}:
        return RoomCenterUserMessageResponse(
            message_id=None,
            message=None,
            success=False,
            error=(
                "agent_scope.source must be one of: mention, room_default, "
                "all_agents, saved_group"
            ),
            status_code=400,
        )

    normalized_scope: dict[str, object] = {"source": source}
    if source == "mention":
        if set(raw_scope) != {"source", "agent_ids"}:
            return RoomCenterUserMessageResponse(
                message_id=None,
                message=None,
                success=False,
                error="mention agent_scope accepts only source and agent_ids",
                status_code=400,
            )
        raw_agent_ids = raw_scope.get("agent_ids")
        if (
            not isinstance(raw_agent_ids, list)
            or not raw_agent_ids
            or not all(
                isinstance(agent_id, str) and agent_id.strip()
                for agent_id in raw_agent_ids
            )
        ):
            return RoomCenterUserMessageResponse(
                message_id=None,
                message=None,
                success=False,
                error="mention agent_scope.agent_ids must be a non-empty string list",
                status_code=400,
            )
        normalized_scope["agent_ids"] = list(
            dict.fromkeys(agent_id.strip() for agent_id in raw_agent_ids)
        )
    elif source == "saved_group":
        if set(raw_scope) != {"source", "group_id"}:
            return RoomCenterUserMessageResponse(
                message_id=None,
                message=None,
                success=False,
                error="saved_group agent_scope accepts only source and group_id",
                status_code=400,
            )
        group_id = raw_scope.get("group_id")
        if not isinstance(group_id, str) or not group_id.strip():
            return RoomCenterUserMessageResponse(
                message_id=None,
                message=None,
                success=False,
                error="saved_group agent_scope.group_id is required",
                status_code=400,
            )
        normalized_group_id = group_id.strip()
        if normalized_group_id in {"room_team", "all_agents"}:
            return RoomCenterUserMessageResponse(
                message_id=None,
                message=None,
                success=False,
                error="saved_group agent_scope.group_id cannot be reserved",
                status_code=400,
            )
        normalized_scope["group_id"] = normalized_group_id
    elif set(raw_scope) != {"source"}:
        return RoomCenterUserMessageResponse(
            message_id=None,
            message=None,
            success=False,
            error=f"{source} agent_scope accepts only source",
            status_code=400,
        )

    room = await _get_verified_room(conversation_id, user, store)
    require_chat_room(room)
    mentioned_agent_ids = normalized_scope.get("agent_ids")
    attachments, inline_file_ids, err = _extract_attachments(request_data, message)
    if err is not None:
        return err

    logger.emit(
        E.GATEWAY_SEND_MESSAGE_RECEIVED,
        conversation_id=conversation_id,
        client_request_id=client_request_id,
        mode=mode,
        scope_source=source,
        scope_size=len(mentioned_agent_ids or []),
        attachment_count=len(attachments or []),
        inline_file_count=len(inline_file_ids or []),
        message_length=_message_text_len(message),
    )

    related_message_id = ""
    if isinstance(message, dict):
        related_message_id = message.get("related_message_id") or ""

    execution_request = ExecutionRequest(
        conversation_id=conversation_id,
        sender_id=user.user_id,
        sender_name=getattr(user, "username", None) or getattr(user, "email", None),
        message=jsonable_encoder(message),
        attachments=jsonable_encoder(attachments),
        inline_file_ids=inline_file_ids,
        client_request_id=client_request_id,
        parent_message_id=related_message_id or None,
        mode=mode,
        agent_scope=normalized_scope,
    )
    await _persist_room_mode_if_changed(
        conversation_id=conversation_id,
        room=room,
        mode=mode,
        rooms=rooms,
    )
    ack = await orchestrator.accept(execution_request)
    logger.emit(
        E.GATEWAY_SEND_MESSAGE_COMPLETED,
        conversation_id=conversation_id,
        message_id=ack.message_id,
        user_message_id=ack.message_id,
        client_request_id=client_request_id,
        outcome="success" if ack.success else "error",
        status=ack.status_code,
        should_start_orchestration=ack.should_start_orchestration,
        preflight_outcome=ack.preflight_outcome,
    )

    return RoomCenterUserMessageResponse(**ack.model_dump())


@router.post("/agent-suggestions")
async def suggest_agents(
    payload: AgentSuggestionBody,
    user: ClerkUser = Depends(get_current_user),
    selection_service: AgentSuggestionService = Depends(get_agent_selection_service),
):
    """
    Suggest agents for a message based on content analysis.
    Used for Auto mode to preview which agents will be selected.
    """
    message_text = payload.message_text
    top_k = payload.top_k

    if not message_text:
        return {
            "success": False,
            "error": "message_text is required",
            "status_code": 400,
        }
    try:
        suggestion_result = await selection_service.suggest_agents(
            message_text=message_text,
            top_k=top_k,
            user_id=user.user_id,
        )
        return {
            "success": True,
            **serialize_agent_suggestion_result(suggestion_result),
            "status_code": 200,
        }
    except Exception as exc:
        logger.emit(E.AGENT_SUGGESTION_ROUTE_FAILED, exc=exc)
        return {
            "success": False,
            "error": AGENT_SUGGESTION_FAILED_DETAIL,
            "status_code": 500,
        }


_mark_declared_owner(router, __name__)
