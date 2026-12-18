"""Session ports.

``SessionAccess`` is the Client API surface, bound to one owner and one client
per request; ``OwnerSessionAccess`` is the owner's surface in the Panel. Every
parameter and return of both is a public DTO from ``models.session``.
``SessionService`` is the facade surface the gateway holds, ``SessionStore``
the durable record and its steps, ``SessionFiles`` the file store a Session's
files live in (its container's room files), ``ClientDirectory`` the names of the clients
on the owner's payloads, ``AnswerGrants`` the owner's grant to answer
permission questions, and ``ConversationEventsPort`` the durable room event log the
bounded wait and the client event stream read. ``ConversationWakeups`` tells
the client event stream that a container's log may have grown; ``delivery``
implements it, so ``session`` imports nothing from ``delivery``. ``CallRules``
answers whether a Step may call its agent, and ``OwnerQuestions`` asks the
owner when a rule says so; the container passes both in.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol, runtime_checkable

from client.protocols import ClientIdentity
from common.dto import (
    AgentMessageInput,
    CreateRoomRequest,
    FileInfo,
    MembershipUpdateRequest,
    RoomInfo,
    RoomMessageInfo,
    SavedUserMessage,
    UserMessageInput,
)
from common.dto.hitl import (
    HITLApplicationRoute,
    HITLEvidenceOrigin,
    HITLPublicSource,
    HITLRouteSnapshot,
)
from common.errors import AppError
from common.protocols import AgentNetworkTargetResolver
from models.session import (
    SessionClosed,
    SessionDeleted,
    SessionFile,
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
from session.events import (
    RETRY_MS,
    ClientFrame,
    SessionEventStream,
    StreamSlot,
    StreamSlots,
)
from session.models import (
    HoldState,
    RecordedStep,
    SessionRecord,
    SessionStepRecord,
    StepHold,
)


class SessionAnswerInvalid(AppError):
    """A 422 the facade decides after loading the Session, with its fields."""

    def __init__(self, fields: list[str]) -> None:
        super().__init__(
            f"Invalid request; check: {', '.join(fields)}.",
            code="invalid_request",
        )
        self.fields = fields


class CallerCheck(Protocol):
    """Whether the caller's credential is still current; a long-lived
    response asks it again without keeping the credential."""

    async def __call__(self) -> bool: ...


@runtime_checkable
class RoomRegistry(Protocol):
    async def get_room(self, conversation_id: str) -> RoomInfo | None: ...
    async def get_room_agents(self, conversation_id: str) -> list[str]: ...
    async def get_room_owner(self, conversation_id: str) -> str | None: ...


@runtime_checkable
class RoomManagement(Protocol):
    async def create_room(self, request: CreateRoomRequest) -> RoomInfo: ...
    async def delete_room(self, conversation_id: str, owner_id: str) -> bool: ...
    async def update_room(
        self, conversation_id: str, updates: dict
    ) -> RoomInfo | None: ...
    async def update_membership(
        self, conversation_id: str, request: MembershipUpdateRequest
    ) -> RoomInfo: ...
    async def add_agent(self, conversation_id: str, agent_id: str) -> RoomInfo: ...


@runtime_checkable
class RoomMessageStore(Protocol):
    async def save_user_message(
        self, conversation_id: str, message: UserMessageInput
    ) -> SavedUserMessage: ...
    async def save_agent_message(
        self, conversation_id: str, message: AgentMessageInput
    ) -> str: ...
    async def update_agent_message_status(
        self, message_id: str, status: str, **kwargs
    ) -> bool: ...
    async def get_message(self, message_id: str) -> RoomMessageInfo | None: ...


@dataclass(frozen=True, slots=True)
class SessionOwner:
    """The instance owner a request acts for."""

    user_id: str
    name: str


@runtime_checkable
class SessionAccess(Protocol):
    async def open(self, request: SessionOpenRequest) -> SessionOpened: ...
    async def send(self, request: SessionMessageRequest) -> SessionMessageResponse: ...
    async def check(self, session_id: str) -> SessionStatus: ...
    async def step(self, session_id: str, step_id: str) -> SessionStepStatus: ...
    async def cancel_step(self, session_id: str, step_id: str) -> SessionStepStatus: ...
    async def close(self, session_id: str) -> SessionClosed: ...
    async def delete(self, session_id: str) -> SessionDeleted: ...
    async def add_file(
        self,
        session_id: str,
        *,
        content: bytes,
        file_name: str,
        content_type: str | None,
    ) -> SessionFile: ...
    async def answer(
        self, session_id: str, question_id: str, request: SessionQuestionAnswer
    ) -> SessionQuestionAnswered: ...
    async def pass_on(
        self, session_id: str, question_id: str
    ) -> SessionQuestionPassedOn: ...
    async def reply(
        self, session_id: str, question_id: str, request: SessionQuestionReply
    ) -> SessionQuestionReplied: ...
    async def follow(
        self,
        session_id: str,
        *,
        after: int,
        still_current: CallerCheck,
    ) -> SessionEventStream: ...


@runtime_checkable
class OwnerSessionAccess(Protocol):
    async def list_sessions(
        self, *, client_ids: list[str] | None = None
    ) -> SessionListResponse: ...
    async def get_record(self, session_id: str) -> SessionOwnerRecord: ...
    async def get_steps(
        self, session_id: str, *, limit: int | None = None, since: str | None = None
    ) -> SessionSteps: ...
    async def close(self, session_id: str) -> SessionClosed: ...
    async def delete(self, session_id: str) -> SessionDeleted: ...


@runtime_checkable
class SessionContainerDeletion(Protocol):
    """Deletes a Session's container and its data, room deletion's port.

    True once nothing of the container is left, also when the room is
    already gone; False when the deletion must be retried.
    """

    async def delete_container(
        self, conversation_id: str, *, deletion_id: str
    ) -> bool: ...


@runtime_checkable
class SessionFiles(Protocol):
    """The room files of a Session's container.

    ``upload`` stores one file under the container and raises
    ``FileStoragePlatformError`` when the store refuses it;
    ``get_for_room_file`` returns a ready file of that container only;
    ``get_for_room_files`` returns the ready files of that container among the
    ids given, in one read.
    """

    async def upload(
        self,
        file_bytes: bytes,
        filename: str,
        owner_id: str,
        conversation_id: str,
        content_type: str | None = None,
    ) -> FileInfo: ...
    async def get_for_room_file(
        self, conversation_id: str, file_id: str
    ) -> dict[str, Any] | None: ...
    async def get_for_room_files(
        self, conversation_id: str, file_ids: list[str]
    ) -> list[FileInfo]: ...


@runtime_checkable
class ClientDirectory(Protocol):
    async def identities(self, client_ids: list[str]) -> dict[str, ClientIdentity]: ...


@runtime_checkable
class AnswerGrants(Protocol):
    async def may_answer_permission_questions(self, client: ClientIdentity) -> bool: ...


@runtime_checkable
class SessionService(Protocol):
    async def open(
        self,
        request: SessionOpenRequest,
        *,
        owner: SessionOwner,
        client: ClientIdentity,
    ) -> SessionOpened: ...
    async def send(
        self,
        request: SessionMessageRequest,
        *,
        owner: SessionOwner,
        client: ClientIdentity,
        resolver: AgentNetworkTargetResolver,
    ) -> SessionMessageResponse: ...
    async def check(
        self, session_id: str, *, owner: SessionOwner, client: ClientIdentity
    ) -> SessionStatus: ...
    async def step_status(
        self,
        session_id: str,
        step_id: str,
        *,
        owner: SessionOwner,
        client: ClientIdentity,
    ) -> SessionStepStatus: ...
    async def cancel_step(
        self,
        session_id: str,
        step_id: str,
        *,
        owner: SessionOwner,
        client: ClientIdentity,
    ) -> SessionStepStatus: ...
    async def close(
        self, session_id: str, *, owner: SessionOwner, client: ClientIdentity
    ) -> SessionClosed: ...
    async def delete(
        self, session_id: str, *, owner: SessionOwner, client: ClientIdentity
    ) -> SessionDeleted: ...
    async def add_file(
        self,
        session_id: str,
        *,
        content: bytes,
        file_name: str,
        content_type: str | None,
        owner: SessionOwner,
        client: ClientIdentity,
    ) -> SessionFile: ...
    async def answer(
        self,
        session_id: str,
        question_id: str,
        request: SessionQuestionAnswer,
        *,
        owner: SessionOwner,
        client: ClientIdentity,
    ) -> SessionQuestionAnswered: ...
    async def pass_on(
        self,
        session_id: str,
        question_id: str,
        *,
        owner: SessionOwner,
        client: ClientIdentity,
    ) -> SessionQuestionPassedOn: ...
    async def reply(
        self,
        session_id: str,
        question_id: str,
        request: SessionQuestionReply,
        *,
        owner: SessionOwner,
        client: ClientIdentity,
    ) -> SessionQuestionReplied: ...
    async def follow(
        self,
        session_id: str,
        *,
        after: int,
        still_current: CallerCheck,
        owner: SessionOwner,
        client: ClientIdentity,
    ) -> SessionEventStream: ...
    async def list_for_owner(
        self, *, owner: SessionOwner, client_ids: list[str] | None = None
    ) -> SessionListResponse: ...
    async def record_for_owner(
        self, session_id: str, *, owner: SessionOwner
    ) -> SessionOwnerRecord: ...
    async def steps_for_owner(
        self,
        session_id: str,
        *,
        owner: SessionOwner,
        limit: int | None = None,
        since: str | None = None,
    ) -> SessionSteps: ...
    async def close_for_owner(
        self, session_id: str, *, owner: SessionOwner
    ) -> SessionClosed: ...
    async def delete_for_owner(
        self, session_id: str, *, owner: SessionOwner
    ) -> SessionDeleted: ...


@runtime_checkable
class SessionStore(Protocol):
    async def reserve(self, record: SessionRecord) -> SessionRecord: ...
    async def get(self, session_id: str) -> SessionRecord | None: ...
    async def set_conversation_if_unset(
        self, session_id: str, conversation_id: str
    ) -> SessionRecord | None: ...
    async def set_title_if_unset(
        self, session_id: str, title: str
    ) -> SessionRecord | None: ...
    async def record_step(self, step: SessionStepRecord) -> RecordedStep: ...
    async def step(self, session_id: str, step_id: str) -> SessionStepRecord | None: ...
    async def steps(self, session_id: str) -> list[SessionStepRecord]: ...
    async def newest_steps(
        self, session_id: str, limit: int
    ) -> list[SessionStepRecord]: ...
    async def steps_since(
        self, session_id: str, step_id: str
    ) -> list[SessionStepRecord] | None: ...
    async def count_steps(self, session_id: str) -> int: ...
    async def latest_step(self, session_id: str) -> SessionStepRecord | None: ...
    async def active_steps(
        self,
        session_id: str,
        *,
        user_message_ids: list[str],
        sent_since: datetime,
    ) -> list[SessionStepRecord]: ...
    async def mark_step_canceled(
        self, session_id: str, step_id: str, at: datetime
    ) -> SessionStepRecord | None: ...
    async def add_hold(
        self, step: SessionStepRecord, hold: StepHold
    ) -> SessionStepRecord | None: ...
    async def move_hold(
        self,
        session_id: str,
        step_id: str,
        expected: HoldState,
        state: HoldState,
        *,
        at: datetime,
        answer: Literal["approve", "reject"] | None = None,
        reason: str | None = None,
        client_canceled_at: datetime | None = None,
    ) -> SessionStepRecord | None: ...
    async def request_hold_cancel(
        self, session_id: str, step_id: str, at: datetime
    ) -> SessionStepRecord | None: ...
    async def clear_hold_pending(
        self, step: SessionStepRecord, *, open: bool
    ) -> bool: ...
    async def mark_hold_pending(
        self,
        session_id: str,
        step_id: str,
        *,
        at: datetime,
        expected: datetime | None = None,
    ) -> None: ...
    async def holds_due(
        self, *, before: datetime, limit: int
    ) -> list[SessionStepRecord]: ...
    async def held_steps(self, session_id: str) -> list[SessionStepRecord]: ...
    async def sessions_waiting(
        self, session_ids: list[str], *, limit: int
    ) -> list[str]: ...
    async def delete_step(self, session_id: str, step_id: str) -> None: ...
    async def mark_closed(
        self, session_id: str, at: datetime
    ) -> SessionRecord | None: ...
    async def clear_close_pending(self, session_id: str, *, expected: int) -> None: ...
    async def mark_close_pending(self, session_id: str, at: datetime) -> None: ...
    async def closes_pending(
        self, *, before: datetime, limit: int
    ) -> list[SessionRecord]: ...
    async def mark_deleting(
        self, session_id: str, at: datetime
    ) -> SessionRecord | None: ...
    async def mark_delete_pending(self, session_id: str, at: datetime) -> None: ...
    async def deletes_pending(
        self, *, before: datetime, limit: int
    ) -> list[SessionRecord]: ...
    async def delete(self, session_id: str) -> None: ...
    async def list_for_owner(
        self,
        owner_user_id: str,
        limit: int = 100,
        *,
        client_ids: list[str] | None = None,
    ) -> list[SessionRecord]: ...
    async def list_open_conversations(
        self, owner_user_id: str, *, client_ids: list[str] | None = None
    ) -> dict[str, str]: ...


class RuleAnswer(Protocol):
    """What the owner's check rules answer for one agent call."""

    @property
    def answer(self) -> str: ...

    @property
    def rule_id(self) -> str | None: ...


