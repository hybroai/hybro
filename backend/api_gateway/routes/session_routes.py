"""Client sessions with the owner's agents, and the owner's session views.

The Client API routes (open, send, check, close, delete, read and cancel one
step, and the answer to a permission question) take a client token; the owner's views (the
list, the record, the steps, and the owner's close) take the owner.
"""

from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from api_gateway.dependencies import (
    OwnerSessionAccessDependency,
    SessionAccessDependency,
)
from api_gateway.registry import mark_declared_owner
from common.errors import AppError
from models.session import (
    SessionClosed,
    SessionDeleted,
    SessionErrorDetail,
    SessionErrorResponse,
    SessionIdentifier,
    SessionInvalidRequest,
    SessionListResponse,
    SessionMessageRequest,
    SessionMessageResponse,
    SessionOpened,
    SessionOpenRequest,
    SessionOwnerRecord,
    SessionQuestionAnswer,
    SessionQuestionAnswered,
    SessionStatus,
    SessionSteps,
    SessionStepStatus,
)

router = APIRouter()

_ERROR_STATUS = {
    "request_rejected": 400,
    "forbidden": 403,
    "answer_not_granted": 403,
    "question_owner_only": 403,
    "session_not_found": 404,
    "step_not_found": 404,
    "agent_not_found": 404,
    "subnet_not_found": 404,
    "not_found": 404,
    "session_closed": 409,
    "request_conflict": 409,
    "agent_unavailable": 409,
    "question_not_pending": 409,
    "invalid_request": 422,
    "answer_failed": 502,
    "clients_unavailable": 503,
    "questions_unavailable": 503,
    "answer_unconfirmed": 503,
    "session_delete_incomplete": 503,
}
_ERRORS = {
    status: {"model": SessionErrorResponse} for status in (400, 403, 404, 409, 422)
}
_CLIENT_AUTH = {
    401: {"description": "Unknown, revoked or missing client token"},
    403: {
        "model": SessionErrorResponse,
        "description": "Refused, or sent without a token from another website",
    },
    503: {"description": "Clients or the owner are unavailable"},
}
_OWNER_AUTH = {
    401: {"description": "Authentication required"},
    503: {"description": "The owner is not known yet"},
}


def _http_error(
    error: AppError,
    *,
    session_id: str | None = None,
    client_request_id: str | None = None,
    step_id: str | None = None,
    question_id: str | None = None,
) -> HTTPException:
    detail = SessionErrorDetail(
        code=error.code,
        message=error.message,
        session_id=session_id,
        client_request_id=client_request_id,
        step_id=step_id,
        question_id=question_id,
    )
    return HTTPException(
        status_code=_ERROR_STATUS.get(error.code, 500),
        detail=detail.model_dump(exclude_none=True),
    )


@router.post(
    "/sessions/messages",
    responses={
        413: {"description": "Request body exceeds 64 KiB"},
        429: {"description": "Session send concurrency limit reached"},
        **_ERRORS,
        **_CLIENT_AUTH,
    },
)
async def send_session_message(
    request: SessionMessageRequest,
    sessions: SessionAccessDependency,
) -> SessionMessageResponse:
    """Send one text message to one agent, opening a session without `session_id`.

    Returns a receipt as soon as Hybro has the message: `status` is `created`
    when this message opened the session and `accepted` for a later message.
    Each message is a Step, named by `step_id` (its `client_request_id`); the
    steps of one session run at once, so a client that needs them in order
    waits for each step's state. The receipt carries the session's
    `created_at` and `updated_at`. The agents' responses come from
    `GET /sessions/{session_id}`. Retrying with the same `client_request_id`
    returns the same receipt.

    Send the client token as `Authorization: Bearer <token>`. The session
    belongs to the client that opened it. `client_label` is required to open
    a session without a token, and deprecated with one.
    """
    try:
        return await sessions.send(request)
    except AppError as exc:
        raise _http_error(
            exc,
            session_id=request.session_id,
            client_request_id=request.client_request_id,
        ) from exc


@router.post(
    "/sessions",
    responses={
        413: {"description": "Request body exceeds 64 KiB"},
        **_ERRORS,
        **_CLIENT_AUTH,
    },
)
async def open_session(
    request: SessionOpenRequest, sessions: SessionAccessDependency
) -> SessionOpened:
    """Open a session before its first message.

    The session reads `open` until its first message; send messages to it
    with `POST /sessions/messages` and its `session_id`. `title` names the
    session for the owner; without it the first message does. Retrying with
    the same `client_request_id` returns the same session, with the title and
    label of the first open and its current `state` and `updated_at`. A `client_request_id` that already opened a
    session through `POST /sessions/messages` is `request_conflict`.

    Send the client token as `Authorization: Bearer <token>`. `client_label`
    is required without a token, and deprecated with one.
    """
    try:
        return await sessions.open(request)
    except AppError as exc:
        raise _http_error(exc, client_request_id=request.client_request_id) from exc


