"""Public payloads for client sessions with the owner's agents.

A session is a conversation that a client of the instance owner opens through
the API or MCP. The client addresses one agent per message; the owner approves
or rejects agent interactions in the Hybro app. The client never sees the
conversation container id or the approval question.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    StrictInt,
    StringConstraints,
    field_validator,
    model_validator,
)

from common.idempotency import MAX_CLIENT_REQUEST_ID_LENGTH
from common.utils.time import ensure_utc
from models.file_upload import MAX_ATTACHMENTS_PER_MESSAGE
from models.room import MAX_MESSAGE_LENGTH

SessionState = Literal[
    "open",
    "completed",
    "working",
    "waiting_on_owner",
    "waiting_on_client",
    "rejected",
    "denied",
    "failed",
    "closed",
]

SessionIdentifier = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)
]
# A client id in the owner's list filter: every client id (``client_`` and 24
# hex, ``no_token``, ``hybro_orchestrator``) matches.
ClientIdFilter = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._:-]{1,128}$")]


def _not_a_number(value: str) -> str:
    # Pydantic reads a number as a Unix time. Only a date-time has a colon.
    if ":" not in value:
        raise ValueError("not a date-time")
    return value


# The limits keep a time inside what a date and MongoDB hold.
ActiveSince = Annotated[
    AwareDatetime,
    Field(ge=datetime(2000, 1, 1, tzinfo=UTC), le=datetime(2100, 1, 1, tzinfo=UTC)),
    BeforeValidator(_not_a_number),
]
# A row's last activity in milliseconds, which 13 digits keep inside a date, and
# its session id.
SessionListCursor = Annotated[
    str, StringConstraints(pattern=r"^[0-9]{1,13}\.[A-Za-z0-9_-]{1,256}$")
]


def _known_time_zone(name: str) -> str:
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        # OSError: the name of a folder of zones, such as ``America``.
        raise ValueError("unknown time zone") from None
    return name


TimeZone = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z0-9_+/-]{1,64}$"),
    AfterValidator(_known_time_zone),
]
ClientRequestId = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=MAX_CLIENT_REQUEST_ID_LENGTH
    ),
]
# The id of a message is its Step's id, and so part of the Step's address. The
# app refuses a path with a control character (common.middleware.request_path),
# so such a Step could not be canceled. White space around the id is dropped first.
StepRequestId = Annotated[
    ClientRequestId, StringConstraints(pattern=r"^[^\x00-\x1f\x7f]+$")
]
ClientLabel = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)
]
SessionText = Annotated[str, StringConstraints(max_length=MAX_MESSAGE_LENGTH)]
# A file of a Session, as the file store names it: 32 lowercase hex digits.
FileId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
# A skill of the step's agent, compared with the catalog's identity as written:
# not stripped. Blank is refused by the request.
SkillId = Annotated[str, StringConstraints(min_length=1, max_length=256)]
# The setting's own maximum (common/config/loader.py _MAX_DEADLINE_SECONDS):
# a step's limit is cut to the setting, so nothing above it can apply.
MAX_STEP_TIME_LIMIT_SECONDS = 10 * 365 * 24 * 3600
StepTimeLimit = Annotated[StrictInt, Field(ge=1, le=MAX_STEP_TIME_LIMIT_SECONDS)]
# The largest file a client adds to its Session, as for a chat upload.
MAX_SESSION_FILE_BYTES = 5 * 1024 * 1024
# The most bytes of the files of one Step together.
MAX_STEP_FILES_BYTES = 25 * 1024 * 1024


class SessionMessageRequest(BaseModel):
    """One client message to one agent, opening a session when no handle is given."""

    model_config = ConfigDict(extra="forbid")

    session_id: SessionIdentifier | None = None
    agent_id: SessionIdentifier
    text: SessionText
    subnet_id: SessionIdentifier | None = None
    client_request_id: StepRequestId = Field(
        description=(
            "Your id for this message, 1 to 128 characters without control "
            "characters (U+0000 to U+001F and U+007F). It names the step, also "
            "in the step's address."
        )
    )
    client_label: ClientLabel | None = Field(
        default=None,
        description=(
            "The name the client gives itself. Required to open a session "
            "without a client token; deprecated with a token, where the "
            "client's name is used."
        ),
    )
    files: (
        Annotated[list[FileId], Field(max_length=MAX_ATTACHMENTS_PER_MESSAGE)] | None
    ) = Field(
        default=None,
        description=(
            "Files of this session for the agent, in order: files the client "
            "added with POST /sessions/{session_id}/files and files an earlier "
            "step's agent returned. At most 10, no repeats, together at most "
            "25 MiB: a returned file over 25 MiB can be read but not sent on. "
            "Only on a message to an existing session (session_id); "
            "an empty list is the same as none."
        ),
    )

    skill_id: SkillId | None = Field(
        default=None,
        description=(
            "The skill of the agent this step calls: a skill's `id` from the "
            "agent's card (`skills[].skill_id` in discovery), or its "
            "`name` when its `id` is missing, blank or not a string. Left out, "
            "the step calls the agent's first skill, or the whole agent when "
            "its card lists none. A skill the card does not list when the "
            "step starts fails the step without calling the agent "
            "(`error.code` `skill_not_found`). A retry with another value is "
            "`request_conflict`."
        ),
    )
    time_limit_seconds: StepTimeLimit | None = Field(
        default=None,
        description=(
            "Seconds the agent may work on this step, from 1 to 315360000, "
            "whether it streams or not. The waits for the answers to its "
            "questions do not count. At the limit the step fails with "
            "`error.code` `time_limit_exceeded`, and the agent is told to stop. "
            "Left out, the step runs until its agent is done. Either way it runs "
            "for at most the owner's limit "
            "(`orchestrator_call_wait_ceiling_hours`, default 7 days). A retry "
            "with another value is `request_conflict`."
        ),
    )

    @field_validator("skill_id")
    @classmethod
    def _skill_id_not_blank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("skill_id must not be blank")
        return value

    @model_validator(mode="after")
    def _require_text(self) -> Self:
        # client_label is checked by the session: it is required to open a
        # session only without a client token.
        if not self.text.strip():
            raise ValueError("text must not be blank")
        if self.files:
            if len(set(self.files)) != len(self.files):
                raise ValueError("files must not repeat a file")
            # A session this message opens has no files yet; refusing here
            # reserves no session.
            if self.session_id is None:
                raise ValueError("files need the session_id of an existing session")
        return self


class SessionOpenRequest(BaseModel):
    """Open a session before its first message.

    A retry with the same ``client_request_id`` returns the same session.
    """

    model_config = ConfigDict(extra="forbid")

    client_request_id: ClientRequestId
    client_label: ClientLabel | None = Field(
        default=None,
        description=(
            "The name the client gives itself. Required without a client "
            "token; deprecated with a token, where the client's name is used."
        ),
    )
    title: SessionText | None = Field(
        default=None,
        description=(
            "The session's name, which you and the owner see, cut to one short "
            "line. Without it the first message names the session."
        ),
    )


class SessionFile(BaseModel):
    """A file of a session; a step points at it by ``file_id``."""

    file_id: str
    name: str
    mime_type: str
    size_bytes: int


class SessionStepError(BaseModel):
    """Why a Step's call to its agent did not succeed.

    ``code`` and ``message`` are Hybro's; ``agent_code`` and ``agent_message``
    are the agent's own (the message sanitized and cut to 500 characters; one
    over 32,000 characters is dropped), or null. The message is the one under
    ``hybro.ai/a2a/error``, else the text of the task's ``status.message``.
    ``code`` is ``agent_<status>`` (for example
    ``agent_failed``, ``agent_rejected``, ``agent_expired``,
    ``agent_canceled``) when the agent ended the call, ``file_not_accepted``
    when the agent does not take one of the Step's files, ``file_not_found`` and
    ``file_store_unavailable`` when Hybro could not read one (or, the second,
    store a returned one), ``agent_file_unusable`` when Hybro could not keep a
    file the agent returned, also for a reply too large to read (about 135 MiB,
    which only files reach), ``skill_not_found``
    when the agent's card has no skill the Step names, ``agent_sign_in_required``
    when the agent answered the message, or the fetch of its card, with HTTP 401,
    ``question_limit_reached`` when the agent asked more Questions than a Step
    takes, ``agent_question_unusable`` when Hybro could not use the agent's
    question, ``agent_task_lost`` when the agent no longer has the Step's task, as
    after its restart, or another of Hybro's codes when Hybro could not complete the
    call. The list may grow:
    treat an unknown ``code`` as a failure with no special meaning.
    """

    code: str
    message: str | None = None
    agent_code: str | None = None
    agent_message: str | None = None


class SessionClient(BaseModel):
    """The client that opened a session. "No token" has no token."""

    client_id: str
    name: str
    has_token: bool


class SessionAgent(BaseModel):
    agent_id: str
    name: str | None = None


def _utc(value: datetime | None) -> datetime | None:
    # Stored times come back naive; they are UTC.
    return ensure_utc(value) if value is not None else None


SessionReceiptStatus = Literal["created", "accepted"]

RECEIPT_TIP = (
    "Use session_id to query this session (MCP check_session, or "
    "GET /sessions/{session_id}) for the agents' responses."
)


class SessionMessageResponse(BaseModel):
    """The receipt for one client message, returned as soon as Hybro has it.

    ``created`` opened the session and ``accepted`` recorded a message in an
    existing session. Each message is a Step, named by ``step_id``; the steps
    of one session run at once. Agents' responses come from the query.
    """

    session_id: str
    client_request_id: str
    step_id: str = Field(
        description="The Step this message recorded: its client_request_id."
    )
    agent_id: str
    status: SessionReceiptStatus
    state: SessionState
    message: str
    created_at: datetime
    updated_at: datetime

    _utc_times = field_validator("created_at", "updated_at")(_utc)


class SessionOpened(BaseModel):
    """The session an open created; a retry returns the same session.

    ``state`` is ``open`` until the session's first message.
    """

    session_id: str
    client_request_id: str
    status: Literal["created"] = "created"
    state: SessionState
    created_at: datetime
    updated_at: datetime

    _utc_times = field_validator("created_at", "updated_at")(_utc)


class SessionHistoryEntry(BaseModel):
    """One client message and what came of it.

    It never carries the owner's decisions: a request waiting for the owner
    only shows ``waiting_on_owner``.
    """

    client_request_id: str
    step_id: str = Field(description="The Step: its client_request_id.")
    text: str
    sent_at: datetime | None = None
    agent_id: str | None = None
    agent_name: str | None = None
    state: SessionState
    reason: str | None = None
    reply: str | None = None
    replied_at: datetime | None = None
    reply_files: list[SessionFile] = Field(
        default_factory=list,
        description="The files the agent returned for the Step; empty when none.",
    )
    error: SessionStepError | None = Field(
        default=None,
        description="Why the Step's call to its agent did not succeed; null otherwise.",
    )
    question: SessionQuestion | None = Field(
        default=None,
        description="The agent's question that the Step waits for, while it reads "
        "`waiting_on_client`; null otherwise. A check rule's question is never "
        "here: the owner answers it in Hybro.",
    )

    _utc_times = field_validator("sent_at", "replied_at")(_utc)


SessionAnswer = Literal["approve", "refuse"]


class SessionClientChoice(BaseModel):
    """One choice of a client question item."""

    value: str
    label: str | None = None
    description: str | None = None


class SessionClientItem(BaseModel):
    """One item of a client question; answer it with ``item_id``."""

    item_id: str
    label: str | None = None
    text: str
    answer_kind: str
    choices: list[SessionClientChoice] = Field(default_factory=list)
    allow_other: bool = False
    required: bool = True


class SessionQuestion(BaseModel):
    """The agent's question that a Step waits for, until its client answers it.

    ``kind``: ``information``, ``permission`` (``answer`` approves or refuses it)
    or ``sign_in`` (the answer is not stored). Only ``information`` may have
    ``items``. Every kind takes ``text``.
    """

    question_id: str = Field(description="Answer it with this id.")
    kind: Literal["information", "permission", "sign_in"]
    text: str = Field(description="The agent's own words; empty when only items ask.")
    items: list[SessionClientItem] = Field(default_factory=list)
    asked_at: datetime
    expires_at: datetime | None = Field(
        default=None,
        description="Without an answer by then the Step fails with "
        "`question_expired`; null is never.",
    )

    _utc_times = field_validator("asked_at", "expires_at")(_utc)


class ClientSessionSummary(BaseModel):
    """One of the client's sessions."""

    session_id: str
    title: str | None = None
    state: SessionState
    agents: list[SessionAgent] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime

    _utc_times = field_validator("created_at", "updated_at")(_utc)


