"""The model loop's host on a chat turn.

``ChatTurnHost`` implements ``ModelLoopHost``
(``chat/orchestrator/contracts/ports.py``) on the turn record: the loop's state is
``turn.loop_state``, every checkpoint is one ``TurnTask.write``, and every
loop event becomes a room frame through the frame writer. Each method keeps
the contract of the kernel method of the same name
(``execution/orchestrator/kernel.py``), without what a turn cannot reach
before PR 4 and PR 5: recovery, questions and parked interactions.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any, Literal

from chat.orchestrator import choices, questions, steps
from chat.orchestrator.catalog import ChatToolCatalog
from chat.orchestrator.client import ClientApi, ClientApiError, SessionGone
from chat.orchestrator.contracts.budget import (
    BudgetExceeded,
    BudgetPolicy,
    apply_suspension_clock,
)
from chat.orchestrator.contracts.lifecycle import SessionEvent
from chat.orchestrator.contracts.models import (
    AssistantMessage,
    OrchestratorProfile,
    OrchestratorRunState,
    PendingTermination,
    PreparedResourceRef,
    RecoveryClaim,
    ResolvedTool,
    SessionNotice,
    ToolBatchEntry,
    ToolDefinition,
    ToolInteractionMessage,
    ToolResult,
)
from chat.orchestrator.contracts.ports import CancellationSignal, ModelRuntime
from chat.orchestrator.contracts.run_state import (
    KernelConflict,
    KernelLifecycle,
    KernelRunEnded,
    KernelRunResult,
    SystemClock,
    UUIDFactory,
    _assistant_text,
    _batch_internal_turn_id,
    _canonical_final_turn_closure,
    _canonical_turn_closure,
    _finalization_candidate,
    _flush_batch,
    _new_tool_batch,
    _outcome_for_status,
    _result_text,
    _terminal_closure_is_complete,
    _terminal_closure_plan,
    _TurnClosureFacts,
)
from chat.orchestrator.contracts.settlement import (
    TerminalCommitRequest,
    TerminalDecisionFacts,
    TerminalStatusCommitRequest,
    commit_terminal_decision,
    commit_terminal_status,
)
from chat.orchestrator.contracts.transcript import unresolved_call_ids
from chat.orchestrator.core_reads import ClientRequestIdResolver
from chat.orchestrator.files import ChatFileReader
from chat.orchestrator.frames import FrameWriter, RoomDeleting
from chat.orchestrator.memory import artifact_ref
from chat.orchestrator.repository import (
    MongoChatTurnStore,
    MongoQuestionDecisionStore,
    MongoRoomSessionLinkStore,
)
from chat.orchestrator.stream import (
    ENDED_STATES,
    StreamReader,
    TurnNotes,
    stop_reader,
)
from chat.orchestrator.task import (
    CANCEL_REASON,
    CancelCause,
    TurnCanceled,
    TurnTask,
    TurnWriteConflict,
)
from chat.orchestrator.turns import (
    ChatTurn,
    RoomSessionLink,
    TurnCall,
    TurnSettlement,
)
from common.dto import MessageRecord, RoomInfo
from common.observability import events as E
from common.observability import log_id
from common.protocols import EventPublisher
from common.run_status import TERMINAL_RUN_STATUSES
from common.utils.logger import get_logger
from conversation.protocols import ConversationMessageWriter
from llm_gateway import provider_unavailable_message

logger = get_logger(__name__)

TerminalStatus = Literal["failed", "canceled", "budget_exhausted"]
CancellationCause = Literal[
    "user_requested", "room_closed", "shutdown", "policy", "owner_refused"
]

# All the Step cancels of one end share this deadline.
CANCEL_DEADLINE_SECONDS = 30.0

# The reason of a turn whose Session closed after a Step was accepted.
SESSION_CLOSED = "session_closed"
SESSION_TITLE_LIMIT = 120


def session_request_id(room_id: str, count: int) -> str:
    """The ``client_request_id`` of the room's Session number ``count``."""

    return f"chat-room:{room_id}:{count}"


# The loop statuses a cancel may move to ``canceling`` (the core's rule,
# ``execution/orchestrator_routing.py``).
MARKABLE_STATUSES = frozenset(
    {"queued", "running", "waiting_external", "awaiting_user"}
)


class HostWriteError(RuntimeError):
    """A host write refused its value.

    Not a ``ValueError``: the loop terminates ``public_text_oversized`` on
    any ``ValueError`` from its stream block, and a refused write must leave
    the turn open instead (O10).
    """


class TurnLeftOpen(RuntimeError):
    """The turn could not settle; it is left open for PR 4's recovery."""


