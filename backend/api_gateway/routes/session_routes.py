"""Client sessions with the owner's agents, and the owner's session views.

The Client API routes (open, send, check, close, delete, add a file, read and
cancel one step, the answer to a permission question, and the event stream)
take a client token; the owner's views (the list, the record, the steps, and the owner's
close and delete) take the owner.
"""

import json
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import aclosing
from typing import Annotated, Any

from fastapi import (
    APIRouter,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from starlette.types import Receive, Scope, Send

from api_gateway.client_token import CallerCheckDependency
from api_gateway.dependencies import (
    OwnerSessionAccessDependency,
    SessionAccessDependency,
)
from api_gateway.registry import mark_declared_owner
from common.errors import AppError
from common.observability import events as E
from common.observability import log_id
from common.utils.logger import get_logger
from models.session import (
    MAX_SESSION_FILE_BYTES,
    ClientIdFilter,
    SessionClosed,
    SessionDeleted,
    SessionErrorDetail,
    SessionErrorResponse,
    SessionFile,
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
    SessionQuestionPassedOn,
    SessionQuestionReplied,
    SessionQuestionReply,
    SessionStatus,
    SessionSteps,
    SessionStepStatus,
)
from session.protocols import (
    RETRY_MS,
    ClientFrame,
    SessionAnswerInvalid,
    SessionEventStream,
    StreamSlot,
    StreamSlots,
)

router = APIRouter()
logger = get_logger(__name__)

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
    "file_not_found": 404,
    "session_closed": 409,
    "cursor_ahead": 409,
    "request_conflict": 409,
    "agent_unavailable": 409,
    "question_not_pending": 409,
    "question_busy": 409,
    "questions_not_held": 409,
    "question_not_held": 409,
    "question_not_found": 404,
    "reply_limit_reached": 409,
    "file_too_large": 413,
    "invalid_request": 422,
    "stream_limit": 429,
    "answer_failed": 502,
    "pass_on_failed": 502,
    "clients_unavailable": 503,
    "questions_unavailable": 503,
    "answer_unconfirmed": 503,
    "pass_on_pending": 503,
    "pass_on_unavailable": 503,
    "reply_unavailable": 503,
    "session_delete_incomplete": 503,
    "file_store_unavailable": 503,
    "results_unavailable": 503,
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
# The client reads that carry a Step's result: one 503 entry names each cause.
_RESULT_READ_UNAVAILABLE = {
    503: {
        "model": SessionErrorResponse,
        "description": "Clients or the owner are unavailable, or a Step's "
        "result could not be read (results_unavailable); retry",
    },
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
        429: {
            "description": "Session send concurrency limit reached; nothing "
            "was recorded; retry after `Retry-After` seconds"
        },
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
    returns the same receipt. At most sixteen send requests are handled at
    once on this Hybro (a step's run does not count); another is refused
    with 429, nothing recorded, retry after `Retry-After` seconds.

    Send the client token as `Authorization: Bearer <token>`. The session
    belongs to the client that opened it. `client_label` is required to open
    a session without a token, and deprecated with one.

    `agent_questions` is `owner` (default) or `client`: on `client`, the
    agent's questions are held for this client instead of the owner. It is
    read only when this message opens the session and is fixed for the
    session's life; a follow-up with another value is `request_rejected`.

    `files` points the step at files of this session, in the order the agent
    receives them as file parts: files added with
    `POST /sessions/{session_id}/files`, and files an earlier step's agent
    returned. The prompt is sent as written; the agent gets each file itself,
    named by its `file_id`. At most 10, no repeats, only with `session_id`
    (422 otherwise). A file that is not a file of this session is
    `file_not_found`; files over 25 MiB together are `request_rejected`. A
    retry of the same `client_request_id` with other files is
    `request_conflict`. A file removed while the step is sent reads as
    `not_found` or, rarely, `execution_error`. An agent whose input modes do
    not accept one of the files fails the step without calling it.

    `skill_id` names the skill of the agent the step calls, as the catalog
    identifies it: the skill's `id` from the agent's card, or its `name` when
    the `id` is missing, blank or not a string; compared as written. Left
    out, the step calls the agent's first skill, or the whole agent when its
    card lists none. A skill the card does not list when the step starts
    fails the step without calling the agent, with `error.code`
    `skill_not_found`. A retry of the same `client_request_id` with another
    `skill_id` is `request_conflict`.

    `time_limit_seconds` is the active seconds the step may take, a whole
    number from 1 to 315360000 (422 otherwise). A value above the owner's
    limit for a step (`orchestrator_passthrough_deadline_seconds`, default
    300) is cut to it, without an error; left out, the owner's limit applies.
    Time the step waits for a person, or for a task the agent acknowledged,
    does not count. The limit stops the step before its call, while its files
    load, and during a streaming call; it does not end a task the agent
    acknowledged or the one blocking request of an agent that does not
    stream, which only Hybro's transport timeout bounds. A step that runs out
    of time reads `failed`: before the call, with `reason` "The run exhausted
    its execution budget." and no `error`; once the call has started, with
    the `error.code` call recovery settles the call with. A retry of the same
    `client_request_id` with another `time_limit_seconds` is
    `request_conflict`.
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

    `agent_questions` is `owner` (default) or `client`: on `client`, the
    agent's questions are held for this client instead of the owner. It is
    fixed for the session's life; a retry with another value is
    `request_conflict`.
    """
    try:
        return await sessions.open(request)
    except AppError as exc:
        raise _http_error(exc, client_request_id=request.client_request_id) from exc


_OWNER_READ_FIELD_HINTS = {
    "client_id": "client_id, 1 to 100 client ids of 1 to 128 letters, digits, "
    "'.', '_', ':' or '-'",
    "limit": "limit, an integer from 1 to 200, and not with since",
    "since": "since, a step id of 1 to 256 characters, and not with limit",
    "session_id": "session_id, 1 to 256 characters",
}


class _BothGiven(Exception):
    """The steps read got both ``limit`` and ``since``."""


def _owner_read_fields(exc: RequestValidationError) -> list[str]:
    """The query or path parameters at fault."""
    return sorted(
        {
            str(loc[1])
            for error in exc.errors()
            if len(loc := error.get("loc", ())) > 1 and loc[0] in {"query", "path"}
        }
    )


class _OwnerReadRoute(APIRoute):
    """An owner read whose 422 names the parameter at fault, never the input."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await original(request)
            except _BothGiven:
                return _invalid_request(["limit", "since"], _OWNER_READ_FIELD_HINTS)
            except RequestValidationError as exc:
                return _invalid_request(
                    _owner_read_fields(exc), _OWNER_READ_FIELD_HINTS
                )

        return handle


async def list_sessions(
    sessions: OwnerSessionAccessDependency,
    client_id: Annotated[list[ClientIdFilter] | None, Query(max_length=100)] = None,
) -> SessionListResponse:
    """List the owner's 100 most recently active sessions, plus the open ones
    waiting on the owner that fall outside them.

    `client_id`, repeatable, 1 to 100 values: only the sessions of these
    clients. `no_token` also lists the sessions from before clients. An
    unknown id lists none. `has_more` is true when more sessions match than
    the 100 listed. A bad `client_id` is 422 `invalid_request`.
    """
    return await sessions.list_sessions(client_ids=client_id)


router.add_api_route(
    "/sessions",
    list_sessions,
    methods=["GET"],
    responses={
        **_OWNER_AUTH,
        403: {"description": "Only the owner"},
        422: {
            "model": SessionInvalidRequest,
            "description": "`client_id` is empty, not a client id, or given "
            "more than 100 times",
        },
    },
    route_class_override=_OwnerReadRoute,
)


@router.get(
    "/sessions/{session_id}",
    responses={**_ERRORS, **_CLIENT_AUTH, **_RESULT_READ_UNAVAILABLE},
)
async def check_session(
    session_id: SessionIdentifier, sessions: SessionAccessDependency
) -> SessionStatus:
    """Return the session state and its history: each client message and the
    agents' final replies. The owner's decisions are never included.

    For a client the owner allowed to answer permission questions, a waiting
    session also carries `question`: its id, text, the agent it concerns, and
    the answers `approve` and `refuse`.

    Each history entry carries `reply_files`, the files the agent returned,
    and `error`, why the call to the agent did not succeed."""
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
    responses={**_ERRORS, **_CLIENT_AUTH, **_RESULT_READ_UNAVAILABLE},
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
    also carries its `question`. `reply_files` are the files the agent
    returned; `error` says why the call to the agent did not succeed.

    On a Session opened with `agent_questions: "client"`, `question_states`
    says what became of each of the Step's questions the client may read, in
    every state of the Step: `held`, `passing_on`, `passed_on`, `with_owner`,
    `replied`, `answered` (with `answered_by`), `canceled` or `expired`, and
    the question's `round`. A question held for the client is always listed;
    a check rule's question only for a client allowed to answer permission
    questions, which also reads the owner's `decision` (`approve` or
    `reject`). No answer text is included. `question_states_partial: true`
    means part of the list could not be read; read the Step again."""
    try:
        return await sessions.step(session_id, step_id)
    except AppError as exc:
        raise _http_error(exc, session_id=session_id, step_id=step_id) from exc


@router.post(
    "/sessions/{session_id}/steps/{step_id:path}/cancel",
    responses={
        **_ERRORS,
        **_CLIENT_AUTH,
        **_RESULT_READ_UNAVAILABLE,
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
    is idempotent. The Step carries its `question_states` as `GET` reads
    them. While the agent call's cancel is still going, the Step may read
    `working` for a moment. The other Steps of the session keep running.
    A 503 `results_unavailable` can follow a cancel that was applied; a retry
    is safe, since a repeated cancel of a Step is accepted.
    """
    try:
        return await sessions.cancel_step(session_id, step_id)
    except AppError as exc:
        raise _http_error(exc, session_id=session_id, step_id=step_id) from exc


@router.post(
    "/sessions/{session_id}/files",
    responses={
        **_ERRORS,
        **_CLIENT_AUTH,
        404: {
            "model": SessionErrorResponse,
            "description": "The session is unknown or being deleted "
            "(session_not_found)",
        },
        409: {
            "model": SessionErrorResponse,
            "description": "The session is closed (session_closed)",
        },
        413: {
            "model": SessionErrorResponse,
            "description": "The file is over 5 MiB (file_too_large), or the "
            'request body is over 6 MiB: {"detail": "Payload too large"}',
        },
        429: {
            "description": "Session file add concurrency limit reached; "
            "nothing was recorded; retry after `Retry-After` seconds"
        },
        503: {
            "model": SessionErrorResponse,
            "description": "Clients or the owner are unavailable, or the file "
            "could not be stored (file_store_unavailable); retry",
        },
    },
)
async def add_session_file(
    session_id: SessionIdentifier,
    file: UploadFile,
    sessions: SessionAccessDependency,
) -> SessionFile:
    """Add one file to the session, for its steps to point at with `files`.

    `multipart/form-data` with one part, `file`: at most 5 MiB, in a body of
    at most 6 MiB. Returns the file's `file_id`, its sanitized `name`, its
    `mime_type` and `size_bytes`. A session opened with `POST /sessions` gets
    its container here if it has none yet. There is no idempotency key: a
    retry stores a second copy, and a copy no step points at is removed after
    a day. A file a step points at stays until the session is deleted.

    At most four files are added at once on this Hybro; another is refused
    with 429; retry after `Retry-After` seconds.
    """
    content = await file.read(MAX_SESSION_FILE_BYTES + 1)
    if len(content) > MAX_SESSION_FILE_BYTES:
        raise _http_error(
            AppError("The file is larger than 5 MiB.", code="file_too_large"),
            session_id=session_id,
        )
    try:
        return await sessions.add_file(
            session_id,
            content=content,
            file_name=file.filename or "unnamed",
            content_type=file.content_type,
        )
    except AppError as exc:
        raise _http_error(exc, session_id=session_id) from exc


_ANSWER_PATH_FIELDS = frozenset({"session_id", "question_id"})
_ANSWER_FIELD_HINTS = {
    "answer": "answer, approve or refuse, and the only field",
    "items": "items, one {item_id, value} per question item",
    "by_person": "by_person, true when a person gave the answer",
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


def _invalid_request(fields: list[str], hints: dict[str, str]) -> JSONResponse:
    hint = ", ".join(hints.get(field, field) for field in fields)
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


class _AnswerRoute(APIRoute):
    """A 422 that names the field at fault and never echoes the input."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await original(request)
            except SessionAnswerInvalid as exc:
                return _invalid_request(exc.fields, _ANSWER_FIELD_HINTS)
            except RequestValidationError as exc:
                return _invalid_request(_answer_fields(exc), _ANSWER_FIELD_HINTS)

        return handle


async def answer_session_question(
    session_id: SessionIdentifier,
    question_id: SessionIdentifier,
    body: SessionQuestionAnswer,
    sessions: SessionAccessDependency,
) -> SessionQuestionAnswered:
    """Answer the session's question: approve or refuse, or item by item.

    A permission question takes `{"answer": "approve" | "refuse"}`. A
    question an opted-in session holds or has passed on takes
    `{"items": [{"item_id", "value"}], "by_person": bool}`; `value` is typed
    by the item: text, a choice, choices plus other, or a boolean for a
    confirmation. A held question is passed to the owner first, then
    answered, in this one request. `by_person` records that a person gave the
    answer; an opted-in session requires it for a check rule's ask. A sign-in
    request is never answered by a client: `question_owner_only`.

    A permission question needs a client the owner allowed to answer
    permission questions, in its own session. Other questions stay with the
    owner. The session records which client gave the answer. A question that
    is no longer waiting, also because the owner answered it first, is
    refused with `question_not_pending`.
    """
    try:
        return await sessions.answer(session_id, question_id, body)
    except SessionAnswerInvalid:
        # The route class maps this to its field-naming 422.
        raise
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
            "description": "Not allowed to answer permission questions "
            "(answer_not_granted), a question only the owner answers "
            "(question_owner_only), or a token-less request from another "
            "website",
        },
        404: {
            "model": SessionErrorResponse,
            "description": "The session or the question is unknown "
            "(session_not_found, question_not_found)",
        },
        409: {
            "model": SessionErrorResponse,
            "description": "The session is closed (session_closed), the "
            "question is no longer pending (question_not_pending), or the "
            "step is still being processed (question_busy; retry shortly)",
        },
        422: {
            "model": SessionInvalidRequest,
            "description": 'The body is not {"answer": "approve" or "refuse"} '
            'or {"items": [{"item_id", "value"}], "by_person": bool}, or a path '
            "parameter is invalid",
        },
        502: {
            "model": SessionErrorResponse,
            "description": "The answer was not applied (answer_failed, pass_on_failed)",
        },
        503: {
            "model": SessionErrorResponse,
            "description": "Clients or the questions are unavailable "
            "(clients_unavailable, questions_unavailable), the question is "
            "being published (pass_on_pending), Hybro is shutting down or its "
            "store is unreachable (pass_on_unavailable), or the delivery is "
            "not confirmed (answer_unconfirmed)",
        },
    },
    route_class_override=_AnswerRoute,
)


async def pass_on_session_question(
    session_id: SessionIdentifier,
    question_id: SessionIdentifier,
    sessions: SessionAccessDependency,
) -> SessionQuestionPassedOn:
    """Pass a question its client holds on to the owner.

    The Step's state becomes `waiting_on_owner` once the question is
    published. A repeat returns the same receipt. A question that is not held
    for this client, or no longer pending that way, is refused with
    `question_not_held` or `question_not_pending`; while the Step's Run is
    still processing the pass on it answers `question_busy`, and the client
    retries shortly.

    The Step's `question_states` show the pass on as `passing_on` from the
    moment it is recorded until the question is published (`passed_on`). If
    a read still shows `passing_on` more than 120 seconds later, send the
    pass on again, with backoff: a repeat never delivers it twice, and past
    that time it makes Hybro carry the recorded pass on through. A repeat
    answers 200, a 503 (`pass_on_pending`, `clients_unavailable`,
    `questions_unavailable`), a 409 `question_not_pending` that the next
    Step read explains (`canceled`), or 429 (retry after `Retry-After`).
    """
    try:
        return await sessions.pass_on(session_id, question_id)
    except AppError as exc:
        raise _http_error(exc, session_id=session_id, question_id=question_id) from exc


router.add_api_route(
    "/sessions/{session_id}/questions/{question_id}/pass-on",
    pass_on_session_question,
    methods=["POST"],
    responses={
        **_ERRORS,
        **_CLIENT_AUTH,
        403: {
            "model": SessionErrorResponse,
            "description": "A token-less request from another website",
        },
        409: {
            "model": SessionErrorResponse,
            "description": "The question is not held for this client, is not "
            "pending, or the step is still being processed (question_busy)",
        },
        413: {"description": "Request body exceeds 64 KiB"},
        429: {
            "description": "Pass-on concurrency limit reached; nothing was "
            "recorded; retry after `Retry-After` seconds"
        },
        502: {"model": SessionErrorResponse, "description": "Not applied"},
        503: {
            "model": SessionErrorResponse,
            "description": "The question is being published, Hybro is shutting "
            "down, the client store is unavailable, or the session is "
            "unavailable",
        },
    },
)


_REPLY_FIELDS = ("session_id", "question_id", "reply_id", "text")
_REPLY_FIELD_HINTS = {
    "session_id": "session_id",
    "question_id": "question_id",
    "reply_id": "reply_id, the client's id for this reply",
    "text": "text, 1 to 10,000 characters, not only whitespace",
    "body": 'body, {"reply_id", "text"} and nothing else',
}


def _reply_fields(exc: RequestValidationError) -> list[str]:
    """The fields at fault, from a fixed list: a key the client named (an
    extra field) maps to ``body``, so no client text is repeated."""
    names: set[str] = set()
    for error in exc.errors():
        loc = error.get("loc", ())
        name = loc[1] if len(loc) > 1 else None
        names.add(name if name in _REPLY_FIELDS else "body")
    return sorted(names)


class _ReplyRoute(APIRoute):
    """A 422 that names the field at fault and never echoes the reply."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await original(request)
            except RequestValidationError as exc:
                return _invalid_request(_reply_fields(exc), _REPLY_FIELD_HINTS)

        return handle


async def reply_session_question(
    session_id: SessionIdentifier,
    question_id: SessionIdentifier,
    body: SessionQuestionReply,
    sessions: SessionAccessDependency,
) -> SessionQuestionReplied:
    """Reply to a question this client holds, in its own words.

    The text goes to the agent unchanged, as the next message of its task.
    202 means the reply is committed to the agent's call: it is sent at most
    once, and if its delivery cannot be confirmed the Step fails. The
    agent's next answer (a result, a new question, or the same question
    again) comes on the Step: within seconds when the agent ends its task
    within 15 seconds, otherwise when Hybro next checks the task, 30 to 90
    seconds later. A retry with the same `reply_id` and text returns the same
    receipt and sends nothing again; the same `reply_id` with other text is
    `request_conflict`.

    A question has at most two replies in all, however often the agent asks
    it again, and a call at most 100 (`reply_limit_reached`). A permission
    or sign-in question needs a client the owner allowed to answer
    permission questions (`answer_not_granted`). While the Step's Run is still
    processing, or the agent has just asked again, the route answers
    `question_busy`; retry shortly. The text is never logged or echoed.
    """
    try:
        return await sessions.reply(session_id, question_id, body)
    except AppError as exc:
        raise _http_error(exc, session_id=session_id, question_id=question_id) from exc


router.add_api_route(
    "/sessions/{session_id}/questions/{question_id}/reply",
    reply_session_question,
    methods=["POST"],
    status_code=202,
    responses={
        **_ERRORS,
        **_CLIENT_AUTH,
        403: {
            "model": SessionErrorResponse,
            "description": "Not allowed to answer permission questions "
            "(answer_not_granted), or a token-less request from another website",
        },
        404: {
            "model": SessionErrorResponse,
            "description": "The session or the question is unknown "
            "(session_not_found, question_not_found)",
        },
        409: {
            "model": SessionErrorResponse,
            "description": "The session is closed (session_closed), its "
            "questions wait for the owner (questions_not_held), the question "
            "is not held for this client (question_not_held), is no longer "
            "pending (question_not_pending), the step is still being "
            "processed (question_busy; retry shortly), the reply_id was used "
            "for another reply (request_conflict), or the question has had "
            "as many replies as it may take (reply_limit_reached)",
        },
        413: {"description": "Request body exceeds 128 KiB"},
        422: {
            "model": SessionInvalidRequest,
            "description": 'The body is not {"reply_id", "text"} with text of '
            "1 to 10,000 characters, or a path parameter is invalid",
        },
        429: {
            "description": "Reply concurrency limit reached; nothing was "
            "recorded; retry after `Retry-After` seconds"
        },
        503: {
            "model": SessionErrorResponse,
            "description": "Clients are unavailable (clients_unavailable), or "
            "Hybro cannot take the reply now (reply_unavailable); retry with "
            "the same reply_id",
        },
    },
    route_class_override=_ReplyRoute,
)


# -- The event stream ---------------------------------------------------------

# The largest value a MongoDB 64-bit integer holds; ``room_seq`` is compared
# there.
_MAX_CURSOR = 2**63 - 1
_LAST_EVENT_ID = "Last-Event-ID"
_EVENTS_FIELD_HINTS = {
    "after": "after, an integer from 0 to 2^63 - 1",
    _LAST_EVENT_ID: "Last-Event-ID, an integer from 0 to 2^63 - 1",
}


def _events_fields(exc: RequestValidationError) -> list[str]:
    """The path parameter at fault, else the query's one field, ``after``."""
    names: set[str] = set()
    for error in exc.errors():
        loc = error.get("loc", ())
        if len(loc) > 1 and loc[0] == "path":
            names.add(str(loc[1]))
        else:
            names.add("after")
    return sorted(names)


class _EventsRoute(APIRoute):
    """A 422 that names ``after`` or the path parameter, never the input."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await original(request)
            except RequestValidationError as exc:
                return _invalid_request(_events_fields(exc), _EVENTS_FIELD_HINTS)

        return handle


class _BadLastEventId(Exception):
    pass


def _cursor(after: int, last_event_id: str | None) -> int:
    """``Last-Event-ID`` wins: an SSE client reconnects to its first URL,
    whose ``after`` is stale, and adds the last id it received."""
    if last_event_id is None or not last_event_id.strip():
        # An empty header is no id: some SSE libraries send one at first.
        return after
    # 2^63 - 1 has 19 digits; a longer one is refused before ``int``, which
    # raises past 4300 digits.
    if not (
        last_event_id.isascii()
        and last_event_id.isdigit()
        and len(last_event_id) <= len(str(_MAX_CURSOR))
    ):
        raise _BadLastEventId
    value = int(last_event_id)
    if value > _MAX_CURSOR:
        raise _BadLastEventId
    return value


def _sse(frame: ClientFrame) -> str:
    if frame.event is None:
        return ": keep-alive\n\n"
    lines = []
    if frame.id is not None:
        lines.append(f"id: {frame.id}")
    lines.append(f"event: {frame.event}")
    lines.append(f"data: {json.dumps(frame.data)}")
    return "\n".join(lines) + "\n\n"


async def _encode(stream: SessionEventStream) -> AsyncIterator[str]:
    yield f"retry: {RETRY_MS}\n\n"
    async with aclosing(stream.frames()) as frames:
        async for frame in frames:
            yield _sse(frame)


class SessionEventsResponse(StreamingResponse):
    """The stream's SSE response; it holds the stream's slot until it ends,
    also when the client goes away."""

    def __init__(self, stream: SessionEventStream, slot: StreamSlot) -> None:
        self._body = _encode(stream)
        self._slot = slot
        super().__init__(
            self._body,
            media_type="text/event-stream",
            headers={
                # Compression proxies must not buffer the stream.
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
            },
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                # Ends the stream's loop and leaves its room listener.
                await self._body.aclose()
            finally:
                self._slot.release()


def get_stream_slots(request: Request) -> StreamSlots:
    slots: StreamSlots | None = getattr(request.app.state, "session_event_slots", None)
    if slots is None:
        raise HTTPException(
            503,
            detail={
                "code": "session_events_unavailable",
                "message": "Session event streams are unavailable.",
            },
        )
    return slots


async def follow_session_events(
    session_id: SessionIdentifier,
    request: Request,
    sessions: SessionAccessDependency,
    still_current: CallerCheckDependency,
    after: Annotated[int, Query(ge=0, le=_MAX_CURSOR)] = 0,
    last_event_id: Annotated[
        str | None,
        Header(
            alias=_LAST_EVENT_ID,
            description="The last event id received; wins over `after`.",
        ),
    ] = None,
) -> Response:
    """Follow the session's events: each Step's state as it changes.

    A stream of server-sent events. Each Step event carries an `id`, its
    place in the session's log: reconnect with `Last-Event-ID` (or `after`)
    set to the last one received to get only what came after it; `after=0`
    replays the session from its start. Events:

    - `step_state` (`SessionStepEvent`): a Step is `working` or
      `waiting_on_owner`; an ended state (`SessionStepEnded`) adds the text,
      the agent, the reply and the times, as `GET` of the Step reads, and on
      an opted-in Session its `question_states` at that point of the log.
    - `question` (`SessionClientQuestion`), without an id: an opted-in
      Session's client is shown a question, before its `step_state`.
    - `session_closed` (`SessionClosedEvent`), without an id: the session is
      closed; the Steps the close cancels follow.
    - `stream_end` (`SessionStreamEnd`), without an id, the last event:
      `closed`, `deleted`, `unauthorized`, `replaced` or `restart`.

    Only what the other Client API routes show is sent: never the owner's
    questions, answers or the agents' interim output. The one decision of the
    owner an ended state carries is the `decision` (`approve` or `reject`) of
    a check rule's question, in `question_states`, for a client allowed to
    answer permission questions, as `GET` of the Step shows it. A comment line keeps
    the connection open every 15 s. At most four streams of one session are
    open; a fifth ends the oldest with `replaced`.

    An ended event can differ from a later `GET` of the Step in two cases,
    both `failed`: a cancel recorded after its agent call ended reads
    `canceled:user_requested` here and `canceled:client_canceled` in `GET`;
    and a Step that never started is reported when the log records it, up
    to ten minutes after `GET` reads it `failed`.
    """
    try:
        cursor = _cursor(after, last_event_id)
    except _BadLastEventId:
        return _invalid_request([_LAST_EVENT_ID], _EVENTS_FIELD_HINTS)
    slots = get_stream_slots(request)
    try:
        stream = await sessions.follow(
            session_id, after=cursor, still_current=still_current
        )
    except AppError as exc:
        raise _http_error(exc, session_id=session_id) from exc
    slot = slots.acquire(session_id)
    if slot is None:
        logger.emit(
            E.SESSION_EVENTS_STREAM_REFUSED,
            reason="stream_limit",
            client_id=log_id(stream.client_id),
        )
        error = _http_error(
            AppError(
                "Too many open event streams; retry shortly.", code="stream_limit"
            ),
            session_id=session_id,
        )
        error.headers = {"Retry-After": "5"}
        raise error
    stream.attach(slot)
    return SessionEventsResponse(stream, slot)


# Added directly: only this route streams and names `after` in its 422.
router.add_api_route(
    "/sessions/{session_id}/events",
    follow_session_events,
    methods=["GET"],
    response_class=StreamingResponse,
    responses={
        200: {
            "content": {"text/event-stream": {}},
            "description": "The session's events as server-sent events",
        },
        **_ERRORS,
        **_CLIENT_AUTH,
        409: {
            "model": SessionErrorResponse,
            "description": "`after` or `Last-Event-ID` is past the session's "
            "last event (cursor_ahead)",
        },
        422: {
            "model": SessionInvalidRequest,
            "description": "`after` or `Last-Event-ID` is not an integer from "
            "0 to 2^63 - 1, or a path parameter is invalid",
        },
        429: {
            "model": SessionErrorResponse,
            "description": "Too many open event streams on this Hybro "
            "(stream_limit); retry after `Retry-After` seconds",
        },
        503: {
            "model": SessionErrorResponse,
            "description": "Clients, the owner or the event streams are unavailable",
        },
    },
    route_class_override=_EventsRoute,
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


async def get_session_steps(
    session_id: SessionIdentifier,
    sessions: OwnerSessionAccessDependency,
    limit: Annotated[int | None, Query(ge=1, le=200)] = None,
    since: SessionIdentifier | None = None,
) -> SessionSteps:
    """Return the session's Steps, oldest first: each client message with its
    agent, state, result, timing and the Questions it asked the owner.

    Without a parameter, every Step. `limit`, 1 to 200: the newest `limit`
    Steps. `since`, a step id: that Step and every later one; a `since` that
    names no Step of the session is 404 `step_not_found`. `limit` and `since`
    together, or a bad value, is 422 `invalid_request`. `total_steps` counts
    every Step of the session; the Steps a response leaves out are older than
    the ones it holds.
    """
    if limit is not None and since is not None:
        raise _BothGiven
    try:
        return await sessions.get_steps(session_id, limit=limit, since=since)
    except AppError as exc:
        anchor = since if exc.code == "step_not_found" else None
        raise _http_error(exc, session_id=session_id, step_id=anchor) from exc


router.add_api_route(
    "/sessions/{session_id}/steps",
    get_session_steps,
    methods=["GET"],
    responses={
        **_ERRORS,
        **_OWNER_AUTH,
        422: {
            "model": SessionInvalidRequest,
            "description": "`limit` is not an integer from 1 to 200, `since` "
            "is empty or longer than 256 characters, both are given, or the "
            "path parameter is invalid",
        },
    },
    route_class_override=_OwnerReadRoute,
)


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


@router.delete(
    "/sessions/{session_id}/record",
    responses={
        **_ERRORS,
        **_OWNER_AUTH,
        503: {
            "model": SessionErrorResponse,
            "description": (
                "The owner is not known yet, or the delete is not finished "
                "yet (session_delete_incomplete)"
            ),
        },
    },
)
async def delete_session_record(
    session_id: SessionIdentifier, sessions: OwnerSessionAccessDependency
) -> SessionDeleted:
    """Delete any client's session and all its data as the owner, permanently.

    Works like the client's delete: the session is closed first, then its
    data is deleted. While a step's run is still stopping the delete returns
    503 `session_delete_incomplete`; retry later, or leave it: Hybro
    finishes it. A delete of a session that is already gone is
    `session_not_found`.
    """
    try:
        return await sessions.delete(session_id)
    except AppError as exc:
        raise _http_error(exc, session_id=session_id) from exc


mark_declared_owner(router, __name__)