class ClientSessionList(BaseModel):
    """The client's most recently active sessions, newest first."""

    sessions: list[ClientSessionSummary]
    has_more: bool


class SessionStatus(ClientSessionSummary):
    """The client's view of a session. It never carries the container id."""

    reason: str | None = None
    history: list[SessionHistoryEntry] = Field(default_factory=list)


class SessionStepStatus(BaseModel):
    """The client's view of one Step of its session.

    ``reason`` is ``canceled:client_canceled`` for a Step its client canceled.
    """

    step_id: str = Field(description="The Step: its client_request_id.")
    text: str
    agent_id: str | None = None
    agent_name: str | None = None
    state: SessionState
    reason: str | None = None
    reply: str | None = None
    sent_at: datetime
    replied_at: datetime | None = None
    reply_files: list[SessionFile] = Field(
        default_factory=list,
        description="The files the agent returned for the Step; empty when none.",
    )
    error: SessionStepError | None = Field(
        default=None,
        description="Why the Step's call to its agent did not succeed; null otherwise.",
    )
    question: SessionQuestion | None = Field(
        default=None,
        description="The agent's question that the Step waits for, while it reads "
        "`waiting_on_client`; null otherwise. A check rule's question is never "
        "here: the owner answers it in Hybro.",
    )
    _utc_times = field_validator("sent_at", "replied_at")(_utc)