@runtime_checkable
class CallRules(Protocol):
    """May this Step call the agent? ``policy`` implements it. It is asked
    once, when the Step is sent; never for a reply or an owner's answer to a
    question of a call that already runs."""

    async def check_agent_call(self, agent_id: str) -> RuleAnswer: ...


@runtime_checkable
class OwnerQuestions(Protocol):
    """The owner's question of a Step that waits; ``approval`` implements it.

    ``request_interaction`` may be repeated with the same id and text; an
    empty result is a failure. ``withdraw_interaction`` is False when there is
    no such question, and leaves an answer alone that is being applied.
    ``interaction_status`` is the question's status, None when there is no
    such question. ``log_open_interaction`` writes the room event of an open
    question whose write was lost.
    """

    async def request_interaction(
        self,
        *,
        conversation_id: str,
        user_message_id: str,
        interaction_id: str,
        application_route: HITLApplicationRoute,
        public_source: HITLPublicSource,
        evidence_origin: HITLEvidenceOrigin,
        route_snapshot: HITLRouteSnapshot,
        questions: list[dict[str, Any]],
    ) -> list[Any] | None: ...
    async def withdraw_interaction(self, interaction_id: str) -> bool: ...
    async def interaction_status(self, interaction_id: str) -> str | None: ...
    async def log_open_interaction(self, interaction_id: str) -> None: ...