@router.get(
    "/sessions",
    responses={**_OWNER_AUTH, 403: {"description": "Only the owner"}},
)
async def list_sessions(
    sessions: OwnerSessionAccessDependency,
) -> SessionListResponse:
    """List the owner's sessions, most recently active first."""
    return await sessions.list_sessions()


@router.get("/sessions/{session_id}", responses={**_ERRORS, **_CLIENT_AUTH})
async def check_session(
    session_id: SessionIdentifier, sessions: SessionAccessDependency
) -> SessionStatus:
    """Return the session state and its history: each client message and the
    agents' final replies. The owner's decisions are never included.

    For a client the owner allowed to answer permission questions, a waiting
    session also carries `question`: its id, text, the agent it concerns, and
    the answers `approve` and `refuse`."""
    try:
        return await sessions.check(session_id)
    except AppError as exc:
        raise _http_error(exc, session_id=session_id) from exc


@router.post("/sessions/{session_id}/close", responses={**_ERRORS, **_CLIENT_AUTH})
async def close_session(
    session_id: SessionIdentifier, sessions: SessionAccessDependency
) -> SessionClosed:
    """Close the session, then cancel every step that has not ended."""
    try:
        return await sessions.close(session_id)
    except AppError as exc:
        raise _http_error(exc, session_id=session_id) from exc


@router.delete(
    "/sessions/{session_id}",
    responses={
        **_ERRORS,
        **_CLIENT_AUTH,
        503: {
            "model": SessionErrorResponse,
            "description": (
                "Clients or the owner are unavailable, or the delete is not "
                "finished yet (session_delete_incomplete)"
            ),
        },
    },
)
async def delete_session(
    session_id: SessionIdentifier, sessions: SessionAccessDependency
) -> SessionDeleted:
    """Delete the session and all its data, permanently.

    The session is closed first: every step that has not ended is canceled.
    Then its messages, steps, replies, questions and answers, files and
    events are deleted. From the start of the delete the session reads as
    not found. While a step's run is still stopping the delete returns 503
    `session_delete_incomplete`; retry later, or leave it: Hybro finishes it.
    A delete of a session that is already gone is `session_not_found`.
    """
    try:
        return await sessions.delete(session_id)
    except AppError as exc:
        raise _http_error(exc, session_id=session_id) from exc


@router.get(
    # A path parameter: a client_request_id may hold "/".
    "/sessions/{session_id}/steps/{step_id:path}",
    responses={**_ERRORS, **_CLIENT_AUTH},
)
async def check_session_step(
    session_id: SessionIdentifier,
    step_id: SessionIdentifier,
    sessions: SessionAccessDependency,
) -> SessionStepStatus:
    """Return one Step of the session: its message, agent, state and reply.

    `step_id` is the message's `client_request_id`. A Step its client
    canceled reads `failed` with reason `canceled:client_canceled`. For a
    client the owner allowed to answer permission questions, a waiting Step
    also carries its `question`."""
    try:
        return await sessions.step(session_id, step_id)
    except AppError as exc:
        raise _http_error(exc, session_id=session_id, step_id=step_id) from exc


@router.post(
    "/sessions/{session_id}/steps/{step_id:path}/cancel",
    responses={
        **_ERRORS,
        **_CLIENT_AUTH,
        500: {"model": SessionErrorResponse, "description": "Not canceled"},
    },
)
async def cancel_session_step(
    session_id: SessionIdentifier,
    step_id: SessionIdentifier,
    sessions: SessionAccessDependency,
) -> SessionStepStatus:
    """Cancel one Step of the session and return it.

    A working or waiting Step is canceled and reads `failed` with reason
    `canceled:client_canceled`. A Step that has ended, or whose question the
    owner already answered with a rejection, is returned as it reads; cancel
    is idempotent. While the agent call's cancel is still going, the Step may
    read `working` for a moment. The other Steps of the session keep running.
    """
    try:
        return await sessions.cancel_step(session_id, step_id)
    except AppError as exc:
        raise _http_error(exc, session_id=session_id, step_id=step_id) from exc