class SessionStepEvent(BaseModel):
    """A ``step_state`` event of the client event stream: one Step's state.

    ``at`` is when the event log recorded it. ``reason`` is null while the
    Step works or waits. Its SSE ``id`` is the record's place in
    the Session's event log.
    """

    session_id: str
    step_id: str = Field(description="The Step: its client_request_id.")
    client_request_id: str
    state: SessionState
    reason: str | None = None
    at: datetime | None = None
    question: SessionQuestion | None = Field(
        default=None,
        description="The agent's question that the Step waits for, while it reads "
        "`waiting_on_client`; null otherwise. A check rule's question is never "
        "here: the owner answers it in Hybro.",
    )

    _utc_times = field_validator("at")(_utc)


class SessionStepEnded(SessionStepEvent):
    """A ``step_state`` event of a Step that ended: its Step read at that
    point of the log, without its question."""

    text: str
    agent_id: str | None = None
    agent_name: str | None = None
    reply: str | None = None
    sent_at: datetime
    replied_at: datetime | None = None
    reply_files: list[SessionFile] = Field(
        default_factory=list,
        description="The files the agent returned for the Step; empty when none.",
    )
    error: SessionStepError | None = Field(
        default=None,
        description="Why the Step's call to its agent did not succeed; null otherwise.",
    )
    _utc_ended_times = field_validator("sent_at", "replied_at")(_utc)


