"""Client sessions with the owner's agents, and the owner's session views.

The Client API routes (open, send, list its own sessions, check, read one step,
answer its agent's question, cancel one step, add and read a file, close, delete,
and the event stream) take a client token; the owner's views (the list, the record and the steps), the owner's answer
to a check rule's question and the owner's close and delete take the owner.
"""

import json
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import aclosing
from typing import Annotated, Any

from fastapi import (
    APIRouter,
    Depends,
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

from api_gateway.client_token import CallerCheckDependency, require_client_token
from api_gateway.dependencies import (
    OwnerSessionAccessDependency,
    SessionAccessDependency,
)
from api_gateway.file_download import DOWNLOAD_CHUNK_BYTES, FileDownload
from api_gateway.registry import mark_declared_owner
from common.errors import AppError
from models.session import (
    MAX_SESSION_FILE_BYTES,
    ActiveSince,
    ClientIdFilter,
    ClientSessionList,
    OwnerQuestionAnswer,
    SessionClosed,
    SessionDeleted,
    SessionErrorDetail,
    SessionErrorResponse,
    SessionFile,
    SessionIdentifier,
    SessionInvalidRequest,
    SessionListCursor,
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
    SessionUsage,
    TimeZone,
)
from session.protocols import RETRY_MS, ClientFrame, SessionEventStream

router = APIRouter()

_ERROR_STATUS = {
    "files_too_large": 400,
    "forbidden": 403,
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
    "question_not_found": 404,
    "file_too_large": 413,
    "invalid_request": 422,
    "stream_limit": 429,
    "clients_unavailable": 503,
    "file_store_unavailable": 503,
    "step_store_unavailable": 503,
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
    503: {
        "description": "Clients or the owner are unavailable, or the step "
        "store is (step_store_unavailable); retry"
    },
}
# The client reads that carry a Step's result: one 503 entry names each cause.
_RESULT_READ_UNAVAILABLE = {
    503: {
        "model": SessionErrorResponse,
        "description": "Clients or the owner are unavailable, or the step "
        "store is (step_store_unavailable); retry",
    },
}
_OWNER_AUTH = {
    401: {"description": "Authentication required"},
    503: {
        "description": "The owner is not known yet, or the step store is "
        "unavailable (step_store_unavailable); retry"
    },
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


def _body_fields(exc: RequestValidationError) -> list[str]:
    """The body fields and path parameters at fault; ``body`` for a rule across
    fields or a body that is not JSON, whose location is a character position."""
    fields = set()
    for error in exc.errors():
        loc = [str(part) for part in error.get("loc", ())]
        if loc[:1] == ["path"]:
            fields.add(loc[1])
        elif loc[:1] == ["body"]:
            # A body that is not JSON has a character position for its
            # location; an unknown key's name is the caller's own text.
            if error.get("type") in {"json_invalid", "extra_forbidden"}:
                fields.add("body")
            else:
                fields.add(".".join(loc[1:]) or "body")
    return sorted(fields) or ["body"]


class _BodyRoute(APIRoute):
    """A route whose 422 names the fields at fault, never the input: the
    default body repeats the prompt, or a file sent as text."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await original(request)
            except RequestValidationError as exc:
                return _invalid_request(_body_fields(exc), _BODY_FIELD_HINTS)

        return handle


_BODY_FIELD_HINTS = {
    "body": "the request body",
    "client_request_id": "client_request_id, 1 to 128 characters; for a message, "
    "no control characters",
    "file": "file, one part of multipart/form-data with a filename",
    "session_id": "session_id, 1 to 256 characters",
}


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
    `GET /sessions/{session_id}`. The owner's check rules decide on the call
    before it is made: `state` is `working`, `denied` (the agent is not called)
    or `waiting_on_owner` until the owner decides. When the agent asks a question,
    the step reads `waiting_on_client` until you answer it with
    `POST /sessions/{session_id}/questions/{question_id}/answer`. Retrying with the same `client_request_id`
    returns the same receipt. At most sixteen send requests are handled at
    once on this Hybro (a step's run does not count); another is refused
    with 429, nothing recorded, retry after `Retry-After` seconds.

    Send the client token as `Authorization: Bearer <token>`. The session
    belongs to the client that opened it. `client_label` is required to open
    a session without a token, and deprecated with one.

    `files` points the step at files of this session, in the order the agent
    receives them as file parts: files added with
    `POST /sessions/{session_id}/files`, and files an earlier step's agent
    returned. The agent gets each file itself, named by its `file_id`. At most
    10, no repeats, only with `session_id` (422 otherwise). An id that is no file
    of this session is `file_not_found`; files over 25 MiB together are
    `files_too_large`; both record nothing. A retry of the same
    `client_request_id` with other files is `request_conflict`. An agent whose
    card does not accept the type of one of the files fails the step without a
    call, with `error.code` `file_not_accepted`.

    `skill_id` names the skill of the agent the step calls, as the catalog
    identifies it: the skill's `id` from the agent's card, or its `name` when
    the `id` is missing, blank or not a string; compared as written. Left
    out, the step calls the agent's first skill, or the whole agent when its
    card lists none. A skill the card does not list when the step starts
    fails the step without calling the agent, with `error.code`
    `skill_not_found`. A retry of the same `client_request_id` with another
    `skill_id` is `request_conflict`.

    A step reads `working` until its agent is done, for at most the owner's
    limit (7 days by default). `time_limit_seconds`, a whole number from 1 to
    315360000 (422 otherwise), gives it a shorter one, whether the agent streams
    or not; the wait for the answer to an agent's question does not count. At
    the limit the step fails with `error.code` `time_limit_exceeded`, and the
    agent is told to stop when it has given a task id. An agent that has given
    none after 10 minutes (the owner's setting) fails the step the same way. A
    retry of the same `client_request_id` with another `time_limit_seconds` is
    `request_conflict`.

    On a 503 `step_store_unavailable`, retry with the same
    `client_request_id`: if the send was recorded, the retry returns its
    receipt.
    """
    try:
        return await sessions.send(request)
    except AppError as exc:
        raise _http_error(
            exc,
            session_id=request.session_id,
            client_request_id=request.client_request_id,
        ) from exc


router.add_api_route(
    "/sessions/messages",
    send_session_message,
    methods=["POST"],
    responses={
        413: {"description": "Request body exceeds 64 KiB"},
        429: {
            "description": "Session send concurrency limit reached; nothing "
            "was recorded; retry after `Retry-After` seconds"
        },
        **_ERRORS,
        **_CLIENT_AUTH,
    },
    route_class_override=_BodyRoute,
)


async def open_session(
    request: SessionOpenRequest, sessions: SessionAccessDependency
) -> SessionOpened:
    """Open a session before its first message.

    The session reads `open` until its first message; send messages to it
    with `POST /sessions/messages` and its `session_id`. `title` names the
    session for you and the owner; without it the first message does. Retrying with
    the same `client_request_id` returns the same session, with the title and
    label of the first open and its current `state` and `updated_at`. An open's
    `client_request_id` and a message's are separate: the same value may name
    both.

    Send the client token as `Authorization: Bearer <token>`. `client_label`
    is required without a token, and deprecated with one.
    """
    try:
        return await sessions.open(request)
    except AppError as exc:
        raise _http_error(exc, client_request_id=request.client_request_id) from exc


router.add_api_route(
    "/sessions",
    open_session,
    methods=["POST"],
    responses={
        413: {"description": "Request body exceeds 64 KiB"},
        **_ERRORS,
        **_CLIENT_AUTH,
    },
    route_class_override=_BodyRoute,
)


_OWNER_READ_FIELD_HINTS = {
    "client_id": "client_id, 1 to 100 client ids of 1 to 128 letters, digits, "
    "'.', '_', ':' or '-'",
    "agent_id": "agent_id, 1 to 100 agent ids of 1 to 256 characters",
    "rule_id": "rule_id, 1 to 256 characters",
    "active_since": "active_since, a date-time with an offset, from 2000-01-01 to "
    "2100-01-01",
    "failed": "failed, true or false",
    "before": "before, the next_cursor of an earlier answer",
    "time_zone": "time_zone, an IANA name such as America/New_York",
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
    agent_id: Annotated[list[SessionIdentifier] | None, Query(max_length=100)] = None,
    rule_id: SessionIdentifier | None = None,
    active_since: ActiveSince | None = None,
    failed: bool = False,
    before: SessionListCursor | None = None,
) -> SessionListResponse:
    """List the owner's 100 most recently active sessions. The sessions that wait
    for the owner and are not among those come first, the longest wait first.

    `client_id`, repeatable, 1 to 100 values: only the sessions of these
    clients; `no_token` names the callers without a token. An
    unknown id lists none. `agent_id`, repeatable, 1 to 100 values: the sessions
    with a message to one of these agents. `rule_id`: the sessions with a message
    that this check rule denied or asked about, which may be another message than
    the one `agent_id` found. `active_since`, a date-time with an offset: the
    sessions last active then or later. `failed=true`: the sessions whose last
    message failed, closed ones too, as `GET /sessions/usage` counts them; give
    `active_since` with it, because it reads every session that fits the rest. A
    session must fit every parameter given.

    `has_more` is true when more sessions match than the 100 most recently active;
    `next_cursor` is then the `before` that reads the next 100 older ones, with the
    same filters and without the waiting ones first. `total` counts every session
    that matches. A bad parameter is 422 `invalid_request`.
    """
    try:
        return await sessions.list_sessions(
            client_ids=client_id,
            agent_ids=agent_id,
            rule_id=rule_id,
            active_since=active_since,
            failed=failed,
            before=before,
        )
    except AppError as exc:
        raise _http_error(exc) from exc


router.add_api_route(
    "/sessions",
    list_sessions,
    methods=["GET"],
    responses={
        **_OWNER_AUTH,
        403: {"description": "Only the owner"},
        422: {
            "model": SessionInvalidRequest,
            "description": "A parameter is empty or not of its form, or "
            "`client_id` or `agent_id` is given more than 100 times",
        },
    },
    route_class_override=_OwnerReadRoute,
)


async def get_session_usage(
    sessions: OwnerSessionAccessDependency, time_zone: Annotated[TimeZone, Query()]
) -> SessionUsage:
    """Return what the owner's sessions of the last 30 days came to: by day, agent,
    client and check rule.

    `time_zone`, an IANA name such as `America/New_York`, sets where a day starts; a
    session counts on the day of its last activity. A missing or unknown name is 422
    `invalid_request`. `since` is the start of the first day: with it as
    `active_since`, `GET /sessions` lists the same sessions.
    """
    try:
        return await sessions.usage(time_zone=time_zone)
    except AppError as exc:
        raise _http_error(exc) from exc


# Before "/sessions/{session_id}", which matches this path too.
router.add_api_route(
    "/sessions/usage",
    get_session_usage,
    methods=["GET"],
    responses={
        **_OWNER_AUTH,
        403: {"description": "Only the owner"},
        422: {
            "model": SessionInvalidRequest,
            "description": "`time_zone` is missing or no time zone",
        },
    },
    route_class_override=_OwnerReadRoute,
)


# Before "/sessions/{session_id}", which matches this path too.
@router.get(
    "/sessions/mine",
    dependencies=[Depends(require_client_token)],
    responses=_CLIENT_AUTH,
)
async def list_own_sessions(sessions: SessionAccessDependency) -> ClientSessionList:
    """List your 50 most recently active sessions, newest first, closed ones included.

    `has_more` is true when you have more. It always needs a client token, also
    while this Hybro does not require one: without a token it is 401
    `client_token_required`.
    """
    try:
        return await sessions.list_sessions()
    except AppError as exc:
        raise _http_error(exc) from exc


@router.get(
    "/sessions/{session_id}",
    responses={**_ERRORS, **_CLIENT_AUTH, **_RESULT_READ_UNAVAILABLE},
)
async def check_session(
    session_id: SessionIdentifier, sessions: SessionAccessDependency
) -> SessionStatus:
    """Return the session state and its history: each client message, oldest
    first, and the agents' final replies.

    Each history entry carries `error`, why the call to the agent did not
    succeed; `reason` of a failed entry is its error code. A message whose step
    its client canceled reads `failed` with reason `canceled:client_canceled`,
    one the session's close canceled reads `closed`, one the owner's check rule
    denied reads `denied`, and one the owner refused reads `rejected`; these
    have no `error`. While the owner has to allow a call, its message reads
    `waiting_on_owner`. While the agent waits for your answer, it reads
    `waiting_on_client` and has the agent's `question`. Without an answer in time
    either fails with `question_expired`."""
    try:
        return await sessions.check(session_id)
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

    `step_id` is the message's `client_request_id`. `error` says why the
    call to the agent did not succeed; `reason` of a failed Step is its error
    code. A Step its client canceled reads `failed` with reason
    `canceled:client_canceled`, one the session's close canceled reads
    `closed`, one the owner's check rule denied reads `denied`, and one the
    owner refused reads `rejected`; these have no `error`. While the owner has
    to allow the call, the Step reads `waiting_on_owner`. While the agent waits for
    your answer, it reads `waiting_on_client`, and `question` is the question:
    answer it with `POST /sessions/{session_id}/questions/{question_id}/answer`.
    Right after an answer it can read `waiting_on_client` with no `question` for a
    moment."""
    try:
        return await sessions.step(session_id, step_id)
    except AppError as exc:
        raise _http_error(exc, session_id=session_id, step_id=step_id) from exc


@router.post(
    "/sessions/{session_id}/steps/{step_id:path}/cancel",
    responses={**_ERRORS, **_CLIENT_AUTH, **_RESULT_READ_UNAVAILABLE},
)
async def cancel_session_step(
    session_id: SessionIdentifier,
    step_id: SessionIdentifier,
    sessions: SessionAccessDependency,
) -> SessionStepStatus:
    """Cancel one Step of the session and return it.

    A working Step, or one that waits, ends at once and reads
    `failed` with reason `canceled:client_canceled`. Hybro then closes the call, if
    there is one, and, when the agent has given a task id, tells it once to
    cancel that task. The agent may ignore it; its result is dropped. A Step that has ended is returned as it
    reads; cancel is idempotent. The other Steps of the session keep running.
    After a 503 `step_store_unavailable` a retry is safe.
    """
    try:
        return await sessions.cancel_step(session_id, step_id)
    except AppError as exc:
        raise _http_error(exc, session_id=session_id, step_id=step_id) from exc


@router.post("/sessions/{session_id}/close", responses={**_ERRORS, **_CLIENT_AUTH})
async def close_session(
    session_id: SessionIdentifier, sessions: SessionAccessDependency
) -> SessionClosed:
    """Close the session and cancel every step that has not ended.

    Both happen at once: the canceled steps read `closed`. Hybro then stops
    each step's call as a cancel does. A closed session takes no further
    message (`session_closed`) and can still be read. Closing it again
    changes nothing. After a 503 `step_store_unavailable` a retry is safe.
    """
    try:
        return await sessions.close(session_id)
    except AppError as exc:
        raise _http_error(exc, session_id=session_id) from exc


@router.delete(
    "/sessions/{session_id}",
    responses={**_ERRORS, **_CLIENT_AUTH, **_RESULT_READ_UNAVAILABLE},
)
async def delete_session(
    session_id: SessionIdentifier, sessions: SessionAccessDependency
) -> SessionDeleted:
    """Delete the session and all its data, permanently.

    Its steps, replies, files and events are deleted at once, or nothing is. Hybro
    then stops the call of each step that had not ended, as a cancel does. The
    session reads as not found, and a second delete is `session_not_found`.
    Hybro also forgets the session's request ids: a repeated send that opened
    the session opens a new one and calls the agent again. After a 503
    `step_store_unavailable` a retry is safe.
    """
    try:
        return await sessions.delete(session_id)
    except AppError as exc:
        raise _http_error(exc, session_id=session_id) from exc


async def add_session_file(
    session_id: SessionIdentifier,
    file: UploadFile,
    sessions: SessionAccessDependency,
) -> SessionFile:
    """Add one file to the session, for its steps to point at with `files`.

    `multipart/form-data` with one part, `file`: at most 5 MiB, in a body of at
    most 6 MiB. Returns the file's `file_id`, its `name` (the last part of the
    path, cut to 255 characters), its `mime_type` and `size_bytes`. A file never
    changes, and stays until the session is deleted. There is no idempotency key:
    a retry stores a second copy.

    At most four files are added at once on this Hybro; another is refused with
    429; retry after `Retry-After` seconds.
    """
    try:
        return await sessions.add_file(
            session_id,
            name=file.filename,
            mime_type=file.content_type,
            # One byte more than the limit shows a file over it.
            content=await file.read(MAX_SESSION_FILE_BYTES + 1),
        )
    except AppError as exc:
        raise _http_error(exc, session_id=session_id) from exc


router.add_api_route(
    "/sessions/{session_id}/files",
    add_session_file,
    methods=["POST"],
    responses={
        **_ERRORS,
        **_CLIENT_AUTH,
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
            "nothing was stored; retry after `Retry-After` seconds"
        },
        503: {
            "model": SessionErrorResponse,
            "description": "Clients or the owner are unavailable, or the file "
            "store (file_store_unavailable) or the step store "
            "(step_store_unavailable) is; retry",
        },
    },
    route_class_override=_BodyRoute,
)


@router.get(
    "/sessions/{session_id}/files/{file_id}/content",
    response_class=StreamingResponse,
    responses={
        200: {
            "content": {
                "application/octet-stream": {
                    "schema": {"type": "string", "format": "binary"}
                }
            },
            "description": "The file's bytes, as an attachment of its own type",
        },
        **_ERRORS,
        **_CLIENT_AUTH,
        503: {
            "model": SessionErrorResponse,
            "description": "Clients or the owner are unavailable, or the file "
            "store (file_store_unavailable) or the step store "
            "(step_store_unavailable) is; retry",
        },
    },
)
async def read_session_file(
    session_id: SessionIdentifier, file_id: str, sessions: SessionAccessDependency
) -> FileDownload:
    """Download a file of the session: one the client added, or one an agent
    returned (`reply_files` of its step). A closed session's files can still be
    read. An id that is no file of this session is 404 `file_not_found`.
    """
    try:
        file, content = await sessions.read_file(
            session_id, file_id, chunk_size=DOWNLOAD_CHUNK_BYTES
        )
    except AppError as exc:
        raise _http_error(exc, session_id=session_id) from exc
    return FileDownload(
        content,
        name=file.name,
        mime_type=file.mime_type,
        size_bytes=file.size_bytes,
    )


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

    def __init__(self, stream: SessionEventStream) -> None:
        self._body = _encode(stream)
        self._stream = stream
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
                # Ends the stream's loop and its wait on the log.
                await self._body.aclose()
            finally:
                self._stream.close()


async def follow_session_events(
    session_id: SessionIdentifier,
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

    - `step_state` (`SessionStepEvent`): a Step is `working`,
      `waiting_on_owner`, or `waiting_on_client` with the agent's `question`; an
      ended state
      (`SessionStepEnded`) adds the text, the agent, the reply and the
      times, as `GET` of the Step reads.
    - `session_closed` (`SessionClosedEvent`), without an id: the session is
      closed. The steps the close canceled come before it, and nothing but
      `stream_end` after it.
    - `stream_end` (`SessionStreamEnd`), without an id, the last event:
      `closed` when the session is closed and everything was sent, `deleted`
      when the session is gone, `unauthorized` when the client's token is no
      longer current, or `restart` when Hybro stops; reconnect with
      `Last-Event-ID`.

    Only what the other Client API routes show is sent. A comment line keeps
    the connection open every 15 s. At most 256 streams are open on this
    Hybro; another is refused with 429 `stream_limit`.
    """
    try:
        cursor = _cursor(after, last_event_id)
    except _BadLastEventId:
        return _invalid_request([_LAST_EVENT_ID], _EVENTS_FIELD_HINTS)
    try:
        stream = await sessions.follow(
            session_id, after=cursor, still_current=still_current
        )
    except AppError as exc:
        error = _http_error(exc, session_id=session_id)
        if exc.code == "stream_limit":
            error.headers = {"Retry-After": "5"}
        raise error from exc
    return SessionEventsResponse(stream)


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
            "description": "Clients or the owner are unavailable, or the step "
            "store is (step_store_unavailable); retry",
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
    """Return the owner's view of a session; `conversation_id` is null.

    `waiting_question` is the oldest check rule's question that waits for the
    owner, with the whole prompt, or null."""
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
    agent, state, result and timing, and its questions with their outcome: the
    check rule's, and the agent's with the client's answer. The answer to a
    sign-in request is not stored and not shown. `duration_ms` is the call's time
    without the waits for the client's answers.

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


class _AnswerRoute(APIRoute):
    """An answer, whose 422 names the field at fault, never the input."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await original(request)
            except RequestValidationError as exc:
                # The first part of a location is ours; a deeper one need not be.
                fields = {field.split(".")[0] for field in _body_fields(exc)}
                return _invalid_request(
                    _owner_read_fields(exc) or sorted(fields), _ANSWER_FIELD_HINTS
                )

        return handle


_ANSWER_FIELD_HINTS = {
    "answer": "answer, approve or refuse, for a question that asks for approval",
    "body": "the request body",
    "items": "items, one value of the right form for each item of the question",
    "text": "text, 1 to 10000 characters and not blank",
    "session_id": "session_id, 1 to 256 characters",
    "question_id": "question_id, 1 to 256 characters",
}


async def answer_agent_question(
    session_id: SessionIdentifier,
    question_id: SessionIdentifier,
    body: SessionQuestionAnswer,
    sessions: SessionAccessDependency,
) -> Response | SessionQuestionAnswered:
    """Answer the question of the agent that a step waits for.

    The body is exactly one of:

    - `{"text": "..."}`, 1 to 10000 characters, for every question: the agent gets
      it as written.
    - `{"items": [{"item_id", "value"}]}`, for a question with `items`: one entry
      for each item, an optional one may be left out. `value` is text, `{"choice"}`
      or `{"other"}`, `{"choices", "other"}`, or a boolean for a confirmation.
    - `{"answer": "approve" | "refuse"}`, for a question of kind `permission`.

    The response comes when the answer is recorded, before it is sent to the agent;
    the step then reads `working`, and shows what follows. It is sent once. The
    answer to a `sign_in` question is not stored.

    A question that was answered, canceled or expired is 409
    `question_not_pending`, also for the same answer again. After a lost response
    or a 503 read the step: if it still shows this `question_id`, the answer was not
    taken, so send it again. An unknown question, and one that a check rule asked
    the owner, is 404 `question_not_found`. At most sixteen answers are handled at
    once on this Hybro; another is refused with 429, nothing done.
    """
    try:
        return await sessions.answer(session_id, question_id, body)
    except AppError as exc:
        if exc.code == "invalid_request":
            return _invalid_request(exc.details["fields"], _ANSWER_FIELD_HINTS)
        raise _http_error(exc, session_id=session_id, question_id=question_id) from exc


router.add_api_route(
    "/sessions/{session_id}/questions/{question_id}/answer",
    answer_agent_question,
    methods=["POST"],
    response_model=SessionQuestionAnswered,
    responses={
        **_ERRORS,
        **_CLIENT_AUTH,
        404: {
            "model": SessionErrorResponse,
            "description": "No such session (session_not_found), or no such "
            "question for its client (question_not_found)",
        },
        409: {
            "model": SessionErrorResponse,
            "description": "The question no longer waits (question_not_pending)",
        },
        413: {"description": "Request body exceeds 32 MiB"},
        422: {
            "model": SessionInvalidRequest,
            "description": "The body is not one of text, items and answer, the "
            "question does not take it, or a path parameter is invalid",
        },
        429: {
            "description": "Answer concurrency limit reached; nothing was done; "
            "retry after `Retry-After` seconds"
        },
    },
    route_class_override=_AnswerRoute,
)


async def answer_session_question(
    session_id: SessionIdentifier,
    question_id: SessionIdentifier,
    request: OwnerQuestionAnswer,
    sessions: OwnerSessionAccessDependency,
) -> SessionQuestionAnswered:
    """Answer a check rule's question as the owner: allow the agent call or not.

    `approve` looks the agent up again and calls it; the step then reads
    `working`. An agent that a send would now refuse fails the step with that
    error code. `refuse` ends the step, which reads `rejected`. A question that
    was answered, canceled or expired is 409 `question_not_pending`, also for a
    repeated answer. After a 503 `step_store_unavailable` read the record: the
    question is there while it still waits.
    """
    try:
        return await sessions.answer_question(session_id, question_id, request.answer)
    except AppError as exc:
        raise _http_error(exc, session_id=session_id, question_id=question_id) from exc


router.add_api_route(
    "/sessions/{session_id}/record/questions/{question_id}/answer",
    answer_session_question,
    methods=["POST"],
    responses={
        **_ERRORS,
        **_OWNER_AUTH,
        404: {
            "model": SessionErrorResponse,
            "description": "No such session (session_not_found), or no such "
            "question in it (question_not_found)",
        },
        409: {
            "model": SessionErrorResponse,
            "description": "The question no longer waits (question_not_pending)",
        },
        422: {
            "model": SessionInvalidRequest,
            "description": "The body is not one `answer`, or a path parameter "
            "is invalid",
        },
    },
    route_class_override=_AnswerRoute,
)


@router.post(
    "/sessions/{session_id}/record/close",
    responses={**_ERRORS, **_OWNER_AUTH},
)
async def close_session_record(
    session_id: SessionIdentifier, sessions: OwnerSessionAccessDependency
) -> SessionClosed:
    """Close any client's session as the owner, and cancel every step that has
    not ended."""
    try:
        return await sessions.close(session_id)
    except AppError as exc:
        raise _http_error(exc, session_id=session_id) from exc


@router.delete(
    "/sessions/{session_id}/record",
    responses={**_ERRORS, **_OWNER_AUTH},
)
async def delete_session_record(
    session_id: SessionIdentifier, sessions: OwnerSessionAccessDependency
) -> SessionDeleted:
    """Delete any client's session and all its data as the owner, permanently.

    Works like the client's delete: all of it goes at once, or nothing does, and
    Hybro then stops the call of each step that had not ended. A second delete is
    `session_not_found`. After a 503 `step_store_unavailable` a retry is safe.
    """
    try:
        return await sessions.delete(session_id)
    except AppError as exc:
        raise _http_error(exc, session_id=session_id) from exc


mark_declared_owner(router, __name__)
