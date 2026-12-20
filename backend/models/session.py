"""Public payloads for client sessions with the owner's agents.

A session is a conversation that a client of the instance owner opens through
the API or MCP. The client addresses one agent per message; the owner approves
or rejects agent interactions in the Hybro app. The client never sees the
conversation container id or the approval question.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StrictInt,
    StringConstraints,
    field_validator,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema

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

AgentQuestions = Literal["owner", "client"]

SessionIdentifier = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)
]
# A client id in the owner's list filter: every client id (``client_`` and 24
# hex, ``no_token``, ``hybro_orchestrator``) matches.
ClientIdFilter = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._:-]{1,128}$")]
ClientRequestId = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=MAX_CLIENT_REQUEST_ID_LENGTH
    ),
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


class SessionMessageRequest(BaseModel):
    """One client message to one agent, opening a session when no handle is given."""

    model_config = ConfigDict(extra="forbid")

    session_id: SessionIdentifier | None = None
    agent_id: SessionIdentifier
    text: SessionText
    subnet_id: SessionIdentifier | None = None
    client_request_id: ClientRequestId
    agent_questions: AgentQuestions | None = Field(
        default=None,
        description=(
            "Only when this message opens the session: whether its agent "
            "questions wait for the owner (default) or are held for this "
            "client, fixed for the session's life. On a follow-up it must "
            "match the session's value."
        ),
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
            "25 MiB. Only on a message to an existing session (session_id); "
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
            "Seconds this step's call to the agent may take, from 1 to "
            "315360000; a value above the owner's limit for a step "
            "(`orchestrator_passthrough_deadline_seconds`, default 600) is cut "
            "to it. Left out, the owner's limit applies. It covers the whole "
            "call, whether the agent streams or not. At the limit the step "
            "fails with `error.code` `time_limit_exceeded`. A retry with "
            "another value is `request_conflict`."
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
    agent_questions: AgentQuestions = Field(
        default="owner",
        description=(
            "Whether this session's agent questions wait for the owner "
            "(default) or are held for this client. Fixed for the session's "
            "life; a retry with another value is request_conflict."
        ),
    )
    title: SessionText | None = Field(
        default=None,
        description=(
            "The name the owner sees, cut to one short line. Without it the "
            "first message names the session."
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
    are the agent's own, as it sent them (the message sanitized and cut to
    500 characters; a message over 32,000 characters is dropped), or null. ``code`` is ``agent_<status>`` (for example
    ``agent_failed``, ``agent_rejected``, ``agent_expired``,
    ``agent_canceled``) when the agent ended the call, ``file_not_accepted``
    when the agent does not take one of the Step's files, ``skill_not_found``
    when the agent's card has no skill the Step names,
    ``agent_question_repeated`` when the agent asked again a question it had
    already asked in this Step (start a new Step), or another of
    Hybro's codes when Hybro could not complete the call. The list may grow:
    treat an unknown ``code`` as a failure with no special meaning.
    One exception: a Step run on Hybro 0.4.10 or earlier may carry the agent's
    own code in ``code``, with Hybro's fixed message and no ``agent_code``.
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
    agent_questions: AgentQuestions = "owner"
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

    _utc_times = field_validator("sent_at", "replied_at")(_utc)


SessionAnswer = Literal["approve", "refuse"]


def _answers() -> list[SessionAnswer]:
    return ["approve", "refuse"]


class SessionQuestion(BaseModel):
    """A permission question the client may answer, shown only with the grant.

    A permission question is a check rule's ask or an Agent's own approval
    question. Every other question stays with the owner and is never shown.
    """

    question_id: str = Field(description="Answer it with this id.")
    kind: Literal["permission"] = "permission"
    text: str = Field(
        description="The question; several questions of one ask are separated "
        "by a blank line, and one answer applies to all of them."
    )
    agent_id: str | None = Field(default=None, description="The agent it concerns.")
    agent_name: str | None = None
    answers: list[SessionAnswer] = Field(default_factory=_answers)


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


SessionClientQuestionStatus = Literal["held", "passed_on", "with_owner"]
SessionClientAction = Literal["pass_on", "answer", "reply"]


class SessionClientQuestion(BaseModel):
    """One question of an opted-in Session, as its client reads it."""

    question_id: str
    step_id: str
    client_request_id: str
    asked_by: Literal["agent", "system"]
    kind: Literal["information", "permission", "sign_in"]
    status: SessionClientQuestionStatus
    agent_id: str | None = None
    agent_name: str | None = None
    items: list[SessionClientItem] = Field(default_factory=list)
    actions: list[SessionClientAction] = Field(default_factory=list)
    round: int = Field(
        default=0,
        ge=0,
        le=100,
        description="The question's round: 0 when first asked, one more each "
        "time the agent asks it again after a reply.",
    )


SessionQuestionStatusValue = Literal[
    "held",
    "passing_on",
    "passed_on",
    "with_owner",
    "replied",
    "answered",
    "canceled",
    "expired",
]


class SessionQuestionState(BaseModel):
    """What became of one question of a Step, at its latest round.

    Read from the Step's event log, and from the Step's Run for a pass on
    the log does not show yet. ``held``: the question waits for its client.
    ``passing_on``: the client passed it on and Hybro is publishing it.
    ``passed_on``: published to the owner after a pass on; ``with_owner``:
    published to the owner without being held. ``replied``: the client
    replied in its own words. ``answered``, ``canceled``, ``expired``: how
    it ended. A status never moves back within a round; a later round starts
    over. An answer's text is never included.
    """

    question_id: str
    round: int = Field(
        ge=0,
        le=100,
        description="The question's round: 0 when first asked, one more each "
        "time the agent asks it again after a reply.",
    )
    asked_by: Literal["agent", "system"]
    status: SessionQuestionStatusValue
    decision: Literal["approve", "reject"] | None = Field(
        default=None,
        description="A check rule's question answered by the owner or a "
        "client: its Approve or Reject. Absent otherwise.",
        exclude_if=lambda value: value is None,
    )
    answered_by: Literal["owner", "client"] | None = Field(
        default=None,
        description="Who answered an `answered` question. Absent otherwise.",
        exclude_if=lambda value: value is None,
    )
    seq: int | None = Field(
        default=None,
        description="The event log record that set the status; null when the "
        "status was read from the Step's Run ahead of the log.",
    )
    at: datetime | None = Field(
        default=None, description="That record's time; null with `seq`."
    )

    _utc_times = field_validator("at")(_utc)


class SessionStatus(BaseModel):
    """The client's view of a session. It never carries the container id."""

    session_id: str
    state: SessionState
    reason: str | None = None
    agent_questions: AgentQuestions = "owner"
    agents: list[SessionAgent] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime
    history: list[SessionHistoryEntry] = Field(default_factory=list)
    question: SessionQuestion | None = Field(
        default=None,
        description="The permission question waiting for an answer. Present "
        "only for a client the owner allowed to answer permission questions; "
        "absent otherwise.",
        exclude_if=lambda value: value is None,
    )
    questions: list[SessionClientQuestion] = Field(
        default_factory=list,
        description="The Step questions of an opted-in Session; absent when empty.",
        exclude_if=lambda value: not value,
    )

    _utc_times = field_validator("created_at", "updated_at")(_utc)