class SessionClosedEvent(BaseModel):
    """A ``session_closed`` event: the Session was closed. The Steps the close
    canceled come before it, each with its own ``step_state``."""

    session_id: str
    closed_at: datetime | None = None

    _utc_times = field_validator("closed_at")(_utc)


SessionStreamEndReason = Literal[
    "closed", "deleted", "unauthorized", "replaced", "restart"
]


class SessionStreamEnd(BaseModel):
    """A ``stream_end`` event, the stream's last.

    ``closed``: the closed Session has nothing more to send. ``deleted``: the
    Session is gone. ``unauthorized``: the token is no longer current.
    ``replaced``: a newer stream of the same Session took its place.
    ``restart``: Hybro is stopping; reconnect with the last event id.
    """

    reason: SessionStreamEndReason


class SessionQuestionItemAnswer(BaseModel):
    """One item's answer; ``value`` is typed by the item's ``answer_kind``."""

    model_config = ConfigDict(extra="forbid", strict=True)

    item_id: SessionIdentifier
    value: JsonValue = Field(
        description="Typed by the item: text, a choice, choices and other, or "
        "a boolean for a confirmation."
    )


# An answer in the client's own words, sent to the agent unchanged.
ANSWER_TEXT_MAX_CHARS = 10_000


class SessionQuestionAnswer(BaseModel):
    """A client's answer to its agent's question: exactly one of ``text``,
    ``items`` and ``answer``. It may be a secret, so no ``repr`` shows it."""

    model_config = ConfigDict(extra="forbid", strict=True)

    text: (
        Annotated[
            str, StringConstraints(min_length=1, max_length=ANSWER_TEXT_MAX_CHARS)
        ]
        | None
    ) = Field(default=None, description="For every question.")
    items: Annotated[list[SessionQuestionItemAnswer], Field(max_length=100)] | None = (
        Field(
            default=None,
            description="For a question with items: one entry for each item answered.",
        )
    )
    answer: SessionAnswer | None = Field(
        default=None, description="For a `permission` question."
    )

    @field_validator("text")
    @classmethod
    def _not_blank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("text is blank")
        return value

    @model_validator(mode="after")
    def _one_form(self) -> Self:
        given = [f for f in (self.text, self.items, self.answer) if f is not None]
        if len(given) != 1:
            raise ValueError("send exactly one of text, items or answer")
        return self

    def __repr_args__(self) -> Iterable[tuple[str | None, Any]]:
        return [(name, ...) for name in sorted(self.model_fields_set)]


