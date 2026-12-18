from typing import Literal, Protocol, runtime_checkable

from common.dto import (
    CancellationAck,
    ExecutionAck,
    ExecutionRequest,
    HITLRequest,
    HITLResponse,
    RunInfo,
    StepResult,
)
from common.dto.execution import OwnerCancelCause
from common.dto.hitl import ClientAnswerItem, ClientQuestion, PassOnStage


@runtime_checkable
class ExecutionEngine(Protocol):
    async def execute(self, request: ExecutionRequest) -> ExecutionAck: ...
    async def start_orchestration(
        self,
        request: ExecutionRequest,
        ack: ExecutionAck,
    ) -> None: ...
    def schedule_orchestration(
        self,
        request: ExecutionRequest,
        ack: ExecutionAck,
    ) -> None: ...
    def is_orchestration_pending(self, message_id: str) -> bool: ...
    def pending_orchestration_message_ids(
        self, conversation_id: str | None = None
    ) -> frozenset[str]: ...

    # A message whose Run never starts: ``session`` waits for the owner first.
    # ``has_run`` reads the stored Runs, whatever their state. ``end_unstarted``
    # logs the terminal status, raises when the log did not take it, and may be
    # repeated. Both ``_unstarted`` calls give back the claim ``execute`` keeps
    # for the start.
    async def has_run(self, conversation_id: str, message_id: str) -> bool: ...
    async def end_unstarted(
        self,
        conversation_id: str,
        message_id: str,
        client_request_id: str,
        status: Literal["canceled", "failed"],
    ) -> None: ...
    def release_unstarted(
        self, conversation_id: str, message_id: str, client_request_id: str
    ) -> None: ...
    async def cancel(
        self,
        conversation_id: str,
        message_id: str,
        *,
        requested_by_user_id: str,
        cause: OwnerCancelCause = "user_requested",
    ) -> bool | CancellationAck: ...
    async def get_runs_for_room(self, conversation_id: str) -> list[RunInfo]: ...
    async def has_settling_runs(self, conversation_id: str) -> bool: ...
    async def get_latest_runs_for_rooms(
        self, room_ids: list[str]
    ) -> dict[str, RunInfo]: ...
    async def get_runs_for_rooms(
        self, room_ids: list[str]
    ) -> dict[str, list[RunInfo]]: ...
    async def cancel_inflight_tasks(self) -> int: ...
    async def step_results(
        self, conversation_id: str, run_ids: list[str]
    ) -> dict[str, StepResult]: ...


@runtime_checkable
class HITLManager(Protocol):
    async def resolve_hitl_batch(
        self,
        conversation_id: str,
        interaction_id: str,
        answers: list[dict[str, str]],
        responder_id: str,
        client_request_id: str | None = None,
        answered_by_client_id: str | None = None,
        answered_by_person: bool = False,
    ) -> HITLResponse: ...

    async def answer_client_question(
        self,
        conversation_id: str,
        interaction_id: str,
        *,
        items: list[ClientAnswerItem] | None,
        answer: str | None,
        responder_id: str,
        answered_by_client_id: str,
        answered_by_person: bool = False,
        granted: bool | None = None,
    ) -> str: ...

    async def get_pending_hitl(self, conversation_id: str) -> list[HITLRequest]: ...
    async def get_client_questions(
        self, conversation_id: str, run_ids: list[str]
    ) -> list[ClientQuestion]: ...
    async def get_run_questions(
        self, conversation_id: str, run_ids: list[str]
    ) -> list[ClientQuestion]: ...
    async def get_pass_on_stages(
        self,
        conversation_id: str,
        run_id: str,
        questions: list[tuple[str, int]],
    ) -> list[PassOnStage]: ...
    async def forward_agent_question(
        self, conversation_id: str, interaction_id: str
    ) -> str: ...
    async def reply_client_question(
        self,
        conversation_id: str,
        interaction_id: str,
        *,
        reply_id: str,
        text: str,
        granted: bool | None,
    ) -> str: ...
    async def cancel_hitl_interaction(
        self,
        conversation_id: str,
        interaction_id: str,
        expected_version: int,
        *,
        cause: OwnerCancelCause = "user_requested",
    ) -> int: ...


@runtime_checkable
class RoomDistributedLock(Protocol):
    async def acquire(
        self, conversation_id: str, owner: str, ttl: int
    ) -> bool | None: ...
    async def renew(
        self, conversation_id: str, owner: str, ttl: int
    ) -> bool | None: ...
    async def release(self, conversation_id: str, owner: str) -> None: ...


__all__ = [
    "ClientQuestion",
    "ExecutionEngine",
    "HITLManager",
    "RoomDistributedLock",
]
