"""The Sessions of Hybro 0.2.19 to 0.4.10, copied to the records of today at start;
then the old records are deleted.

``copy_released_sessions`` reads the old ``sessions``, ``rooms``,
``room_user_messages`` and ``orchestrator_runs`` and writes none of them. Each
request becomes one ended Step with its Event, under the client "No token", so its
id never runs again. The old Run says how the request ended; one still open then
fails ``interrupted``.

A crash at any point is safe. A Session with a record is complete; for one without,
its Event counter says how many of its requests are copied. ``migration_markers``
keeps the ``_id`` of the last old Session handled: a deleted Session does not come
back, and one that 0.4.10 opened later is still copied.

A request that cannot be read becomes a failed Step, and a Session record that cannot
be read is not copied; both are logged, and neither stops the start. A failed read or
commit does. The next start then goes on.

``delete_released_sessions`` runs later in every start. An install that has a Session
of a Clerk user, which is not copied, keeps all old records.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    StringConstraints,
    ValidationError,
    model_validator,
)

from account.protocols import OWNER_USER_ID
from client.protocols import NO_TOKEN_CLIENT_ID
from common.observability import events as E
from common.observability import get_logger, log_id
from common.protocols import MongoDAL
from common.utils.time import ensure_utc, utcnow
from events import Change, EventLog
from models.session import SessionClosedEvent, SessionMessageRequest
from session.models import SessionRecord, StepRecord, StepState
from session.repository import (
    STEPS_COLLECTION,
    MongoSessionRepository,
    MongoStepRepository,
)
from session.steps import ended_frame, request_fingerprint, whole_ms

logger = get_logger(__name__)

MARKERS_COLLECTION = "migration_markers"
MARKER_ID = "core_sessions_copy"
SESSION_PAGE = 50
# Of one commit: about 5 MB with every text at its limit, which fits the cache of
# the image's MongoDB.
REQUEST_PAGE = 10
# The longest prompt or reply that a release stored.
TEXT_LIMIT = 32_000

_ERRORS = {
    "internal_error": "The run could not be completed.",
    "budget_exhausted": "The run exhausted its execution budget.",
    "interrupted": "Hybro stopped during the Agent call.",
    "run_not_started": "The request did not start.",
    "record_unreadable": "Hybro could not read this request.",
    "session_closed": "The Session was closed.",
    "refused_by_owner": "The owner refused the agent call.",
}
_CANCELED = "The request was canceled."
# A Run in any other status is still open.
_ENDED = ("completed", "failed", "budget_exhausted", "canceled")
# How a Run's tool result says that its question was not answered.
_REJECTED = ("hitl_canceled", "canonical_hitl_canceled")

# Used only by the releases. ``sessions`` is last: until it goes, a start finds there
# what the log must name and whether a Clerk user has a Session.
_OLD_COLLECTIONS = (
    "session_steps",
    "orchestrator_runs",
    "orchestrator_run_events",
    "orchestrator_recovery_leases",
    "orchestrator_agent_tool_bindings",
    "orchestrator_agent_calls",
    "orchestrator_a2a_observations",
    "orchestrator_a2a_observation_conflicts",
    "orchestrator_hitl_interactions",
    "hitl_interactions",
    "hitl_resume_commands",
    "sessions",
)
# Room chat's too: only the rows of the Sessions' rooms go. The field names the room.
_ROOM_ROWS = {
    "room_user_messages": "room_id",
    "room_agent_messages": "room_id",
    "room_events": "room_id",
    "room_event_seq": "_id",
    "hitl_requests": "room_id",
    "orchestrator_room_epochs": "room_id",
    "runs": "room_id",
    "run_events": "room_id",
}

Time = Annotated[datetime, AfterValidator(ensure_utc)]
Text = Annotated[str, StringConstraints(max_length=TEXT_LIMIT)]


class _Old(BaseModel):
    """The fields of an old record that the copy reads, with the releases' types."""

    model_config = ConfigDict(strict=True, frozen=True)


class _Request(_Old):
    client_request_id: str
    user_message_id: str
    sent_at: Time


class _Session(_Old):
    session_id: str
    client_label: str
    title: str | None = None
    conversation_id: str | None = None
    creation_request_id: str | None = None
    requests: list[_Request]
    status: Literal["open", "closed"]
    opened_at: Time
    last_activity_at: Time
    closed_at: Time | None = None

    @model_validator(mode="after")
    def _ids_are_unique(self) -> Self:
        # A Step's id is one of the two.
        ids = [
            given
            for request in self.requests
            for given in (request.client_request_id, request.user_message_id)
        ]
        if len(set(ids)) != len(ids):
            raise ValueError("an id is there twice")
        return self


class _Content(_Old):
    message_text: Text