class SessionQuestionAnswered(BaseModel):
    """The answer was accepted; the Step shows what follows. ``answer`` is there
    for an approval or a refusal."""

    session_id: str
    question_id: str
    answer: SessionAnswer | None = Field(default=None, exclude_if=lambda v: v is None)
    status: Literal["accepted"] = "accepted"


class SessionClosed(BaseModel):
    session_id: str
    status: Literal["open", "closed"]


class SessionDeleted(BaseModel):
    session_id: str
    status: Literal["deleted"] = "deleted"


class SessionSummaryStep(BaseModel):
    """One message of a session in the owner's list: its place, agent and state."""

    step_id: str
    number: int = Field(description="Its place in the session, from 1.")
    agent_id: str | None = None
    state: SessionState
    reason: str | None = None


class SessionSummary(BaseModel):
    """One row of the owner's session list."""

    session_id: str
    client: SessionClient
    client_label: str | None = None
    title: str | None = None
    agents: list[SessionAgent] = Field(default_factory=list)
    state: SessionState
    reason: str | None = None
    paused_agent_id: str | None = None
    conversation_id: str | None = None
    opened_at: datetime
    last_activity_at: datetime
    closed_at: datetime | None = None
    total_steps: int = Field(description="Every message of the session.")
    steps: list[SessionSummaryStep] = Field(
        description="The messages, oldest first: all of them up to 10; above that "
        "the first, the last two and the newest that did not complete, at most 20. "
        "A gap in `number` is the messages left out."
    )


class SessionListResponse(BaseModel):
    """The owner's session list; ``has_more`` is true when more sessions match
    than the 100 most recently active. The sessions that wait for the owner and
    are not among those come first, the longest wait first."""

    sessions: list[SessionSummary] = Field(default_factory=list)
    has_more: bool = False
    total: int = Field(
        description="Every session that fits the filters, whatever `before` is."
    )
    next_cursor: str | None = Field(
        description="Send it as `before`, with the same filters, for the next older "
        "sessions; null when `has_more` is false."
    )