@runtime_checkable
class ConversationEventsPort(Protocol):
    async def latest_seq(self, conversation_id: str) -> int: ...
    async def read_range(
        self,
        conversation_id: str,
        *,
        after: int = 0,
        limit: int = 500,
        include_skipped: bool = False,
    ) -> list[dict[str, Any]]: ...
    async def seal_hole(self, conversation_id: str, room_seq: int) -> bool: ...


@runtime_checkable
class WakeupSubscription(Protocol):
    """One listener on a container; inactive once the transport ended it."""

    @property
    def active(self) -> bool: ...
    async def close(self) -> None: ...


@runtime_checkable
class ConversationWakeups(Protocol):
    """In-process wake-ups of a container's listeners; they carry no data.

    ``listen`` raises ``ConnectionRefusedError`` while the transport drains or
    when it cannot subscribe the container. ``on_wake`` runs inside the
    transport's broadcast: it must not raise or block.
    """

    async def listen(
        self, conversation_id: str, on_wake: Callable[[], None]
    ) -> WakeupSubscription: ...
    def wake(self, conversation_id: str) -> None: ...


__all__ = [
    "RETRY_MS",
    "SessionAnswerInvalid",
    "AnswerGrants",
    "CallRules",
    "CallerCheck",
    "ClientFrame",
    "ConversationEventsPort",
    "ConversationWakeups",
    "OwnerQuestions",
    "OwnerSessionAccess",
    "RoomManagement",
    "RoomMessageStore",
    "RoomRegistry",
    "RuleAnswer",
    "SessionAccess",
    "SessionContainerDeletion",
    "SessionEventStream",
    "SessionFiles",
    "SessionOwner",
    "SessionService",
    "SessionStore",
    "StreamSlot",
    "StreamSlots",
    "ClientDirectory",
    "WakeupSubscription",
]