class SessionStepStatus(BaseModel):
    """The client's view of one Step of its session.

    ``reason`` is ``canceled:client_canceled`` for a Step its client canceled.
    On an opted-in Session, ``question_states`` says what became of each of
    the Step's questions the client may read: one held for it, always, and a
    check rule's question only with the permission-answer grant. So a granted
    client reads the owner's Approve or Reject of a check rule's question,
    and every client reads whether a question it passed on was answered, and
    by whom. No answer text is ever included.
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
        description="The Step's permission question waiting for an answer. "
        "Present only for a client the owner allowed to answer permission "
        "questions; absent otherwise.",
        exclude_if=lambda value: value is None,
    )
    questions: list[SessionClientQuestion] = Field(
        default_factory=list,
        description="The Step's questions on an opted-in Session; absent when empty.",
        exclude_if=lambda value: not value,
    )
    question_states: list[SessionQuestionState] = Field(
        default_factory=list,
        description="What became of each question of the Step on an opted-in "
        "Session, in the order asked; absent when empty. Read the items from "
        "`questions` and the fate from here.",
        exclude_if=lambda value: not value,
    )
    question_states_partial: bool = Field(
        default=False,
        description="True when part of `question_states` could not be read; "
        "treat what is missing as undecided and read again. Absent when false.",
        exclude_if=lambda value: not value,
    )

    _utc_times = field_validator("sent_at", "replied_at")(_utc)


class SessionStepEvent(BaseModel):
    """A ``step_state`` event of the client event stream: one Step's state.

    ``at`` is when the event log recorded it. ``reason`` is null while the
    Step works or waits on the owner. Its SSE ``id`` is the record's place in
    the Session's event log.
    """

    session_id: str
    step_id: str = Field(description="The Step: its client_request_id.")
    client_request_id: str
    state: SessionState
    reason: str | None = None
    at: datetime | None = None

    _utc_times = field_validator("at")(_utc)


class SessionStepEnded(SessionStepEvent):
    """A ``step_state`` event of a Step that ended: its Step read at that
    point of the log, without its question.

    On an opted-in Session it carries ``question_states`` as a Step read at
    that point lists them, so a granted client also reads the owner's
    decision on a check rule's question here.
    """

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
    question_states: list[SessionQuestionState] = Field(
        default_factory=list,
        description="What became of each question of the Step on an opted-in "
        "Session, as the Step read lists them at this point of the log; absent "
        "when empty.",
        exclude_if=lambda value: not value,
    )
    question_states_partial: bool = Field(
        default=False,
        description="True when part of `question_states` could not be read; "
        "read the Step. Absent when false.",
        exclude_if=lambda value: not value,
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


class SessionQuestionAnswer(BaseModel):
    """A client's answer to a question of its session.

    Either ``answer`` (approve or refuse) or ``items``, one entry per question
    item. ``by_person`` says a person gave the answer; an opted-in Session
    requires it for a check rule's ask.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    answer: SessionAnswer | None = None
    # The typed list is the valid shape; the raw JSON alternative lets the
    # Session decide the 422 for a Session that did not opt in.
    items: (
        Annotated[list[SessionQuestionItemAnswer], Field(max_length=100)]
        | SkipJsonSchema[JsonValue]
        | None
    ) = None
    by_person: bool | SkipJsonSchema[JsonValue] | None = None

    @model_validator(mode="after")
    def _one_body(self) -> Self:
        if (self.answer is None) == (self.items is None):
            raise ValueError("send exactly one of answer or items")
        return self