class UsageAgent(BaseModel):
    """An agent with a message in the sessions of the 30 days.

    ``finished`` counts the sessions in which one of its own messages completed or
    failed, ``failed`` those in which one failed. ``failed_by_day`` goes by the
    session's own outcome.
    """

    agent_id: str
    sessions: int
    finished: int
    failed: int
    last_session_at: datetime
    sessions_by_day: list[int]
    failed_by_day: list[int]


class UsageClientAgent(BaseModel):
    """An agent that a client sent a message to."""

    agent_id: str
    sessions: int
    last_session_at: datetime


class UsageClient(BaseModel):
    """A client's sessions of the 30 days, by their own outcome."""

    client_id: str
    sessions: int
    finished: int
    failed: int
    agents: list[UsageClientAgent]


class UsageRule(BaseModel):
    """The messages, not sessions, that a check rule denied or asked about.

    ``waiting`` and ``refused`` are part of ``asked``.
    """

    rule_id: str
    asked: int
    waiting: int
    refused: int
    denied: int


class SessionUsage(BaseModel):
    """The sessions last active in the last 30 days, today included.

    ``finished`` is completed plus failed, so a failure rate is ``failed`` of
    ``finished``. What waits, runs, or was denied, refused or canceled is only in
    ``sessions``. Agents and clients come with the most sessions first, then by id;
    rules by id. One without a row had nothing in these days.
    """

    since: datetime = Field(description="The start of the first day.")
    days: list[date] = Field(description="30 calendar days, oldest first, today last.")
    sessions: int
    finished: int
    failed: int
    sessions_by_day: list[int] = Field(description="By the day of last activity.")
    failed_by_day: list[int]
    agents: list[UsageAgent]
    clients: list[UsageClient]
    rules: list[UsageRule]


class SessionWaitingQuestion(BaseModel):
    """The question of a check rule that waits for the owner's answer.

    ``text`` is the question, a blank line, and the Step's whole prompt. A
    character that would not show appears as "?".
    """

    question_id: str
    step_id: str
    asked_at: datetime
    text: str

    _utc_times = field_validator("asked_at")(_utc)


class OwnerQuestionAnswer(BaseModel):
    """The owner's answer to a check rule's question."""

    model_config = ConfigDict(extra="forbid", strict=True)

    answer: SessionAnswer


class SessionOwnerRecord(BaseModel):
    """The owner's view of one session, including the conversation container.

    ``waiting_question`` is the oldest question that waits for the owner, or
    null; its Step may be older than the Steps a page of them holds.
    """

    session_id: str
    client: SessionClient
    client_label: str | None = None
    title: str | None = None
    state: SessionState
    reason: str | None = None
    paused_agent_id: str | None = None
    waiting_question: SessionWaitingQuestion | None = None
    agents: list[SessionAgent] = Field(default_factory=list)
    status: Literal["open", "closed"]
    conversation_id: str | None = None
    opened_at: datetime
    last_activity_at: datetime
    closed_at: datetime | None = None


QuestionOutcome = Literal["pending", "answered", "canceled", "expired"]


class SessionStepItem(BaseModel):
    """One question of a Question, or the answer to it."""

    label: str | None = Field(
        default=None, description="The question's short header, when it has one."
    )
    text: str


class SessionStepQuestion(BaseModel):
    """A Question of a Step, a check rule's or its agent's, and how it ended.

    ``outcome`` is the Question's status: ``pending`` waits for an answer;
    ``answered`` (also a refusal), ``canceled`` or ``expired``.
    """

    question_id: str
    asked_by: str | None = Field(
        default=None,
        description="``agent`` for an agent's question, ``system`` for a check "
        "rule's question.",
    )
    prompt_type: str | None = None
    asked_at: datetime | None = None
    items: list[SessionStepItem] = Field(default_factory=list)
    outcome: QuestionOutcome
    resolved_at: datetime | None = None
    answers: list[SessionStepItem] = Field(default_factory=list)
    answered_by: Literal["owner", "client"] | None = Field(
        default=None,
        description="Who answered an answered question: ``owner``, or "
        "``client`` for the Session's client. Null when the question was not "
        "answered or the record does not say who answered.",
    )
    answered_by_client_id: str | None = Field(
        default=None,
        description="The client that answered, when ``answered_by`` is ``client``.",
    )

    _utc_times = field_validator("asked_at", "resolved_at")(_utc)


