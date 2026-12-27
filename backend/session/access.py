"""Per-request binding of ``SessionService`` to its caller."""

from __future__ import annotations

from datetime import datetime

from client.protocols import ClientIdentity
from common.dto.question import Decision
from common.protocols import AgentNetworkTargetResolver, PreparedFileStream
from models.session import (
    ClientSessionList,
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
    SessionStatus,
    SessionSteps,
    SessionStepStatus,
    SessionUsage,
)
from session.protocols import CallerCheck, SessionEventStream
from session.service import SessionService


class BoundSessionAccess:
    """``SessionAccess`` for one client acting on the owner's agents."""

    def __init__(
        self,
        service: SessionService,
        *,
        client: ClientIdentity,
        resolver: AgentNetworkTargetResolver,
    ) -> None:
        self._service = service
        self._client = client
        self._resolver = resolver

    async def open(self, request: SessionOpenRequest) -> SessionOpened:
        return await self._service.open(request, client=self._client)

    async def send(self, request: SessionMessageRequest) -> SessionMessageResponse:
        return await self._service.send(
            request, client=self._client, resolver=self._resolver
        )

    async def add_file(
        self,
        session_id: str,
        *,
        name: str | None,
        mime_type: str | None,
        content: bytes,
    ) -> SessionFile:
        return await self._service.add_file(
            session_id,
            name=name,
            mime_type=mime_type,
            content=content,
            client=self._client,
        )

    async def read_file(
        self, session_id: str, file_id: str, *, chunk_size: int
    ) -> tuple[SessionFile, PreparedFileStream]:
        return await self._service.read_file(
            session_id, file_id, chunk_size=chunk_size, client=self._client
        )

    async def list_sessions(self) -> ClientSessionList:
        return await self._service.list_for_client(client=self._client)

    async def check(self, session_id: str) -> SessionStatus:
        return await self._service.check(session_id, client=self._client)

    async def step(self, session_id: str, step_id: str) -> SessionStepStatus:
        return await self._service.step(session_id, step_id, client=self._client)

    async def follow(
        self, session_id: str, *, after: int, still_current: CallerCheck
    ) -> SessionEventStream:
        return await self._service.follow(
            session_id, client=self._client, after=after, still_current=still_current
        )

    async def answer(
        self, session_id: str, question_id: str, answer: SessionQuestionAnswer
    ) -> SessionQuestionAnswered:
        return await self._service.answer(
            session_id, question_id, answer, client=self._client
        )

    async def cancel_step(self, session_id: str, step_id: str) -> SessionStepStatus:
        return await self._service.cancel_step(session_id, step_id, client=self._client)

    async def close(self, session_id: str) -> SessionClosed:
        return await self._service.close(session_id, client=self._client)

    async def delete(self, session_id: str) -> SessionDeleted:
        return await self._service.delete(session_id, client=self._client)


class BoundOwnerSessionAccess:
    """``OwnerSessionAccess`` for the signed-in owner and their agents."""

    def __init__(
        self, service: SessionService, *, resolver: AgentNetworkTargetResolver
    ) -> None:
        self._service = service
        self._resolver = resolver

    async def list_sessions(
        self,
        *,
        client_ids: list[str] | None,
        agent_ids: list[str] | None,
        rule_id: str | None,
        active_since: datetime | None,
        failed: bool,
        before: str | None,
    ) -> SessionListResponse:
        return await self._service.list_for_owner(
            client_ids=client_ids,
            agent_ids=agent_ids,
            rule_id=rule_id,
            active_since=active_since,
            failed=failed,
            before=before,
        )

    async def usage(self, *, time_zone: str) -> SessionUsage:
        return await self._service.usage_for_owner(time_zone)

    async def get_record(self, session_id: str) -> SessionOwnerRecord:
        return await self._service.record_for_owner(session_id)

    async def get_steps(
        self, session_id: str, *, limit: int | None, since: str | None
    ) -> SessionSteps:
        return await self._service.steps_for_owner(session_id, limit=limit, since=since)

    async def answer_question(
        self, session_id: str, question_id: str, answer: Decision
    ) -> SessionQuestionAnswered:
        return await self._service.answer_question(
            session_id, question_id, answer, resolver=self._resolver
        )

    async def close(self, session_id: str) -> SessionClosed:
        return await self._service.close_for_owner(session_id)

    async def delete(self, session_id: str) -> SessionDeleted:
        return await self._service.delete_for_owner(session_id)


__all__ = ["BoundOwnerSessionAccess", "BoundSessionAccess"]