# A reply is sent to the agent unchanged, up to this many characters.
SESSION_REPLY_MAX_CHARS = 10_000


class SessionQuestionReply(BaseModel):
    """A client's reply to a held question, in its own words.

    The text is sent to the agent unchanged. ``reply_id`` is the client's
    idempotency key, unique within the Step: a retry with the same id and
    text gets the same receipt and sends nothing again.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    reply_id: SessionIdentifier
    text: Annotated[
        str, StringConstraints(min_length=1, max_length=SESSION_REPLY_MAX_CHARS)
    ]

    @field_validator("text")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("text is blank")
        return value


class SessionQuestionReplied(BaseModel):
    """The reply is committed to the agent's call; the Step shows what follows."""

    session_id: str
    step_id: str
    question_id: str
    reply_id: str
    client_request_id: str
    status: Literal["replied"] = "replied"


class SessionQuestionPassedOn(BaseModel):
    """A held question was released to the owner."""

    session_id: str
    step_id: str
    question_id: str
    client_request_id: str
    status: Literal["passed_on"] = "passed_on"


class SessionQuestionAnswered(BaseModel):
    """The answer was accepted; the session's state shows what follows.

    ``answer`` is set for an approve/refuse body; ``items_answered`` for an
    item-by-item body.
    """

    session_id: str
    question_id: str
    answer: SessionAnswer | None = Field(default=None, exclude_if=lambda v: v is None)
    items_answered: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )
    status: Literal["accepted"] = "accepted"