class _Scope(_Old):
    agent_ids: list[str]


class _Info(_Old):
    candidate_agent_ids: list[str] | None = None
    # Read only without the candidates.
    agent_scope: Any = None


class _Message(_Old):
    message_content: _Content
    extend_info: _Info

    def agent_id(self) -> str:
        """The one agent the request named. A send whose second write failed left
        only ``agent_scope``."""
        info = self.extend_info
        if info.candidate_agent_ids:
            return info.candidate_agent_ids[0]
        return _Scope.model_validate(info.agent_scope).agent_ids[0]


class _Result(_Old):
    error_message: str | None = None


class _Entry(_Old):
    buffered_terminal_result: _Result | None = None


class _Batch(_Old):
    entries: list[_Entry]


class _TextPart(_Old):
    text: str


class _Final(_Old):
    content: list[dict[str, Any]]
    created_at: Time

    def text(self) -> str | None:
        text = "".join(
            _TextPart.model_validate(part).text
            for part in self.content
            if part.get("kind") == "text"
        )
        if len(text) > TEXT_LIMIT:
            raise ValueError("the reply is too long")
        return text.strip() or None


class _Run(_Old):
    status: str
    # Of several kinds; only the final message is read.
    transcript: list[dict[str, Any]]
    proposed_final_message_id: str | None = None
    tool_batches: list[_Batch] = []
    cancellation_cause: str | None = None
    updated_at: Time

    def final(self) -> _Final:
        message_id = self.proposed_final_message_id
        if message_id is None:
            raise ValueError("a completed Run names its final message")
        return _Final.model_validate(_row(self.transcript, "message_id", message_id))

    def rejected(self) -> bool:
        """Whether the owner refused the agent's question."""
        return any(
            entry.buffered_terminal_result is not None
            and entry.buffered_terminal_result.error_message in _REJECTED
            for batch in self.tool_batches
            for entry in batch.entries
        )


def _row(rows: Sequence[dict[str, Any]], field: str, value: Any) -> Any:
    return next((row for row in rows if row.get(field) == value), None)


def _error(code: str) -> dict[str, str]:
    return {"code": code, "message": _ERRORS.get(code, _CANCELED)}


def _outcome(run: _Run, *, closed: bool) -> tuple[StepState, str]:
    """How a Run without a reply ended: the Step's state and its error's code."""
    if run.status == "budget_exhausted":
        return "failed", "budget_exhausted"
    if run.status == "failed":
        return "failed", "internal_error"
    if closed:
        # Before a refusal: the close canceled a waiting question too.
        return "canceled", "session_closed"
    if run.status != "canceled":
        return "failed", "interrupted"
    if run.rejected():
        return "denied", "refused_by_owner"
    if run.cancellation_cause is None:
        raise ValueError("a canceled Run has a cause")
    return "canceled", run.cancellation_cause


def _end(run: _Run, *, closed: bool, at: datetime) -> dict[str, Any]:
    """The fields of the Step whose Run this is. ``closed``: it is the last request
    of a closed Session. ``at`` is when a Run that is still open ends."""
    if run.status == "completed":
        final = run.final()
        return {
            "state": "done",
            "result": final.text(),
            "error": None,
            "finished_at": final.created_at,
        }
    state, code = _outcome(run, closed=closed)
    return {
        "state": state,
        "error": _error(code),
        "finished_at": run.updated_at if run.status in _ENDED else at,
    }


def _agent_name(room: dict[str, Any] | None, agent_id: str) -> str | None:
    names = (room or {}).get("room_agent_set")
    name = names.get(agent_id) if isinstance(names, dict) else None
    return name if isinstance(name, str) else None


@dataclass(frozen=True, slots=True)
class _Page:
    """What the copy read for some requests of a Session."""

    requests: list[_Request]
    room: dict[str, Any] | None
    messages: list[dict[str, Any]]
    runs: list[dict[str, Any]]
    # The request ids that another Session's Step has.
    taken: set[str]