class SessionStep(BaseModel):
    """One prompt from a client for one agent, with its result.

    ``step_id`` is the request's ``client_request_id``. ``chosen_by`` is
    ``named``: the client named the agent.
    """

    step_id: str
    client_id: str | None = None
    prompt: str
    files: list[SessionFile] = Field(
        default_factory=list,
        description="The files the client pointed the Step at; empty when none.",
    )
    agent_id: str | None = None
    agent_name: str | None = None
    skill: str | None = None
    chosen_by: Literal["named"] = "named"
    state: SessionState
    reason: str | None = None
    agent_message: str | None = Field(
        default=None,
        description="The agent's own words on why it did not succeed, or null.",
    )
    result: str | None = None
    reply_files: list[SessionFile] = Field(
        default_factory=list,
        description="The files the agent returned for the Step; empty when none.",
    )
    sent_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration_ms: int | None = None
    questions: list[SessionStepQuestion] = Field(default_factory=list)

    _utc_times = field_validator("sent_at", "started_at", "finished_at")(_utc)


class SessionSteps(BaseModel):
    """The owner's view of a session's Steps, oldest first.

    ``total_steps`` counts every Step of the session; the Steps a response
    leaves out are older than the ones it holds.
    """

    session_id: str
    steps: list[SessionStep] = Field(default_factory=list)
    total_steps: int = 0


class SessionErrorDetail(BaseModel):
    code: str
    message: str
    session_id: str | None = None
    client_request_id: str | None = None
    step_id: str | None = None
    question_id: str | None = None


class SessionErrorResponse(BaseModel):
    detail: SessionErrorDetail


class SessionInvalidRequestDetail(BaseModel):
    """A 422 of the answer route: fixed text and the fields at fault."""

    code: Literal["invalid_request"]
    message: str
    fields: list[str]


class SessionInvalidRequest(BaseModel):
    detail: SessionInvalidRequestDetail


__all__ = [
    "RECEIPT_TIP",
    "ActiveSince",
    "ClientSessionList",
    "ClientSessionSummary",
    "FileId",
    "MAX_SESSION_FILE_BYTES",
    "MAX_STEP_FILES_BYTES",
    "SessionAgent",
    "SessionClosed",
    "SessionDeleted",
    "SessionErrorDetail",
    "SessionErrorResponse",
    "SessionFile",
    "SessionInvalidRequest",
    "SessionInvalidRequestDetail",
    "SessionListCursor",
    "SessionListResponse",
    "SessionMessageRequest",
    "SessionMessageResponse",
    "SessionOpenRequest",
    "SessionOpened",
    "SessionOwnerRecord",
    "SessionHistoryEntry",
    "SessionAnswer",
    "SessionQuestion",
    "SessionQuestionAnswer",
    "SessionQuestionAnswered",
    "SessionQuestionItemAnswer",
    "SessionReceiptStatus",
    "QuestionOutcome",
    "SessionStep",
    "SessionStepItem",
    "SessionStepQuestion",
    "SessionStepEnded",
    "SessionStepError",
    "SessionStepEvent",
    "SessionStepStatus",
    "SessionSteps",
    "SessionClient",
    "SessionClientChoice",
    "SessionClientItem",
    "SessionClosedEvent",
    "SessionState",
    "SessionStreamEnd",
    "SessionStreamEndReason",
    "SessionStatus",
    "SessionSummary",
    "SessionSummaryStep",
    "SessionUsage",
    "TimeZone",
    "UsageAgent",
    "UsageClient",
    "UsageClientAgent",
    "UsageRule",
]