_ANSWER_PATH_FIELDS = frozenset({"session_id", "question_id"})
_ANSWER_FIELD_HINTS = {
    "answer": "answer, approve or refuse, and the only field",
}


def _answer_fields(exc: RequestValidationError) -> list[str]:
    """The path parameter at fault, else the body's one field, ``answer``."""
    names: set[str] = set()
    for error in exc.errors():
        loc = error.get("loc", ())
        if len(loc) > 1 and loc[0] == "path" and loc[1] in _ANSWER_PATH_FIELDS:
            names.add(str(loc[1]))
        else:
            names.add("answer")
    return sorted(names)


class _AnswerRoute(APIRoute):
    """A 422 that names the field at fault and never echoes the input."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await original(request)
            except RequestValidationError as exc:
                fields = _answer_fields(exc)
                hint = ", ".join(
                    _ANSWER_FIELD_HINTS.get(field, field) for field in fields
                )
                return JSONResponse(
                    {
                        "detail": {
                            "code": "invalid_request",
                            "message": f"Invalid request; check: {hint}.",
                            "fields": fields,
                        }
                    },
                    status_code=422,
                )

        return handle


async def answer_session_question(
    session_id: SessionIdentifier,
    question_id: SessionIdentifier,
    body: SessionQuestionAnswer,
    sessions: SessionAccessDependency,
) -> SessionQuestionAnswered:
    """Answer the session's permission question: `approve` or `refuse`.

    Only a client the owner allowed to answer permission questions may call
    it, in its own session; every other client is refused. The question is
    the `question` that `GET /sessions/{session_id}` shows, a check rule's
    ask or an agent's own approval question. Other questions stay with the
    owner. The answer applies as the owner's Approve or Reject in the Panel,
    and the session records which client gave it. A question that is no
    longer waiting, also because the owner answered it first, is refused
    with `question_not_pending`.
    """
    try:
        return await sessions.answer(session_id, question_id, body)
    except AppError as exc:
        raise _http_error(exc, session_id=session_id, question_id=question_id) from exc


# Added directly: only this route names the invalid field in its 422.
router.add_api_route(
    "/sessions/{session_id}/questions/{question_id}/answer",
    answer_session_question,
    methods=["POST"],
    responses={
        **_ERRORS,
        **_CLIENT_AUTH,
        403: {
            "model": SessionErrorResponse,
            "description": "Not allowed to answer permission questions, a "
            "question only the owner answers, or a token-less request from "
            "another website",
        },
        409: {
            "model": SessionErrorResponse,
            "description": "The session is closed, or the question is no "
            "longer pending",
        },
        422: {
            "model": SessionInvalidRequest,
            "description": 'The body is not {"answer": "approve" or "refuse"}, '
            "or a path parameter is invalid",
        },
        502: {"model": SessionErrorResponse, "description": "Not applied"},
        503: {
            "model": SessionErrorResponse,
            "description": "Clients, the questions or the owner are "
            "unavailable, or the delivery is not confirmed",
        },
    },
    route_class_override=_AnswerRoute,
)


@router.get(
    "/sessions/{session_id}/record",
    responses={**_ERRORS, **_OWNER_AUTH},
)
async def get_session_record(
    session_id: SessionIdentifier, sessions: OwnerSessionAccessDependency
) -> SessionOwnerRecord:
    """Return the owner's view of a session, including its conversation id."""
    try:
        return await sessions.get_record(session_id)
    except AppError as exc:
        raise _http_error(exc, session_id=session_id) from exc


@router.get(
    "/sessions/{session_id}/steps",
    responses={**_ERRORS, **_OWNER_AUTH},
)
async def get_session_steps(
    session_id: SessionIdentifier, sessions: OwnerSessionAccessDependency
) -> SessionSteps:
    """Return the session's Steps, oldest first: each client message with its
    agent, state, result, timing and the Questions it asked the owner."""
    try:
        return await sessions.get_steps(session_id)
    except AppError as exc:
        raise _http_error(exc, session_id=session_id) from exc


@router.post(
    "/sessions/{session_id}/record/close",
    responses={**_ERRORS, **_OWNER_AUTH},
)
async def close_session_record(
    session_id: SessionIdentifier, sessions: OwnerSessionAccessDependency
) -> SessionClosed:
    """Close any client's session as the owner, then cancel every step that
    has not ended."""
    try:
        return await sessions.close(session_id)
    except AppError as exc:
        raise _http_error(exc, session_id=session_id) from exc


mark_declared_owner(router, __name__)