class SessionClosed(BaseModel):
    session_id: str
    status: Literal["open", "closed"]


class SessionDeleted(BaseModel):
    session_id: str
    status: Literal["deleted"] = "deleted"


class SessionSummary(BaseModel):
    """One row of the owner's session list."""

    session_id: str
    client: SessionClient
    client_label: str | None = None
    title: str | None = None
    agents: list[SessionAgent] = Field(default_factory=list)
    state: SessionState
    paused_agent_id: str | None = None
    conversation_id: str | None = None
    opened_at: datetime
    last_activity_at: datetime
    closed_at: datetime | None = None


class SessionListResponse(BaseModel):
    """The owner's session list; ``has_more`` is true when more sessions match
    than the 100 most recently active. The sessions that wait for the owner and
    are not among those come first, the longest wait first."""

    sessions: list[SessionSummary] = Field(default_factory=list)
    has_more: bool = False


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
    agent_questions: AgentQuestions = "owner"
    paused_agent_id: str | None = None
    waiting_question: SessionWaitingQuestion | None = None
    agents: list[SessionAgent] = Field(default_factory=list)
    status: Literal["open", "closed"]
    conversation_id: str | None = None
    opened_at: datetime
    last_activity_at: datetime
    closed_at: datetime | None = None


QuestionOutcome = Literal[
    "pending",
    "answered",
    "canceled",
    "expired",
    "error",
    "unanswered",
    "with_client",
    "dropped",
    "replied",
]


class SessionStepItem(BaseModel):
    """One question of a Question, or the answer to it."""

    label: str | None = Field(
        default=None, description="The question's short header, when it has one."
    )
    text: str


class SessionStepQuestion(BaseModel):
    """A Question a Step asked the owner, and how it ended.

    ``outcome`` is what the event log recorded: ``answered`` (also an answer
    of "no" to an approval question), ``canceled``, ``expired`` or ``error``.
    ``pending`` waits for an answer. ``unanswered`` is not recorded: the Step
    ended before anyone answered, and the Step's ``state`` and ``reason`` say
    why. ``replied``: the Step's client replied to the question in its own
    words, in the question's latest round; ``replies`` lists every reply. A
    later round of the same question has its own outcome.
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
    replies: list[str] = Field(
        default_factory=list,
        description="The client's replies to the question, in order, as "
        "sanitized summaries; a sign-in reply is a fixed label.",
    )
    answered_by: Literal["owner", "client"] | None = Field(
        default=None,
        description="Who answered an answered question: ``owner``, or "
        "``client`` for a client with the owner's grant. Null when the "
        "question was not answered or the record does not say who answered.",
    )
    answered_by_client_id: str | None = Field(
        default=None,
        description="The client that answered, when ``answered_by`` is ``client``.",
    )
    answered_by_person: bool | None = Field(
        default=None,
        description="Whether the answering client said a person gave the answer.",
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
    agent_id: str | None = None
    agent_name: str | None = None
    skill: str | None = None
    chosen_by: Literal["named"] = "named"
    state: SessionState
    reason: str | None = None
    result: str | None = None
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
    "AgentQuestions",
    "FileId",
    "MAX_SESSION_FILE_BYTES",
    "SessionAgent",
    "SessionClosed",
    "SessionDeleted",
    "SessionErrorDetail",
    "SessionErrorResponse",
    "SessionFile",
    "SessionInvalidRequest",
    "SessionInvalidRequestDetail",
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
    "SessionQuestionPassedOn",
    "SessionQuestionReplied",
    "SessionQuestionReply",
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
    "SessionClientAction",
    "SessionClientChoice",
    "SessionClientItem",
    "SessionClientQuestion",
    "SessionClientQuestionStatus",
    "SessionClosedEvent",
    "SessionState",
    "SessionStreamEnd",
    "SessionStreamEndReason",
    "SessionStatus",
    "SessionSummary",
]