def _step(
    session: _Session, request: _Request, page: _Page, at: datetime
) -> tuple[StepRecord, Exception | None]:
    """The request's Step, always an ended one; and why the rest of its records
    could not be read. No database call is made here: a failed one is no such
    error."""
    request_id = request.client_request_id
    opened = request_id == session.creation_request_id
    step = StepRecord(
        session_id=session.session_id,
        step_id=request.user_message_id if request_id in page.taken else request_id,
        client_id=NO_TOKEN_CLIENT_ID,
        opened_session=opened,
        prompt="",
        agent_id=None,
        agent_name=None,
        subnet_id=None,
        skill_id=None,
        skill_name=None,
        time_limit_seconds=None,
        # Matches no request: a retry is refused.
        fingerprint="",
        state="failed",
        sent_at=request.sent_at,
        call_id=None,
        seq=0,
        error=_error("record_unreadable"),
        finished_at=request.sent_at,
    )
    try:
        message = _Message.model_validate(
            _row(page.messages, "message_id", request.user_message_id)
        )
        prompt, agent_id = message.message_content.message_text, message.agent_id()
        step = replace(
            step,
            prompt=prompt,
            agent_id=agent_id,
            agent_name=_agent_name(page.room, agent_id),
            fingerprint=request_fingerprint(
                SessionMessageRequest.model_construct(
                    client_request_id=request_id,
                    agent_id=agent_id,
                    text=prompt,
                )
            ),
        )
        run = _row(page.runs, "client_request_id", request_id)
        if run is None:
            return replace(step, error=_error("run_not_started")), None
        closed = session.status == "closed" and request is session.requests[-1]
        end = _end(_Run.model_validate(run), closed=closed, at=at)
        return replace(step, **end), None
    except Exception as exc:
        return step, exc


