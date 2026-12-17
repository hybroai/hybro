"""Per-request binding of the session facade to its caller.

``BoundSessionAccess`` serves a Client API request: one owner, one client and
the owner's agent resolver. ``BoundOwnerSessionAccess`` serves the owner in
the Panel, who reaches every session.
"""

from __future__ import annotations

from client.protocols import ClientIdentity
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
from session.events import SessionEventStream
from session.protocols import CallerCheck, SessionOwner, SessionService


class BoundSessionAccess:
    """``SessionAccess`` for one client acting on one owner's agents."""

    def __init__(
        self,
        service: SessionService,
        *,
        owner: SessionOwner,
        client: ClientIdentity,
        resolver: AgentNetworkTargetResolver,
    ) -> None:
        self._service = service
        self._owner = owner
        self._client = client
        self._resolver = resolver

    async def open(self, request: SessionOpenRequest) -> SessionOpened:
        return await self._service.open(request, owner=self._owner, client=self._client)

    async def send(self, request: SessionMessageRequest) -> SessionMessageResponse:
        return await self._service.send(
            request, owner=self._owner, client=self._client, resolver=self._resolver
        )

    async def check(self, session_id: str) -> SessionStatus:
        return await self._service.check(
            session_id, owner=self._owner, client=self._client
        )

    async def step(self, session_id: str, step_id: str) -> SessionStepStatus:
        return await self._service.step_status(
            session_id, step_id, owner=self._owner, client=self._client
        )

    async def cancel_step(self, session_id: str, step_id: str) -> SessionStepStatus:
        return await self._service.cancel_step(
            session_id, step_id, owner=self._owner, client=self._client
        )

    async def close(self, session_id: str) -> SessionClosed:
        return await self._service.close(
            session_id, owner=self._owner, client=self._client
        )

    async def delete(self, session_id: str) -> SessionDeleted:
        return await self._service.delete(
            session_id, owner=self._owner, client=self._client
        )

    async def add_file(
        self,
        session_id: str,
        *,
        content: bytes,
        file_name: str,
        content_type: str | None,
    ) -> SessionFile:
        return await self._service.add_file(
            session_id,
            content=content,
            file_name=file_name,
            content_type=content_type,
            owner=self._owner,
            client=self._client,
        )

    async def answer(
        self, session_id: str, question_id: str, request: SessionQuestionAnswer
    ) -> SessionQuestionAnswered:
        return await self._service.answer(
            session_id, question_id, request, owner=self._owner, client=self._client
        )

    async def pass_on(
        self, session_id: str, question_id: str
    ) -> SessionQuestionPassedOn:
        return await self._service.pass_on(
            session_id, question_id, owner=self._owner, client=self._client
        )

    async def reply(
        self, session_id: str, question_id: str, request: SessionQuestionReply
    ) -> SessionQuestionReplied:
        return await self._service.reply(
            session_id, question_id, request, owner=self._owner, client=self._client
        )

    async def follow(
        self,
        session_id: str,
        *,
        after: int,
        still_current: CallerCheck,
    ) -> SessionEventStream:
        return await self._service.follow(
            session_id,
            after=after,
            still_current=still_current,
            owner=self._owner,
            client=self._client,
        )


class BoundOwnerSessionAccess:
    """``OwnerSessionAccess`` for the owner."""

    def __init__(self, service: SessionService, *, owner: SessionOwner) -> None:
        self._service = service
        self._owner = owner

    async def list_sessions(
        self, *, client_ids: list[str] | None = None
    ) -> SessionListResponse:
        return await self._service.list_for_owner(
            owner=self._owner, client_ids=client_ids
        )

    async def get_record(self, session_id: str) -> SessionOwnerRecord:
        return await self._service.record_for_owner(session_id, owner=self._owner)

    async def get_steps(
        self, session_id: str, *, limit: int | None = None, since: str | None = None
    ) -> SessionSteps:
        return await self._service.steps_for_owner(
            session_id, owner=self._owner, limit=limit, since=since
        )

    async def close(self, session_id: str) -> SessionClosed:
        return await self._service.close_for_owner(session_id, owner=self._owner)

    async def delete(self, session_id: str) -> SessionDeleted:
        return await self._service.delete_for_owner(session_id, owner=self._owner)


__all__ = ["BoundOwnerSessionAccess", "BoundSessionAccess"]