class _MillisecondClock:
    """UTC now cut to milliseconds, as BSON keeps it."""

    def __init__(self, clock: SystemClock) -> None:
        self._clock = clock

    def now(self) -> datetime:
        value = self._clock.now().astimezone(UTC)
        return value.replace(microsecond=(value.microsecond // 1000) * 1000)


class _NoCatalog:
    """The catalog before discovery: no tools."""

    def list_tools(self, run: OrchestratorRunState) -> list[ToolDefinition]:
        return []

    def resolve(self, run: OrchestratorRunState, tool_name: str) -> ResolvedTool:
        raise KeyError(tool_name)


@dataclass(frozen=True, slots=True)
class TurnDeps:
    """What a turn's driver and host take from the composition root."""

    store: MongoChatTurnStore
    links: MongoRoomSessionLinkStore
    # The ``request_user_input`` cards' decisions (plan 4.6).
    decisions: MongoQuestionDecisionStore
    frames: FrameWriter
    client: ClientApi
    profiles: Callable[[str], OrchestratorProfile]
    get_room: Callable[[str], Awaitable[RoomInfo | None]]
    get_user_message: Callable[[str], Awaitable[MessageRecord | None]]
    message_writer: ConversationMessageWriter
    event_publisher: EventPublisher
    request_ids: ClientRequestIdResolver
    model_runtime: ModelRuntime
    context_compiler: Any
    secret_values: Callable[[], tuple[str, ...]]
    clock: SystemClock | None = None
    # ``approval_deadline_hours``: a ``request_user_input`` card's expiry.
    ask_deadline_hours: float | None = None
    client_clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    id_factory: Any = None
    # The turns whose ``run_turn`` entered the model loop in this process:
    # recovery closes them instead of resuming (B3 O8, O10), even when the
    # ``left_open_at`` write failed.
    ran_here: set[str] = field(default_factory=set)
    # The rooms being deleted in this process (plan 2.8), shared with the
    # frame writer and ``accept``.
    deleting: set[str] = field(default_factory=set)
    # A chat attachment's text for the first user message (today's
    # ``_attachment_text``); ``None`` reads no text.
    attachment_text: Callable[[Any], Awaitable[str | None]] | None = None
    # The chat room's files a call's attachments are copied from (B6 3.5);
    # ``None`` ends a call that names a file ``file_not_found``.
    chat_files: ChatFileReader | None = None


class ChatTurnHost:
    # Set: the shared loop offers both question tools (B5 4.5); the batch
    # routes them itself.
    supervisor_hitl = choices.SUPERVISOR_HITL

    def __init__(self, task: TurnTask, notes: TurnNotes, deps: TurnDeps) -> None:
        self.task = task
        self.notes = notes
        self.deps = deps
        self.clock = _MillisecondClock(deps.clock or SystemClock())
        self.id_factory = deps.id_factory or UUIDFactory()
        self.budget_policy = BudgetPolicy()
        self.model_runtime = deps.model_runtime
        self.context_compiler = deps.context_compiler
        self.tool_catalog: ChatToolCatalog | _NoCatalog = _NoCatalog()
        self.client = deps.client
        self.client_clock = deps.client_clock
        self.sleep = deps.sleep
        self.link_cursor: int | None = None
        self.gate_decision: str | None = None
        self._written_cursor: int | None = None
        # Set by ``reset_cursor``: the next cursor write goes down too.
        self._cursor_reset = False
        self._sequence = 0
        # Whether this host tried a write: a turn write, a frame or a send.
        self.wrote = False
        # Set while ``execute_tool_batch`` runs: ``_load`` does not mark there.
        self.in_batch = False
        # Set while ``resume_batch`` runs its batch: no reader watched its
        # Steps while the turn had no task, so a cancel reads them first.
        self.resumed_batch = False
        # Set while ``_terminate`` runs: its writes go on over a cancel.
        self._terminating = False
        # Set when a card's Step ended in a way that ends the turn (B5 plan
        # 4.9): ``canceled`` or ``expired``.
        self.question_end: questions.StepOutcome | None = None
        # Whether the decisions store may hold a ``request_user_input``
        # decision not yet applied (4.11).
        self.decisions_due = True
        # The Steps read again at once after a read that showed
        # ``waiting_on_client`` with no question.
        self.read_again: set[str] = set()

    # -- the turn ------------------------------------------------------------------

    @property
    def public_secret_values(self) -> tuple[str, ...]:
        """Read at every use, so a key rotated after the host was built is
        redacted too (re-plan 4.7)."""

        return tuple(self.deps.secret_values())

    @property
    def turn(self) -> ChatTurn:
        return self.task.turn

    @property
    def session_id(self) -> str:
        session_id = self.turn.session_id
        if session_id is None:
            raise KernelConflict("the turn has no Session")
        return session_id

    def active_deadline(self) -> float:
        """A call's client deadline while the turn runs: now plus what is
        left of the turn's active time."""

        state = self.turn.loop_state
        remaining = (
            0.0
            if state is None
            else max(0.0, (state.budget.deadline_at - self.clock.now()).total_seconds())
        )
        return self.client_clock() + remaining

    def other_session_refs(self) -> frozenset[str]:
        """The refs of the turn's files returned in a Session that is no
        longer the turn's: never offered, never sent (B6 3.3)."""

        turn = self.turn
        return frozenset(
            file.ref_id
            for file in turn.files
            if file.kind == "artifact" and file.session_id != turn.session_id
        )

    async def artifact_metadata_reader(
        self, ref_id: str, *, conversation_id: str, room_epoch: int
    ) -> PreparedResourceRef | None:
        """A file a call of the turn returned, as the manifest's ref (B6 3.7);
        ``None`` for a ref no call returned."""

        for call in self.turn.calls:
            for reply in call.reply_files:
                if artifact_ref(str(reply.get("file_id") or "")) == ref_id:
                    return PreparedResourceRef(
                        ref_id=ref_id,
                        kind="artifact",
                        source_message_id=self.turn.user_message_id,
                        mime_type=reply.get("mime_type"),
                        size_bytes=int(reply.get("size_bytes") or 0),
                        content_digest="",
                    )
        return None

    def call(self, call_id: str) -> TurnCall:
        return next(call for call in self.turn.calls if call.call_id == call_id)

    def call_of(self, model_call_id: str) -> TurnCall:
        """The stored call of a model tool call."""

        return next(
            call for call in self.turn.calls if call.model_call_id == model_call_id
        )

    def calls_with(self, call_id: str, **changes: object) -> list[TurnCall]:
        return [
            call.model_copy(update=changes) if call.call_id == call_id else call
            for call in self.turn.calls
        ]

    # -- events --------------------------------------------------------------------

    async def lifecycle(
        self, event_type: str, run: OrchestratorRunState, payload: dict[str, object]
    ) -> None:
        """Write one loop event as its room frame, translated with the
        turn's catalog on every event (``container.py``'s translation)."""

        self._sequence += 1
        self.wrote = True
        event = SessionEvent(
            event_type=event_type,  # type: ignore[arg-type]
            session_id=run.session_id,
            run_id=run.run_id,
            causation_id=run.request.user_message_id,
            sequence=self._sequence,
            timestamp=self.clock.now(),
            payload=payload or {"status": run.status},
            conversation_id=run.conversation_id,
            user_message_id=run.request.user_message_id,
            client_request_id=run.client_request_id,
        )
        await self.deps.frames.run_event(self.turn, event, run.tool_catalog)

    async def _emit(
        self,
        lifecycle: KernelLifecycle | None,
        event_type: str,
        run: OrchestratorRunState,
        payload: dict[str, object],
    ) -> None:
        if lifecycle is None:
            return
        self._refuse_canceling()
        try:
            await lifecycle(event_type, run, payload)
        except ValueError as exc:
            raise HostWriteError("a room frame was refused") from exc

    # -- the loop state ------------------------------------------------------------

    async def _load(self, run_id: str) -> OrchestratorRunState:
        """The loop state; a cancel asked of the task is stored first.

        Outside the batch and ``_terminate``, a set signal moves the turn
        to ``canceling`` (``mark_canceling``), so the loop finds it, as the
        kernel's load finds a canceled Run. A runner being cancelled (a
        shutdown or a deletion) stops here instead.
        """

        _stop_if_cancelled()
        state = self.turn.loop_state
        if state is None or state.run_id != run_id:
            raise KeyError(run_id)
        cause = self.task.pending_cause
        if (
            self.task.cancel_signal.cancelled
            and cause is not None
            and not self.in_batch
            and not self._terminating
            and self.turn.status != "canceling"
        ):
            await self.mark_canceling(cause)
            state = self.turn.loop_state
            assert state is not None
        return state

    @staticmethod
    def cancellation_pending(state: OrchestratorRunState) -> KernelRunResult:
        """The loop's result for a turn its cancel stopped."""

        return KernelRunResult("cancellation_pending", state)

    def _refuse_canceling(self) -> None:
        """Once ``canceling`` is stored, only the cancel finish writes
        (``kernel.py``'s ``KernelCancellationPending``)."""

        if (
            self.turn.status == "canceling"
            and not self.task.cancel_handled
            and not self._terminating
        ):
            raise TurnCanceled

    async def _checkpoint(
        self,
        run: OrchestratorRunState,
        *,
        updates: dict[str, object],
        command_id: str,
    ) -> OrchestratorRunState:
        return await self._commit(run, updates=updates, command_id=command_id)

    async def _commit(
        self,
        run: OrchestratorRunState,
        *,
        updates: dict[str, object],
        command_id: str,
        turn_changes: dict[str, object] | None = None,
        status: str | None = None,
    ) -> OrchestratorRunState:
        """One checkpoint of the loop state, with any turn fields, in one write.

        As the kernel's ``_checkpoint`` with the run store's checks: a
        replayed command returns the current state; a stale state is a lost
        write; an ended state is never written over. The deadline clock
        stops while the turn waits.
        """

        self._refuse_canceling()
        current = self.turn.loop_state
        if current is None:
            raise KernelConflict("the turn has no loop state")
        if command_id in current.processed_command_ids:
            return current
        if run.state_version != current.state_version:
            raise TurnWriteConflict
        if current.status in TERMINAL_RUN_STATUSES:
            raise KernelRunEnded(current, ())
        now = self.clock.now()
        turn_status = status or self.turn.status
        budget = updates.get("budget", run.budget)
        clocked = apply_suspension_clock(
            budget,  # type: ignore[arg-type]
            suspended=turn_status == "waiting",
            now=now,
        )
        candidate = run.model_copy(
            update={
                **updates,
                "budget": clocked,
                "processed_command_ids": [*run.processed_command_ids, command_id],
                "state_version": run.state_version + 1,
                "updated_at": now,
            }
        )
        await self._write(
            {
                **(turn_changes or {}),
                "loop_state": candidate,
                "status": turn_status,
                "updated_at": now,
            }
        )
        state = self.turn.loop_state
        assert state is not None
        return state

    async def _write(self, change: dict[str, Any]) -> ChatTurn:
        self.wrote = True
        try:
            return await self.task.write(change)
        except ValueError as exc:
            raise HostWriteError("the turn's write was refused") from exc

    async def _set_entry(
        self,
        run: OrchestratorRunState,
        batch_index: int,
        entry_index: int,
        *,
        state: str,
        command: str,
        result: ToolResult | None = None,
        public_id: str | None = None,
        public_terminal_emitted: bool | None = None,
        turn_changes: dict[str, object] | None = None,
    ) -> OrchestratorRunState:
        """Write one tool entry (``kernel.py``'s ``_update_entry``)."""

        batches = list(run.tool_batches)
        batch = batches[batch_index]
        entries = list(batch.entries)
        update: dict[str, object] = {"state": state, "buffered_terminal_result": result}
        if public_id is not None:
            update["opaque_public_call_id"] = public_id
        if public_terminal_emitted is not None:
            update["public_terminal_emitted"] = public_terminal_emitted
        entries[entry_index] = entries[entry_index].model_copy(update=update)
        batches[batch_index] = batch.model_copy(update={"entries": entries})
        return await self._commit(
            run,
            updates={"tool_batches": batches},
            command_id=command,
            turn_changes=turn_changes,
        )

    async def _reserve_tool_budget(
        self,
        run: OrchestratorRunState,
        batch_index: int,
        entry_index: int,
        *,
        command: str,
    ) -> OrchestratorRunState:
        batches = list(run.tool_batches)
        batch = batches[batch_index]
        entries = list(batch.entries)
        entries[entry_index] = entries[entry_index].model_copy(
            update={"budget_reserved": True}
        )
        batches[batch_index] = batch.model_copy(update={"entries": entries})
        return await self._checkpoint(
            run,
            updates={
                "budget": self.budget_policy.record_tool_calls(run.budget, 1),
                "tool_batches": batches,
            },
            command_id=command,
        )

    # -- the kernel's small rules (re-plan 4.2) -------------------------------------

    @staticmethod
    def _tool_label(run: OrchestratorRunState, tool_name: str) -> str | None:
        if run.tool_catalog is None:
            return None
        for entry in run.tool_catalog.entries:
            if entry.definition.name == tool_name:
                label = entry.definition.label.strip()
                return label or None
        return None

    def _stable_id(self, run: OrchestratorRunState, *parts: object) -> str:
        raw = ":".join([run.run_id, *(str(part) for part in parts)])
        return sha256(raw.encode()).hexdigest()

    async def _append_assistant(
        self, run: OrchestratorRunState, assistant: AssistantMessage
    ) -> OrchestratorRunState:
        updates: dict[str, object] = {"transcript": [*run.transcript, assistant]}
        if assistant.tool_calls:
            updates["tool_batches"] = [
                *run.tool_batches,
                _new_tool_batch(
                    assistant, internal_turn_id=run.active_internal_turn_id
                ),
            ]
        else:
            updates.update(
                proposed_final_message_id=assistant.message_id,
                status="finalizing",
            )
        return await self._checkpoint(
            run, updates=updates, command_id=f"assistant:{assistant.message_id}"
        )

    async def _ensure_tool_batch(
        self, run: OrchestratorRunState, assistant: AssistantMessage
    ) -> OrchestratorRunState:
        if any(
            batch.assistant_message_id == assistant.message_id
            for batch in run.tool_batches
        ):
            return run
        call_ids = {call.call_id for call in assistant.tool_calls}
        if not call_ids:
            raise KernelConflict("tool batch reconstruction is inconsistent")
        presented = {
            message.call_id
            for message in run.transcript
            if isinstance(message, ToolInteractionMessage)
        }
        if not call_ids.issubset(unresolved_call_ids(run.transcript) | presented):
            raise KernelConflict("tool batch reconstruction is inconsistent")
        return await self._checkpoint(
            run,
            updates={
                "tool_batches": [
                    *run.tool_batches,
                    _new_tool_batch(
                        assistant, internal_turn_id=run.active_internal_turn_id
                    ),
                ]
            },
            command_id=f"reconstruct-tool-batch:{assistant.message_id}",
        )

    async def _record_model_event(
        self,
        run: OrchestratorRunState,
        turn_id: str,
        event: Any,
        *,
        message_id: str | None = None,
    ) -> OrchestratorRunState:
        attempt = event.attempt or 1
        attempt_key = (
            f"{turn_id}:{message_id}:{attempt}"
            if message_id is not None
            else f"{turn_id}:{attempt}"
        )
        if event.kind == "attempt_started":
            budget = self.budget_policy.record_provider_attempt(
                run.budget, run.profile, attempt_key=attempt_key, retry=attempt > 1
            )
            return await self._checkpoint(
                run,
                updates={"budget": budget},
                command_id=f"provider-attempt:{attempt_key}",
            )
        if event.kind == "usage" and event.usage is not None:
            budget = self.budget_policy.record_usage_snapshot(
                run.budget, attempt_key=attempt_key, usage=event.usage
            )
            usage_key = (
                f"{event.usage.input_tokens}:{event.usage.output_tokens}:"
                f"{event.usage.cache_read_tokens}:{event.usage.cache_write_tokens}"
            )
            run = await self._checkpoint(
                run,
                updates={"budget": budget},
                command_id=f"provider-usage:{attempt_key}:{usage_key}",
            )
            self.budget_policy.before_token_side_effect(run.budget, run.profile)
        return run

    async def _reserve_model_retry(
        self, run: OrchestratorRunState
    ) -> OrchestratorRunState | KernelRunResult:
        """As the kernel's, without its recovery of a closure committed just
        before a crash (PR 4 rebuilds that from the room log)."""

        previous = next(
            (
                key
                for key in reversed(run.budget.provider_attempt_keys)
                if not key.startswith("kernel-retry:") and key.count(":") >= 2
            ),
            None,
        )
        if previous is None:
            return run
        invocation_key = previous.rsplit(":", 1)[0]
        if any(
            isinstance(message, AssistantMessage)
            and invocation_key.endswith(f":{message.message_id}")
            for message in run.transcript
        ):
            return run
        if any(
            isinstance(message, SessionNotice)
            and message.code == "context_overflow"
            and message.notice_id.startswith(f"context-overflow:{invocation_key}:")
            for message in run.transcript
        ):
            return run
        attempt_key = f"kernel-retry:{invocation_key}"
        try:
            budget = self.budget_policy.record_provider_attempt(
                run.budget, run.profile, attempt_key=attempt_key, retry=True
            )
        except BudgetExceeded:
            return await self._terminate(
                run, status="failed", reason="provider_retries"
            )
        if budget is not run.budget:
            run = await self._checkpoint(
                run,
                updates={"budget": budget},
                command_id=f"provider-attempt:{attempt_key}",
            )
        return run

    # -- tools ---------------------------------------------------------------------

    async def _execute_tool_batch(
        self,
        run: OrchestratorRunState,
        assistant: AssistantMessage,
        signal: CancellationSignal,
        *,
        lifecycle: KernelLifecycle | None = None,
    ) -> KernelRunResult | Literal["retry", "decide"] | None:
        return await steps.execute_tool_batch(
            self, run, assistant, signal, lifecycle=lifecycle
        )

    def tool_end_payload(
        self,
        run: OrchestratorRunState,
        entry: ToolBatchEntry,
        result: ToolResult,
        internal_turn_id: str,
        *,
        result_text: str | None = None,
    ) -> dict[str, object]:
        """The ``tool_execution_completed`` payload of ``kernel.py``'s
        ``_publish_checkpointed_tool_terminals``. The agent's own message is
        marked, since the card shows Hybro's in the same place."""

        error_message = result.error_message
        if result.agent_error_message:
            error_message = f"The agent said: {result.agent_error_message}"
        return {
            "public_event_id": f"public:{run.run_id}:{entry.opaque_public_call_id}:end",
            "call_id": entry.call_id,
            "public_call_id": entry.opaque_public_call_id,
            "internal_turn_id": internal_turn_id,
            "status": result.status,
            "result_status": result.status,
            "result_error_code": result.agent_error_code or result.error_code,
            "result_error_message": error_message,
            "tool_name": entry.tool_name,
            "agent_label": self._tool_label(run, entry.tool_name),
            "duration_ms": 0,
            "result_text": _result_text(result) if result_text is None else result_text,
        }

    async def _publish_checkpointed_tool_terminals(
        self,
        run: OrchestratorRunState,
        batch_index: int,
        *,
        lifecycle: KernelLifecycle | None,
        internal_turn_id: str,
    ) -> OrchestratorRunState:
        for entry_index in range(len(run.tool_batches[batch_index].entries)):
            entry = run.tool_batches[batch_index].entries[entry_index]
            result = entry.buffered_terminal_result
            if (
                entry.state != "terminal"
                or result is None
                or entry.public_terminal_emitted
                or entry.opaque_public_call_id is None
            ):
                continue
            await self._emit(
                lifecycle,
                "tool_execution_completed",
                run,
                self.tool_end_payload(run, entry, result, internal_turn_id),
            )
            run = await self._set_entry(
                run,
                batch_index,
                entry_index,
                state="terminal",
                result=result,
                public_terminal_emitted=True,
                command=f"public-tool-end:{entry.call_id}",
            )
        return run

    # -- ending --------------------------------------------------------------------

    async def _close_active_attempt(  # noqa: C901
        self,
        run: OrchestratorRunState,
        *,
        disposition: Literal["error", "aborted"],
        error_summary: str | None = None,
        termination: PendingTermination | None = None,
    ) -> tuple[OrchestratorRunState, str | None]:
        """Close every open part of the turn before it ends.

        As ``kernel.py``'s, reading the room log through the frame writer
        where the kernel reads its canonical events. A call parked on a
        question held for the model closes ``interaction_abandoned``, as the
        kernel's closeout of an abandoned interaction; its Step is canceled
        with the turn's other open Steps (B5 plan 4.10 step 3).
        """

        lifecycle = self.lifecycle
        active_turn_id = run.active_internal_turn_id
        if termination is None and choices.has_parked(run):
            # A model retry (B5 4.10, "A close that does not end the turn"):
            # each held Step is canceled by id and its entries close
            # ``interaction_abandoned``, so no Step stays held in the core.
            run = await choices.drop_parked(self, run)
        records = await self.deps.frames.turn_rows(self.turn)
        plan = _terminal_closure_plan(
            run,
            records,
            canonical_reader_available=True,
            public_secret_values=self.public_secret_values,
        )
        if termination is not None and run.pending_termination is None:
            run = await self._checkpoint(
                run,
                updates={"pending_termination": termination},
                command_id=f"terminate-intent:{run.run_id}",
            )
        for public_id in plan.replayed_public_tool_call_ids:
            found = next(
                (
                    (batch_index, entry_index, entry)
                    for batch_index, batch in enumerate(run.tool_batches)
                    for entry_index, entry in enumerate(batch.entries)
                    if entry.opaque_public_call_id == public_id
                ),
                None,
            )
            if found is None:  # pragma: no cover - the plan proved it
                raise KernelConflict("canonical Tool end child disappeared")
            batch_index, entry_index, entry = found
            run = await self._set_entry(
                run,
                batch_index,
                entry_index,
                state="terminal",
                result=entry.buffered_terminal_result,
                public_terminal_emitted=True,
                command=f"recover-public-tool-end:{public_id}",
            )
        if plan.active_message_end is not None:
            owner, message_id = plan.active_message_end
            payload: dict[str, object] = {
                "public_event_id": f"public:{run.run_id}:{owner}:{message_id}:message_end",
                "internal_turn_id": owner,
                "message_id": message_id,
                "stop_reason": "error" if disposition == "error" else "aborted",
                "disposition": disposition,
                "text": run.active_public_text,
            }
            if disposition == "error":
                payload["error_summary"] = (
                    error_summary or "The response could not be completed."
                )
            await self._emit(lifecycle, "message_completed", run, payload)
        for batch_index in range(len(run.tool_batches)):
            run = await self._publish_checkpointed_tool_terminals(
                run,
                batch_index,
                lifecycle=lifecycle,
                internal_turn_id=_batch_internal_turn_id(run.tool_batches[batch_index]),
            )
        for batch_index in range(len(run.tool_batches)):
            owner = _batch_internal_turn_id(run.tool_batches[batch_index])
            for entry_index in range(len(run.tool_batches[batch_index].entries)):
                entry = run.tool_batches[batch_index].entries[entry_index]
                if entry.state == "terminal":
                    continue
                public_child = entry.opaque_public_call_id is not None
                is_parked = (
                    entry.state in {"input_required", "auth_required"}
                    or choices.superseded(self, entry)
                ) and (
                    entry.suspended_call_record_id is not None
                    and entry.interaction_id is not None
                )
                result = ToolResult(
                    call_id=entry.call_id,
                    tool_name=entry.tool_name,
                    status=(
                        "canceled"
                        if is_parked or disposition == "aborted"
                        else "failed"
                    ),
                    content=[],
                    artifact_refs=[],
                    error_code=(
                        "interaction_abandoned"
                        if is_parked
                        else (
                            "run_canceled"
                            if disposition == "aborted"
                            else (
                                "run_failed"
                                if public_child
                                else "skipped_due_to_run_terminal"
                            )
                        )
                    ),
                    error_message=None,
                )
                run = await self._set_entry(
                    run,
                    batch_index,
                    entry_index,
                    state="terminal",
                    result=result,
                    command=f"public-close-tool:{entry.call_id}:{disposition}",
                )
                if not public_child:
                    continue
                entry = run.tool_batches[batch_index].entries[entry_index]
                await self._emit(
                    lifecycle,
                    "tool_execution_completed",
                    run,
                    self.tool_end_payload(run, entry, result, owner, result_text=""),
                )
                run = await self._set_entry(
                    run,
                    batch_index,
                    entry_index,
                    state="terminal",
                    result=result,
                    public_terminal_emitted=True,
                    command=f"public-close-tool-emitted:{entry.call_id}",
                )
        for batch_index in range(len(run.tool_batches)):
            batch = run.tool_batches[batch_index]
            if batch.results_flushed:
                continue
            if not all(entry.state == "terminal" for entry in batch.entries):
                raise KernelConflict("terminal Tool sweep left an open entry")
            transcript, flushed = _flush_batch(run.transcript, batch, self.clock.now())
            batches = list(run.tool_batches)
            batches[batch_index] = flushed
            run = await self._checkpoint(
                run,
                updates={"tool_batches": batches, "transcript": transcript},
                command_id=f"public-flush-closed-batch:{batch.assistant_message_id}",
            )
        if not _terminal_closure_is_complete(run):
            raise KernelConflict("terminal Tool closure invariant is incomplete")
        for turn_plan in plan.turns:
            closure = _canonical_turn_closure(run, turn_plan.internal_turn_id)
            expected = _TurnClosureFacts(
                message_id=turn_plan.message_id,
                public_tool_call_ids=turn_plan.public_tool_call_ids,
            )
            if closure != expected:
                raise KernelConflict("canonical turn closure inventory changed")
            if not turn_plan.emit_turn_end:
                continue
            await self._emit(
                lifecycle,
                "turn_completed",
                run,
                {
                    "public_event_id": (
                        f"public:{run.run_id}:{turn_plan.internal_turn_id}:"
                        f"turn_end:{disposition}"
                    ),
                    "internal_turn_id": turn_plan.internal_turn_id,
                    "message_id": turn_plan.message_id,
                    "tool_call_ids": list(turn_plan.public_tool_call_ids),
                    "status": disposition,
                },
            )
        if any(
            (
                run.active_internal_turn_id,
                run.active_assistant_message_id,
                run.active_attempt,
                run.active_public_text,
                run.greatest_public_text_offset,
            )
        ):
            run = await self._checkpoint(
                run,
                updates={
                    "active_internal_turn_id": None,
                    "active_assistant_message_id": None,
                    "active_attempt": None,
                    "active_public_text": "",
                    "greatest_public_text_offset": 0,
                },
                command_id=(
                    f"public-close-attempt:{active_turn_id or 'orphaned'}:{disposition}"
                ),
            )
        return run, active_turn_id or (
            plan.turns[-1].internal_turn_id if plan.turns else None
        )

    async def _terminate(
        self,
        run: OrchestratorRunState,
        *,
        status: TerminalStatus,
        reason: str,
        cancellation_cause: CancellationCause | None = None,
    ) -> KernelRunResult:
        """End the turn without an answer, in three steps.

        1. Close the active attempt and commit the terminal status; the
           settled state is written with the turn ``settling``.
        2. ``run_settled`` and the terminal processing status, then the
           turn's terminal status and reason, both from the stored state.
        3. Cancel the turn's Steps still open.

        A stored ``canceling`` state that this call is not the cancel of is
        settled as that cancel, with its stored cause (``kernel.py``'s
        ``_terminate``). A failure is logged, marks the turn
        ``left_open_at`` and leaves it open for recovery.
        """

        self._terminating = True
        try:
            return await self._terminate_steps(
                status=status, reason=reason, cancellation_cause=cancellation_cause
            )
        except (TurnWriteConflict, TurnLeftOpen, RoomDeleting):
            raise
        except Exception as exc:
            logger.emit(
                E.CHAT_TURN_FAILED,
                turn_id=log_id(self.turn.turn_id),
                error_class=type(exc).__name__,
                stage="terminate",
            )
            await self.mark_left_open()
            raise TurnLeftOpen("the turn could not end") from exc
        finally:
            self._terminating = False

    # -- the Session closes (plan 2.6) -------------------------------------------

    async def session_title(self) -> str | None:
        room = await self.deps.get_room(self.turn.room_id)
        title = room.room_name.strip() if room is not None else ""
        return title[:SESSION_TITLE_LIMIT] or None

    async def open_next_session(
        self, link: RoomSessionLink, *, deadline: float
    ) -> RoomSessionLink:
        """Open the room's Session ``n + 1`` and write the link: the old id
        to ``past_session_ids``, open, no cursor, an empty file map. The request id makes a
        retry after a crash return the same Session."""

        count = link.session_count + 1
        self.check_not_deleting()
        session_id = await self.client.open_session(
            client_request_id=session_request_id(link.room_id, count),
            title=await self.session_title(),
            waits=self.task,
            deadline=deadline,
        )
        opened = link.model_copy(
            update={
                "session_id": session_id,
                "session_count": count,
                "past_session_ids": [*link.past_session_ids, link.session_id],
                "state": "open",
                "stream_cursor": None,
                "opened_at": self.clock.now(),
                "state_version": link.state_version + 1,
                # The map names copies in the old Session only.
                "files": {},
            }
        )
        if not await self.deps.links.replace(opened, link.state_version):
            if self.turn.room_id in self.deps.deleting:
                # The deletion marked the link first: the Session it never
                # recorded goes now.
                await self.client.delete_session(session_id)
                raise RoomDeleting()
            raise RuntimeError("the room's link changed")
        logger.emit(
            E.CHAT_SESSION_REOPENED,
            room_id=log_id(link.room_id),
            session_count=count,
        )
        return opened

    async def session_gone(self) -> KernelRunResult | None:
        """The turn's Session is closed or gone (plan 2.6): ``None`` when the
        turn moved to another Session and its unsent calls go there, else
        the turn's end, ``failed`` ``session_closed``.

        A link that already names another Session (a crash after a switch,
        before the turn's write) is adopted. Otherwise the link is marked
        closed, and Session ``n + 1`` is opened only while no call of the
        turn has a receipt: after one, the core canceled the Session's
        Steps on close, and the turn ends without cancelling them.
        """

        turn = self.turn
        link = await self.deps.links.get(turn.room_id)
        if link is not None and link.state == "deleting":
            raise RoomDeleting()
        if link is not None and link.state == "open":
            if link.session_id != turn.session_id:
                await self._move_to(link)
                return None
            link = await self._close_link(link)
        if link is None or link.state != "closed" or self.has_receipt():
            state = await self._load(turn.turn_id)
            return await self._terminate(state, status="failed", reason=SESSION_CLOSED)
        link = await self.open_next_session(
            link, deadline=self.client_clock() + steps.WAITING_CALL_SECONDS
        )
        await self._move_to(link)
        return None

    def has_receipt(self) -> bool:
        """Whether the core accepted a Step of the turn: after that, a
        closed Session ends the turn."""

        return any(call.receipt_at is not None for call in self.turn.calls)

    async def _close_link(self, link: RoomSessionLink) -> RoomSessionLink:
        closed = link.model_copy(
            update={"state": "closed", "state_version": link.state_version + 1}
        )
        if not await self.deps.links.replace(closed, link.state_version):
            raise RuntimeError("the room's link changed")
        return closed

    async def mark_link_closed(self) -> None:
        """A turn that is ending met a closed Session: mark the link closed
        when it is open and names the turn's Session, best effort; never
        open another."""

        try:
            link = await self.deps.links.get(self.turn.room_id)
            if (
                link is not None
                and link.state == "open"
                and link.session_id == self.turn.session_id
            ):
                await self._close_link(link)
        except Exception as exc:
            logger.emit(
                E.CHAT_TURN_FAILED,
                turn_id=log_id(self.turn.turn_id),
                error_class=type(exc).__name__,
                stage="link_closed",
            )

    async def _move_to(self, link: RoomSessionLink) -> None:
        """Move the turn to ``link``'s Session: drop the old Session's
        stream state, then one write of the turn's Session and of each
        unsent call: its body names the new Session and no files (they are
        resolved there again), and its re-copy is unused. The caller
        restarts the reader and sends again."""

        self.notes.cursor = None
        self.link_cursor = link.stream_cursor
        self._written_cursor = None
        self._cursor_reset = False
        for call in self.turn.calls:
            self.notes.steps.pop(call.step_id, None)
        calls = [
            call.model_copy(
                update={
                    "send_body": {
                        **{k: v for k, v in call.send_body.items() if k != "files"},
                        "session_id": link.session_id,
                    },
                    "files_recopied": False,
                }
            )
            if call.send_body is not None
            and call.receipt_at is None
            and call.result is None
            else call
            for call in self.turn.calls
        ]
        await self._write(
            {
                "session_id": link.session_id,
                "calls": calls,
                "updated_at": self.clock.now(),
            }
        )

    def reset_cursor(self) -> None:
        """``cursor_ahead`` (plan 2.5): read from the Session's start, and
        write the link's cursor down to the last id received."""

        self.notes.cursor = None
        self.link_cursor = None
        self._written_cursor = None
        self._cursor_reset = True

    async def end_deleting(self) -> None:
        """The room is being deleted (plan 2.6, 2.8): end the turn ``failed``
        ``interrupted`` with no frame and no ``left_open_at``; the room's
        owner deletes the turn. A failed write is logged."""

        try:
            await self.task.write(
                {
                    "status": "failed",
                    "reason": "interrupted",
                    "updated_at": self.clock.now(),
                }
            )
        except Exception as exc:
            logger.emit(
                E.CHAT_TURN_FAILED,
                turn_id=log_id(self.turn.turn_id),
                error_class=type(exc).__name__,
                stage="room_deleting",
            )
            return
        logger.emit(
            E.CHAT_TURN_ENDED_FRAMELESS,
            turn_id=log_id(self.turn.turn_id),
            cause="room_deleting",
        )

    def check_not_deleting(self) -> None:
        if self.turn.room_id in self.deps.deleting:
            raise RoomDeleting()

    async def mark_left_open(self) -> None:
        """Set ``left_open_at``, best effort: recovery then closes the turn
        instead of resuming it. A failed write is logged."""

        if self.turn.left_open_at is not None:
            return
        try:
            await self.task.write({"left_open_at": self.clock.now()})
        except Exception as exc:
            logger.emit(
                E.CHAT_TURN_FAILED,
                turn_id=log_id(self.turn.turn_id),
                error_class=type(exc).__name__,
                stage="left_open",
            )

    async def _terminate_steps(
        self,
        *,
        status: TerminalStatus,
        reason: str,
        cancellation_cause: CancellationCause | None,
    ) -> KernelRunResult:
        current = self.turn.loop_state
        if current is None:
            raise KernelConflict("the turn has no loop state")
        settlement = self.turn.settlement
        if current.status == "canceling" and not (
            status == "canceled"
            and (cancellation_cause or "user_requested") == current.cancellation_cause
        ):
            # A cancel got there first; its own cause settles the turn.
            self.task.begin_cancel()
            status = "canceled"
            reason = CANCEL_REASON
            cancellation_cause = current.cancellation_cause
        if current.status in TERMINAL_RUN_STATUSES:
            if current.status == "completed" or (
                settlement is not None and settlement.settled_written
            ):
                return KernelRunResult(_outcome_for_status(current.status), current)
            settled = current
        else:
            settled = await self._commit_terminal(
                current,
                status=status,
                reason=reason,
                cancellation_cause=cancellation_cause,
            )
        await self.settle_frames(settled)
        if settled.terminal_reason != SESSION_CLOSED:
            # The core cancelled a closed Session's Steps itself.
            await self.close_open_steps()
        return KernelRunResult(_outcome_for_status(settled.status), settled)

    async def _commit_terminal(
        self,
        run: OrchestratorRunState,
        *,
        status: TerminalStatus,
        reason: str,
        cancellation_cause: CancellationCause | None,
    ) -> OrchestratorRunState:
        if (stored := run.pending_termination) is not None and run.status != (
            "canceling"
        ):
            # A second decision does not override the first; a cancel still
            # wins over it, with its own cause.
            status = stored.status
            reason = stored.reason
            cancellation_cause = stored.cancellation_cause
        run, _ = await self._close_active_attempt(
            run,
            termination=PendingTermination(
                status=status, reason=reason, cancellation_cause=cancellation_cause
            ),
            disposition="aborted" if status == "canceled" else "error",
            error_summary=provider_unavailable_message(reason)
            or (
                "The response exceeded its safe public output limit."
                if reason == "public_text_oversized"
                else "The request could not be completed."
            ),
        )
        if not _terminal_closure_is_complete(run):
            raise KernelConflict("terminal Tool closure invariant is incomplete")
        sequence = (
            max((item.event_sequence for item in run.projection_outbox), default=0) + 1
        )
        request = TerminalStatusCommitRequest(
            expected_state_version=run.state_version,
            command_id=f"terminate:{status}:{run.run_id}:{run.state_version}",
            event_id=self.id_factory.new_id("event"),
            event_sequence=sequence,
            event_intent_id=self.id_factory.new_id("intent-event"),
            public_run_intent_id=self.id_factory.new_id("intent-run"),
            public_run_target=run.run_id,
            status=status,
            terminal_reason=reason,
            cancellation_cause=(
                (cancellation_cause or "user_requested")
                if status == "canceled"
                else None
            ),
            created_at=self.clock.now(),
        )
        committed = commit_terminal_status(run, request=request)
        if committed.outcome == "replayed":
            return run
        if committed.outcome != "accepted":
            raise KernelConflict("terminal status commit refused")
        await self._write(
            {
                "loop_state": committed.run,
                "status": "settling",
                "settlement": TurnSettlement(),
                "updated_at": self.clock.now(),
            }
        )
        # A later cancel note is ignored: the turn's end is decided.
        self.task.begin_cancel()
        return committed.run

    async def settle_frames(self, settled: OrchestratorRunState) -> None:
        """``run_settled`` and the terminal status, then the turn's terminal
        status and reason from the stored state, in one write."""

        await choices.settle_asks(self)
        await questions.close_all(
            self, expired=settled.terminal_reason == questions.EXPIRED_REASON
        )
        await self.deps.frames.settle(self.turn, settled)
        settlement = self.turn.settlement or TurnSettlement()
        turn = await self._write(
            {
                "settlement": settlement.model_copy(update={"settled_written": True}),
                "status": settled.status,
                "reason": settled.terminal_reason,
                "updated_at": self.clock.now(),
            }
        )
        fields: dict[str, Any] = {}
        if self.gate_decision is not None:
            fields["decision"] = self.gate_decision
        logger.emit(
            E.CHAT_TURN_ENDED,
            turn_id=log_id(turn.turn_id),
            status=turn.status,
            reason=turn.reason,
            **fields,
        )

    async def close_open_steps(self) -> None:
        """Cancel each started Step that has not ended, best effort.

        All the cancels share one 30-s deadline; a failure is logged and the
        next goes on. A Step whose send's answer is unknown is canceled too;
        a 404 counts as done.
        """

        turn = self.turn
        state = turn.loop_state
        if state is None or turn.session_id is None:
            return
        started = {
            entry.opaque_public_call_id
            for batch in state.tool_batches
            for entry in batch.entries
            if entry.opaque_public_call_id is not None
        }
        deadline = self.client_clock() + CANCEL_DEADLINE_SECONDS
        # A join shares its parent's Step: one cancel per Step.
        canceled: set[str] = set()
        for call in turn.calls:
            if call.call_id not in started or call.step_id in canceled:
                continue
            if not call.cancel_pending and (
                call.result is not None or call.step_state in ENDED_STATES
            ):
                continue
            canceled.add(call.step_id)
            try:
                await self.client.cancel_step(
                    turn.session_id, call.step_id, waits=self.task, deadline=deadline
                )
            except SessionGone:
                # The core cancelled the Session's Steps when it closed.
                await self.mark_link_closed()
                return
            except ClientApiError as exc:
                if exc.status == 404:
                    continue
                self._cancel_failed(call, exc)
            except Exception as exc:
                self._cancel_failed(call, exc)

    def _cancel_failed(self, call: TurnCall, exc: BaseException) -> None:
        logger.emit(
            E.CHAT_STEP_CANCEL_FAILED,
            turn_id=log_id(self.turn.turn_id),
            step_id=log_id(call.step_id),
            error_class=type(exc).__name__,
        )

    async def _finalize_canonical_answer(  # noqa: C901
        self,
        run: OrchestratorRunState,
        assistant: AssistantMessage,
        *,
        lifecycle: KernelLifecycle | None,
    ) -> KernelRunResult:
        """As the kernel's, with its ``_complete``, without parked
        interactions; the committed state is written with the turn
        ``settling``. The driver then runs the settlement list."""

        if assistant.tool_calls:
            raise KernelConflict("canonical finalization requires a no-tool answer")
        if run.proposed_final_message_id != assistant.message_id:
            raise KernelConflict("canonical finalization candidate does not correlate")
        internal_turn_id = run.active_internal_turn_id
        if internal_turn_id is None:
            raise KernelConflict("canonical finalization has no active Turn")
        if run.active_assistant_message_id != assistant.message_id:
            raise KernelConflict("canonical finalization has no active message")
        if choices.has_parked(run):
            # The model dropped the held questions (B5 4.5.3).
            run = await choices.drop_parked(self, run)
        if any(
            entry.state != "terminal"
            for batch in run.tool_batches
            for entry in batch.entries
        ):
            raise KernelConflict("canonical finalization retained an open Tool child")
        plan = _terminal_closure_plan(
            run,
            await self.deps.frames.turn_rows(self.turn),
            canonical_reader_available=True,
            public_secret_values=self.public_secret_values,
        )
        for batch_index in range(len(run.tool_batches)):
            run = await self._publish_checkpointed_tool_terminals(
                run,
                batch_index,
                lifecycle=lifecycle,
                internal_turn_id=_batch_internal_turn_id(run.tool_batches[batch_index]),
            )
        for batch_index in range(len(run.tool_batches)):
            batch = run.tool_batches[batch_index]
            if batch.results_flushed:
                continue
            transcript, flushed = _flush_batch(run.transcript, batch, self.clock.now())
            batches = list(run.tool_batches)
            batches[batch_index] = flushed
            run = await self._checkpoint(
                run,
                updates={"tool_batches": batches, "transcript": transcript},
                command_id=f"final-flush-batch:{batch.assistant_message_id}",
            )
        if not _terminal_closure_is_complete(run):
            raise KernelConflict("canonical final Tool closure is incomplete")
        active_plan = None
        for turn_plan in plan.turns:
            closure = _canonical_turn_closure(run, turn_plan.internal_turn_id)
            if closure != _TurnClosureFacts(
                message_id=turn_plan.message_id,
                public_tool_call_ids=turn_plan.public_tool_call_ids,
            ):
                raise KernelConflict("canonical final Turn inventory changed")
            if turn_plan.internal_turn_id == internal_turn_id:
                active_plan = turn_plan
                continue
            if turn_plan.emit_turn_end:
                await self._emit(
                    lifecycle,
                    "turn_completed",
                    run,
                    {
                        "public_event_id": (
                            f"public:{run.run_id}:{turn_plan.internal_turn_id}:"
                            "turn_end:completed"
                        ),
                        "internal_turn_id": turn_plan.internal_turn_id,
                        "message_id": turn_plan.message_id,
                        "tool_call_ids": list(turn_plan.public_tool_call_ids),
                        "status": "completed",
                    },
                )
        if active_plan is None or active_plan.message_id != assistant.message_id:
            raise KernelConflict("canonical final Turn is absent from closeout plan")
        await self._emit(
            lifecycle,
            "message_completed",
            run,
            {
                "public_event_id": (
                    f"public:{run.run_id}:{internal_turn_id}:"
                    f"{assistant.message_id}:message_end"
                ),
                "internal_turn_id": internal_turn_id,
                "message_id": assistant.message_id,
                "stop_reason": "stop",
                "disposition": "final",
                # The kernel's text, unstripped: the fold checks it against
                # the stored deltas.
                "text": _assistant_text(assistant),
            },
        )
        if active_plan.emit_turn_end:
            await self._emit(
                lifecycle,
                "turn_completed",
                run,
                {
                    "public_event_id": (
                        f"public:{run.run_id}:{internal_turn_id}:turn_end:completed"
                    ),
                    "internal_turn_id": internal_turn_id,
                    "message_id": assistant.message_id,
                    "tool_call_ids": list(active_plan.public_tool_call_ids),
                    "status": "completed",
                },
            )
        run = await self._checkpoint(
            run,
            updates={
                "active_internal_turn_id": None,
                "active_assistant_message_id": None,
                "active_attempt": None,
                "active_public_text": "",
                "greatest_public_text_offset": 0,
            },
            command_id=f"public-final-turn-end:{internal_turn_id}",
        )
        return await self._complete(run, assistant)

    async def _complete(
        self, run: OrchestratorRunState, assistant: AssistantMessage
    ) -> KernelRunResult:
        sequence = (
            max((item.event_sequence for item in run.projection_outbox), default=0) + 1
        )
        request = TerminalCommitRequest(
            expected_state_version=run.state_version,
            command_id=f"complete:{run.run_id}:{assistant.message_id}",
            event_id=self.id_factory.new_id("event"),
            event_sequence=sequence,
            event_intent_id=self.id_factory.new_id("intent-event"),
            final_message_intent_id=self.id_factory.new_id("intent-message"),
            public_run_intent_id=self.id_factory.new_id("intent-run"),
            final_message_target=run.conversation_id,
            public_run_target=run.run_id,
            created_at=self.clock.now(),
        )
        committed = commit_terminal_decision(
            run,
            facts=TerminalDecisionFacts(final_message_id=assistant.message_id),
            request=request,
        )
        if committed.outcome == "replayed":
            return KernelRunResult("final_answer", run)
        if committed.outcome != "accepted":
            # A fixed code: the gate's reason can hold an artifact ref.
            self.gate_decision = committed.evaluation.decision
            return await self._terminate(
                run, status="failed", reason="completion_gate_refused"
            )
        await self._write(
            {
                "loop_state": committed.run,
                "status": "settling",
                "settlement": TurnSettlement(final_message_id=assistant.message_id),
                "updated_at": self.clock.now(),
            }
        )
        self.task.begin_cancel()
        return KernelRunResult("final_answer", committed.run)

    # -- cancel --------------------------------------------------------------------

    async def mark_canceling(self, cause: CancelCause) -> bool:
        """Move the turn to ``canceling``, in one write, as the run store's
        ``request_cancellation`` moves a Run; returns whether it wrote.

        Only from a loop status a cancel may move (``MARKABLE_STATUSES``),
        never once the turn is ``settling`` or its cancel has begun.
        """

        _stop_if_cancelled()
        if self.task.cancel_handled:
            return False
        return await self.write_canceling(cause)

    async def write_canceling(self, cause: CancelCause) -> bool:
        """``mark_canceling``'s write, for recovery, which has already
        begun the cancel so that its reads wait normally."""

        turn = self.turn
        run = turn.loop_state
        if (
            run is None
            or turn.status == "settling"
            or run.status not in MARKABLE_STATUSES
        ):
            return False
        now = self.clock.now()
        await self._commit(
            run,
            updates={
                "status": "canceling",
                "cancellation_command_id": f"cancel:{run.run_id}",
                "cancellation_requested_at": now,
                "cancellation_cause": cause,
                "recovery_claim": RecoveryClaim(
                    kind="cancellation", next_attempt_at=now
                ),
            },
            command_id=f"cancel:{run.run_id}",
            status="canceling",
        )
        logger.emit(E.CHAT_TURN_CANCEL, turn_id=log_id(turn.turn_id), phase="canceling")
        return True

    async def cancel_finish(self) -> KernelRunResult:
        """End a ``canceling`` turn ``canceled`` with its stored cause."""

        _stop_if_cancelled()
        self.task.begin_cancel()
        run = self.turn.loop_state
        if run is None or run.status != "canceling":
            raise KernelConflict("the turn is not canceling")
        logger.emit(
            E.CHAT_TURN_CANCEL, turn_id=log_id(self.turn.turn_id), phase="finish"
        )
        return await self._terminate(
            run,
            status="canceled",
            reason=CANCEL_REASON,
            cancellation_cause=run.cancellation_cause,
        )

    # -- recovery ------------------------------------------------------------------

    async def repair(self) -> OrchestratorRunState:
        """Write the starts and owner waits the room log is missing; close nothing.

        From the turn's rows and the loop state: a missing ``turn_start``
        and ``message_start`` of the active attempt, the active message's
        text rebuilt from its ``message_update`` rows (``kernel.py``'s
        ``_recover_active_canonical_attempt``), and a missing
        ``tool_execution_started`` for a call entry with a public id, and the
        ``tool_execution_updated`` of a call's stored owner wait. Public
        ids are deterministic, so a start already written is a delivered
        duplicate, not a second row.
        """

        run = self.turn.loop_state
        if run is None:
            raise KernelConflict("the turn has no loop state")
        scan = _scan_rows(run, await self.deps.frames.turn_rows(self.turn))
        internal_turn_id = run.active_internal_turn_id
        if internal_turn_id is not None:
            if not scan.turn_started:
                await self._emit(
                    self.lifecycle,
                    "turn_started",
                    run,
                    {
                        "internal_turn_id": internal_turn_id,
                        "attempt": run.active_attempt or 1,
                    },
                )
            if scan.message_id is not None and not scan.message_started:
                await self._emit(
                    self.lifecycle,
                    "message_started",
                    run,
                    {
                        "internal_turn_id": internal_turn_id,
                        "message_id": scan.message_id,
                        "role": "assistant",
                    },
                )
            if scan.terminal is None and (
                run.active_public_text != scan.text
                or run.greatest_public_text_offset != len(scan.text)
            ):
                updates: dict[str, object] = {
                    "active_public_text": scan.text,
                    "greatest_public_text_offset": len(scan.text),
                }
                if scan.message_id is not None:
                    updates["active_assistant_message_id"] = scan.message_id
                run = await self._checkpoint(
                    run,
                    updates=updates,
                    command_id=(
                        f"public-repair-offset:{internal_turn_id}:{len(scan.text)}"
                    ),
                )
        await self._repair_tools(run, scan)
        return run

    async def _repair_tools(self, run: OrchestratorRunState, scan: _RowScan) -> None:
        calls = {call.call_id: call for call in self.turn.calls}
        for batch in run.tool_batches:
            for entry in batch.entries:
                public_id = entry.opaque_public_call_id
                if scan.lacks_update(entry):
                    # Only an owner's wait is stored before its frame.
                    await steps.write_owner_wait(self, run, entry)
                if public_id is None or public_id in scan.tool_starts:
                    continue
                call = calls.get(public_id)
                await self._emit(
                    self.lifecycle,
                    "tool_execution_started",
                    run,
                    {
                        "call_id": entry.call_id,
                        "public_call_id": public_id,
                        "internal_turn_id": _batch_internal_turn_id(batch),
                        "tool_name": entry.tool_name,
                        "agent_label": self._tool_label(run, entry.tool_name),
                        "arguments": call.arguments if call is not None else {},
                    },
                )

    def finalizing_recoverable(self) -> bool:
        """Whether a ``finalizing`` turn takes the completion rows: its
        active ids were cleared, or it has a finalization candidate."""

        run = self.turn.loop_state
        return run is not None and (
            run.active_internal_turn_id is None
            or _finalization_candidate(run) is not None
        )

    async def recover_finalizing(self) -> KernelRunResult:
        """Complete a ``finalizing`` turn as the kernel's recovery does (O5).

        With its active ids cleared (the ``public-final-turn-end``
        checkpoint), ``_complete`` with the finalization candidate, or end
        ``failed`` when there is none (``kernel.py``'s ``_run_normal``).
        Otherwise, after the repair: with the candidate's final
        ``message_end`` in the room log, adopt it (a missing ``turn_end``,
        the ``public-adopt-turn-end`` checkpoint) and complete; without it,
        ``_finalize_canonical_answer`` writes the ``message_end`` from the
        checkpointed message first.
        """

        run = self.turn.loop_state
        if run is None or run.status != "finalizing":
            raise KernelConflict("the turn is not finalizing")
        candidate = _finalization_candidate(run)
        if run.active_internal_turn_id is None:
            if candidate is None:
                return await self._terminate(
                    run, status="failed", reason="finalization candidate missing"
                )
            return await self._complete(run, candidate)
        if candidate is None:
            raise KernelConflict("canonical finalization candidate is missing")
        run = await self.repair()
        internal_turn_id = run.active_internal_turn_id
        assert internal_turn_id is not None
        scan = _scan_rows(run, await self.deps.frames.turn_rows(self.turn))
        terminal = scan.terminal
        if terminal is None or terminal.get("message_id") != candidate.message_id:
            return await self._finalize_canonical_answer(
                run, candidate, lifecycle=self.lifecycle
            )
        if terminal.get("disposition") != "final":
            raise KernelConflict("durable message_end is not the final answer")
        if not _terminal_closure_is_complete(run):
            raise KernelConflict("final message retained an incomplete Tool child")
        closure = _canonical_final_turn_closure(
            run, internal_turn_id, candidate.message_id
        )
        if closure is None:
            raise KernelConflict("final message has no complete Turn inventory")
        if not scan.turn_ended:
            await self._emit(
                self.lifecycle,
                "turn_completed",
                run,
                {
                    "public_event_id": (
                        f"public:{run.run_id}:{internal_turn_id}:turn_end:completed"
                    ),
                    "internal_turn_id": internal_turn_id,
                    "message_id": candidate.message_id,
                    "tool_call_ids": list(closure.public_tool_call_ids),
                    "status": "completed",
                },
            )
        run = await self._checkpoint(
            run,
            updates={
                "active_internal_turn_id": None,
                "active_assistant_message_id": None,
                "active_attempt": None,
                "active_public_text": "",
                "greatest_public_text_offset": 0,
            },
            command_id=f"public-adopt-turn-end:{internal_turn_id}:completed",
        )
        return await self._complete(run, candidate)

    # -- the resume ----------------------------------------------------------------

    async def resume_batch(self) -> KernelRunResult | None:
        """Resume a ``waiting`` turn's batch after a restart (plan 2.4).

        A port of the batch branch of ``kernel.py``'s ``_run_normal``:
        restore the catalog and the stream cursor, repair the room log,
        adopt the batch's commentary, run the batch from its stored calls,
        then write its ``turn_end`` and clear the active ids. Returns the
        turn's end, or ``None`` for the loop to go on.
        """

        turn = self.turn
        run = turn.loop_state
        if run is None or run.tool_catalog is None:
            raise KernelConflict("a waiting turn has no loop state or catalog")
        self.tool_catalog = ChatToolCatalog(
            run.tool_catalog, turn.turn_id, self.other_session_refs
        )
        # The repair first: the close handler may end the turn, and every
        # end needs the room log's starts (plan 2.4, "The entry").
        run = await self.repair()
        link = await self.deps.links.get(turn.room_id)
        if link is None or link.state != "open" or link.session_id != turn.session_id:
            # A closed or replaced Session: the close handler moves the turn
            # or ends it.
            ended = await self.session_gone()
            if ended is not None:
                return ended
            run = self.turn.loop_state or run
        else:
            self.link_cursor = link.stream_cursor
        unflushed = next(
            (
                batch
                for batch in run.tool_batches
                if not batch.results_flushed and not choices.parked(self, batch)
            ),
            None,
        )
        if unflushed is None:
            raise KernelConflict("a waiting turn has no open batch")
        assistant = next(
            (
                item
                for item in run.transcript
                if isinstance(item, AssistantMessage)
                and item.message_id == unflushed.assistant_message_id
            ),
            None,
        )
        if assistant is None:
            return await self._terminate(
                run, status="failed", reason="tool batch assistant missing"
            )
        run = await self._adopt_commentary(run, assistant)
        self.resumed_batch = True
        try:
            ended = await self._execute_tool_batch(
                run, assistant, self.task.cancel_signal, lifecycle=self.lifecycle
            )
        finally:
            self.resumed_batch = False
        if ended == "retry" or ended == "decide":
            return None
        if ended is not None:
            return ended
        run = await self._load(turn.turn_id)
        owner = _batch_internal_turn_id(unflushed)
        closure = _canonical_turn_closure(run, owner)
        if closure is None:
            return None
        await self._emit(
            self.lifecycle,
            "turn_completed",
            run,
            {
                "internal_turn_id": owner,
                "message_id": closure.message_id,
                "tool_call_ids": list(closure.public_tool_call_ids),
                "status": "completed",
            },
        )
        await self._checkpoint(
            run,
            updates={
                "active_internal_turn_id": None,
                "active_assistant_message_id": None,
                "active_attempt": None,
            },
            command_id=f"public-turn-end:{owner}",
        )
        return None

    async def _adopt_commentary(
        self, run: OrchestratorRunState, assistant: AssistantMessage
    ) -> OrchestratorRunState:
        """The resume half of ``_recover_active_canonical_attempt``: the
        batch's commentary ``message_end``, written from the checkpointed
        message when missing, and the active message cleared. It writes no
        ``turn_end``: the batch is unflushed, and its tool ends come first
        (``_end_batch``)."""

        internal_turn_id = run.active_internal_turn_id
        if internal_turn_id is None:
            return run
        scan = _scan_rows(run, await self.deps.frames.turn_rows(self.turn))
        text = _assistant_text(assistant)
        terminal = scan.terminal
        if terminal is not None and terminal.get("message_id") == assistant.message_id:
            if terminal.get("disposition") != "commentary" or terminal.get("text") != (
                text
            ):
                raise KernelConflict(
                    "durable commentary contradicts checkpointed Assistant"
                )
        else:
            if scan.message_id == assistant.message_id and scan.text not in {"", text}:
                raise KernelConflict(
                    "checkpointed Assistant contradicts assembled public deltas"
                )
            await self._emit(
                self.lifecycle,
                "message_completed",
                run,
                {
                    "public_event_id": (
                        f"public:{run.run_id}:{internal_turn_id}:"
                        f"{assistant.message_id}:message_end"
                    ),
                    "internal_turn_id": internal_turn_id,
                    "message_id": assistant.message_id,
                    "stop_reason": "tool_use",
                    "disposition": "commentary",
                    "text": text,
                },
            )
        if run.active_assistant_message_id is not None or run.active_public_text:
            run = await self._checkpoint(
                run,
                updates={
                    "active_assistant_message_id": None,
                    "active_public_text": "",
                    "greatest_public_text_offset": 0,
                },
                command_id=f"public-adopt-message-end:{assistant.message_id}",
            )
        return run

    # -- the stream ----------------------------------------------------------------

    def start_reader(self) -> StreamReader:
        cursor = (
            self.notes.cursor if self.notes.cursor is not None else self.link_cursor
        )
        reader = StreamReader(
            client=self.client,
            session_id=self.session_id,
            after=cursor,
            enqueue=self.task.enqueue,
            generation=self.notes.next_generation(),
            turn_id=self.turn.turn_id,
            sleep=self.sleep,
            clock=self.client_clock,
        )
        reader.start()
        return reader

    async def stop_reader(self, reader: StreamReader | None) -> None:
        await stop_reader(reader, self.turn.turn_id)

    async def write_cursor(self) -> None:
        """Store the last applied event id on the room's link, so the next
        turn does not replay the Session. A failure is logged, not fatal."""

        cursor = self.notes.cursor
        if cursor is None or cursor == self._written_cursor:
            return
        try:
            link = await self.deps.links.get(self.turn.room_id)
            if link is None or link.session_id != self.turn.session_id:
                return
            if (
                not self._cursor_reset
                and link.stream_cursor is not None
                and link.stream_cursor >= cursor
            ):
                self._written_cursor = cursor
                return
            written = await self.deps.links.replace(
                link.model_copy(
                    update={
                        "stream_cursor": cursor,
                        "state_version": link.state_version + 1,
                    }
                ),
                link.state_version,
            )
            if not written:
                raise RuntimeError("the link changed")
            self._written_cursor = cursor
            self._cursor_reset = False
        except Exception as exc:
            logger.emit(
                E.CHAT_STREAM_READER_FAILED,
                turn_id=log_id(self.turn.turn_id),
                stage="cursor_write",
                error_class=type(exc).__name__,
            )


def _stop_if_cancelled() -> None:
    """Re-raise a cancel of the running task (``aclose`` or a deletion):
    the model loop swallows ``CancelledError`` when the turn's signal is
    set, which must not turn a stop into the cancel finish."""

    current = asyncio.current_task()
    if current is not None and current.cancelling():
        raise asyncio.CancelledError


@dataclass
class _RowScan:
    """What the room log holds of the active attempt and the tool calls."""

    turn_started: bool = False
    message_id: str | None = None
    message_started: bool = False
    text: str = ""
    terminal: dict[str, object] | None = None
    turn_ended: bool = False
    tool_starts: set[str] = field(default_factory=set)
    # Each update frame's call and index, and the calls with an end frame.
    tool_updates: set[tuple[object, object]] = field(default_factory=set)
    tool_ends: set[object] = field(default_factory=set)

    def lacks_update(self, entry: ToolBatchEntry) -> bool:
        """Whether the entry's newest update frame was never written, and still
        can be: none follows a call's end frame."""

        update = (entry.opaque_public_call_id, entry.public_update_index)
        return (
            entry.public_update_index > 0
            and update not in self.tool_updates
            and entry.opaque_public_call_id not in self.tool_ends
        )


def _scan_rows(  # noqa: C901
    run: OrchestratorRunState, rows: list[dict[str, Any]]
) -> _RowScan:
    """The active attempt's rows, read as ``kernel.py``'s
    ``_recover_active_canonical_attempt`` reads them, and every tool start."""

    scan = _RowScan(message_id=run.active_assistant_message_id)
    internal_turn_id = run.active_internal_turn_id
    for row in sorted(rows, key=lambda item: int(item.get("room_seq") or 0)):
        data = row.get("payload_public")
        if not isinstance(data, dict):
            continue
        payload = data.get("payload")
        if not isinstance(payload, dict):
            continue
        kind = data.get("type")
        if kind == "tool_execution_start":
            call_id = payload.get("tool_call_id")
            if isinstance(call_id, str) and call_id:
                scan.tool_starts.add(call_id)
            continue
        if kind == "tool_execution_update":
            scan.tool_updates.add(
                (payload.get("tool_call_id"), payload.get("update_index"))
            )
            continue
        if kind == "tool_execution_end":
            scan.tool_ends.add(payload.get("tool_call_id"))
            continue
        if internal_turn_id is None or payload.get("internal_turn_id") != (
            internal_turn_id
        ):
            continue
        if kind == "turn_start":
            scan.turn_started = True
        elif kind == "message_start":
            candidate = payload.get("message_id")
            if not isinstance(candidate, str):
                continue
            if run.active_assistant_message_id is not None:
                if candidate == run.active_assistant_message_id:
                    scan.message_started = True
                continue
            if candidate != scan.message_id:
                scan.text = ""
                scan.terminal = None
            scan.message_id = candidate
            scan.message_started = True
        elif kind == "message_update" and payload.get("message_id") == scan.message_id:
            nested = payload.get("assistant_message_event")
            if not isinstance(nested, dict):
                continue
            delta = nested.get("delta")
            start = nested.get("start_offset")
            end = nested.get("end_offset")
            if (
                isinstance(delta, str)
                and start == len(scan.text)
                and end == len(scan.text) + len(delta)
            ):
                scan.text += delta
        elif kind == "message_end" and payload.get("message_id") == scan.message_id:
            terminal_text = str(payload.get("text") or "")
            if scan.text and terminal_text != scan.text:
                raise KernelConflict(
                    "durable message_end contradicts assembled public deltas"
                )
            scan.terminal = payload
            scan.text = terminal_text
        elif kind == "turn_end":
            scan.turn_ended = True
    return scan


__all__ = [
    "CANCEL_DEADLINE_SECONDS",
    "CANCEL_REASON",
    "MARKABLE_STATUSES",
    "SESSION_CLOSED",
    "ChatTurnHost",
    "HostWriteError",
    "TurnDeps",
    "TurnLeftOpen",
    "session_request_id",
]