async def _uncopied(
    records: MongoSessionRepository, rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The old Sessions among ``rows`` that have no record of today."""
    ids = [row.get("session_id") for row in rows]
    copied = await records.by_ids(
        [given for given in ids if isinstance(given, str)], client_ids=None
    )
    done = [record.session_id for record in copied]
    return [row for row, given in zip(rows, ids, strict=True) if given not in done]


class _Copy:
    """One start's copy, with the counts it logs."""

    def __init__(self, mongo: MongoDAL, events: EventLog) -> None:
        self._mongo = mongo
        self._events = events
        self._sessions = MongoSessionRepository(mongo)
        self._steps = MongoStepRepository(mongo)
        self.sessions = 0
        self.requests = 0

    async def run(self) -> None:
        markers = self._mongo.collection(MARKERS_COLLECTION)
        marker = await markers.find_one({"_id": MARKER_ID})
        query: dict[str, Any] = {"owner_user_id": OWNER_USER_ID}
        if marker is not None:
            query["_id"] = {"$gt": marker["last_id"]}
        while True:
            rows = await self._mongo.collection("sessions").find(
                query,
                projection={"session_id": 1},
                sort=[("_id", 1)],
                limit=SESSION_PAGE,
            )
            for row in await _uncopied(self._sessions, rows):
                await self._session(row["_id"])
            if rows:
                last_id = rows[-1]["_id"]
                await markers.update_one(
                    {"_id": MARKER_ID}, {"$set": {"last_id": last_id}}, upsert=True
                )
                query["_id"] = {"$gt": last_id}
            if len(rows) < SESSION_PAGE:
                return

    async def _session(self, stored_id: Any) -> None:
        document = await self._mongo.collection("sessions").find_one({"_id": stored_id})
        if document.get("requests", []) == []:
            # From an unreleased build, or a crash before the first request.
            return
        try:
            session = _Session.model_validate(document)
        except ValidationError as exc:
            self._unreadable(document.get("session_id"), stored_id, None, exc)
            return
        room = await self._mongo.collection("rooms").find_one(
            {"room_id": session.conversation_id}, projection={"room_agent_set": 1}
        )
        # Event 1 is the open, and each Step has one.
        first = max(await self._events.last_seq(session.session_id) - 1, 0)
        for start in range(first, len(session.requests), REQUEST_PAGE):
            requests = session.requests[start : start + REQUEST_PAGE]
            page = await self._read(session, requests, room)
            await self._write(session, stored_id, page, first=start == 0)
        self.sessions += 1

    async def _read(
        self,
        session: _Session,
        requests: list[_Request],
        room: dict[str, Any] | None,
    ) -> _Page:
        request_ids = [request.client_request_id for request in requests]
        message_ids = [request.user_message_id for request in requests]
        messages = await self._mongo.collection("room_user_messages").find(
            {"room_id": session.conversation_id, "message_id": {"$in": message_ids}},
            projection={"message_id": 1, "message_content": 1, "extend_info": 1},
            limit=len(requests),
        )
        runs = await self._mongo.collection("orchestrator_runs").find(
            {
                "room_id": session.conversation_id,
                "client_request_id": {"$in": request_ids},
            },
            projection=dict.fromkeys(("client_request_id", *_Run.model_fields), 1),
            limit=len(requests),
        )
        taken = await self._mongo.collection(STEPS_COLLECTION).find(
            {"client_id": NO_TOKEN_CLIENT_ID, "step_id": {"$in": request_ids}},
            projection={"step_id": 1},
            limit=len(requests),
        )
        return _Page(requests, room, messages, runs, {row["step_id"] for row in taken})

    async def _write(
        self, session: _Session, stored_id: Any, page: _Page, *, first: bool
    ) -> None:
        """Commit the page's Steps with their Events, after the open with the first
        page; and with the last one the close and the Session's record."""
        at = whole_ms(utcnow())
        read = [_step(session, request, page, at) for request in page.requests]
        steps = [step for step, _exc in read]
        errors = [exc for _step, exc in read if exc is not None]
        if errors:
            self._unreadable(session.session_id, stored_id, len(errors), errors[0])
        last = page.requests[-1] is session.requests[-1]

        async def write(change: Change) -> None:
            if first:
                opener = next((s.step_id for s in steps if s.opened_session), None)
                await change.event(
                    record="session",
                    record_id=session.session_id,
                    state="open",
                    data={},
                    client_request_id=opener,
                )
            for step in steps:
                seq = await change.event(
                    record="step",
                    record_id=step.step_id,
                    state=step.state,
                    data=ended_frame(step),
                    step_id=step.step_id,
                    client_request_id=step.step_id,
                )
                await self._steps.create(change, replace(step, seq=seq))
            if last:
                await self._finish(change, session)

        await self._events.commit(session.session_id, write)
        self.requests += len(steps)

    async def _finish(self, change: Change, session: _Session) -> None:
        if session.status == "closed":
            await change.event(
                record="session",
                record_id=session.session_id,
                state="closed",
                data=SessionClosedEvent(
                    session_id=session.session_id, closed_at=session.closed_at
                ).model_dump(mode="json"),
            )
        await self._sessions.create(
            change,
            SessionRecord(
                session_id=session.session_id,
                client_id=NO_TOKEN_CLIENT_ID,
                client_label=session.client_label,
                title=session.title,
                status=session.status,
                opened_at=session.opened_at,
                last_activity_at=session.last_activity_at,
                closed_at=session.closed_at,
            ),
        )

    @staticmethod
    def _unreadable(
        session_id: Any, stored_id: Any, requests: int | None, exc: Exception
    ) -> None:
        # The log keeps an exception's class and place, not its message.
        logger.emit(
            E.RELEASED_SESSION_UNREADABLE,
            exc=exc,
            session_id=log_id(session_id),
            stored_id=log_id(str(stored_id)),
            requests=requests,
        )


async def copy_released_sessions(mongo: MongoDAL, events: EventLog) -> None:
    """Copy what earlier starts have not; safe to run again after any failure."""
    copy = _Copy(mongo, events)
    await copy.run()
    logger.emit(
        E.RELEASED_SESSIONS_COPIED, sessions=copy.sessions, requests=copy.requests
    )


async def _name_uncopied(mongo: MongoDAL) -> int:
    """Log each old Session without a record of today; how many old ones there are."""
    records = MongoSessionRepository(mongo)
    query: dict[str, Any] = {}
    count = 0
    while rows := await mongo.collection("sessions").find(
        query, projection={"session_id": 1}, sort=[("_id", 1)], limit=SESSION_PAGE
    ):
        for row in await _uncopied(records, rows):
            logger.emit(
                E.RELEASED_SESSION_NOT_COPIED,
                session_id=log_id(row.get("session_id")),
                stored_id=log_id(str(row["_id"])),
            )
        count += len(rows)
        query = {"_id": {"$gt": rows[-1]["_id"]}}
    return count


async def _delete_rooms(mongo: MongoDAL) -> None:
    """Delete the Sessions' rooms, each after its rows: a room that is still there
    tells the next start that rows may be left."""
    rooms = mongo.collection("rooms")
    while rows := await rooms.find(
        {"owner_product": "session"}, projection={"room_id": 1}, limit=SESSION_PAGE
    ):
        # ``None`` would also match the rows that name no room.
        room_ids = [
            row["room_id"] for row in rows if isinstance(row.get("room_id"), str)
        ]
        for name, field in _ROOM_ROWS.items():
            await mongo.collection(name).delete_many({field: {"$in": room_ids}})
        await rooms.delete_many({"_id": {"$in": [row["_id"] for row in rows]}})


async def delete_released_sessions(mongo: MongoDAL) -> None:
    """Delete for good what the releases stored of their Sessions, after the copy;
    safe to run again after any failure. An install that has a Session of a Clerk
    user keeps all of it."""
    clerk = {"owner_user_id": {"$type": "string", "$ne": OWNER_USER_ID}}
    if await mongo.collection("sessions").find_one(clerk, projection={"_id": 1}):
        return
    count = await _name_uncopied(mongo)
    await _delete_rooms(mongo)
    for name in _OLD_COLLECTIONS:
        await mongo.collection(name).raw_collection.drop()
    if count:
        logger.emit(E.RELEASED_SESSIONS_DELETED, sessions=count)


__all__ = ["MARKER_ID", "copy_released_sessions", "delete_released_sessions"]
