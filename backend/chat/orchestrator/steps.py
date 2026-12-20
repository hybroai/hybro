"""A model turn's batch of agent calls, sent as Steps of the room's Session.

The host's ``_execute_tool_batch``. The checks before sending keep the
kernel's rules (``execution/orchestrator/kernel.py``, ``_execute_tool_batch``)
for a turn without questions; each accepted call is then stored with its
whole send body, sent as a Step, and waited for in the turn's task until
every Step of the batch has ended. The result the model sees comes from the
ended Step (``step_tool_result``).
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Literal, cast

from jsonschema import Draft202012Validator

from chat.orchestrator import choices, questions, turns
from chat.orchestrator.catalog import MAX_CALL_FILES, accepts_text
from chat.orchestrator.client import (
    ClientApiError,
    FileNotFound,
    SessionGone,
    StepReceipt,
    StepRefused,
)
from chat.orchestrator.contracts.budget import BudgetExceeded
from chat.orchestrator.contracts.models import (
    AssistantMessage,
    OrchestratorProfile,
    OrchestratorRunState,
    TextPart,
    ToolCall,
    ToolCallBatch,
    ToolResult,
)
from chat.orchestrator.contracts.run_state import (
    _AGENT_CALL_DENIED_TEXT,
    _AGENT_CALL_REFUSED_TEXT,
    AGENT_CALL_DENIED,
    AGENT_CALL_REFUSED,
    SURFACE_AGENT_QUESTIONS_TOOL_NAME,
    KernelConflict,
    KernelRunResult,
    _canonical_turn_closure,
    _flush_batch,
    _merge_artifact_refs,
    _tool_error,
    _tool_schema_validation_message,
)
from chat.orchestrator.contracts.tools import validate_tool_result_correlation
from chat.orchestrator.contracts.transcript import strip_history_label
from chat.orchestrator.files import (
    FILE_NOT_FOUND,
    FileFailure,
    call_file_refs,
    resolve_files,
    step_text,
)
from chat.orchestrator.memory import artifact_ref
from chat.orchestrator.stream import (
    ENDED_STATES,
    FAILING_LIMIT_SECONDS,
    undecided_end,
)
from chat.orchestrator.task import TurnCanceled, TurnWriteConflict
from chat.orchestrator.turns import TurnCall, TurnQuestion
from common.observability import events as E
from common.observability import log_id
from common.utils.logger import get_logger
from models.session import SessionQuestionState, SessionStepEvent, SessionStepStatus

if TYPE_CHECKING:
    from chat.orchestrator.contracts.ports import CancellationSignal
    from chat.orchestrator.contracts.run_state import KernelLifecycle
    from chat.orchestrator.host import ChatTurnHost

logger = get_logger(__name__)

# At most this many Steps of a turn are open at once, per profile (D20),
# capped to the profile's call budget.
MAX_PARALLEL_CALLS = {"fast": 3, "ultimate": 4}
# A send or read while the turn waits (its clock stopped): old 5.10's bound.
WAITING_CALL_SECONDS = 600.0
# A Step with no stream event this long after its receipt is read once.
READ_AFTER = timedelta(seconds=60)
# The fixed text of a call that did not succeed, as the core gives it.
FIXED_TEXT = "Hybro could not complete the call to the agent."
# What the room shows of a call a check rule holds for the owner. The frontend
# matches this text (``frontend/src/lib/turn-lifecycle/owner-wait.ts``).
OWNER_WAIT_TEXT = "Waiting for the owner's decision."
# A Step that waits on someone with no question the orchestrator can read
# (B5 plan 4.3.3, Q8).
AGENT_QUESTION_UNSUPPORTED = "agent_question_unsupported"
# The codes this file names, apart from the core's ``agent_<status>`` codes.
STEP_RESULT_CODES = (
    "run_not_started",
    "step_canceled",
    "step_failed",
    "session_closed",
    "file_not_found",
    "file_too_large",
    "files_too_large",
    AGENT_QUESTION_UNSUPPORTED,
)
# An undecided read (I6) is read again after this long, doubling to the cap.
UNDECIDED_FIRST_SECONDS = 2.0
UNDECIDED_MAX_SECONDS = 30.0
# The empty read: read again this many times, this far apart, before the
# Step is canceled as unsupported.
EMPTY_READ_REPEATS = 3
EMPTY_READ_SECONDS = 2.0

StepView = SessionStepEvent | SessionStepStatus

# The core's reason for a Step whose Run never started
# (``session/projection.py`` ``RUN_NOT_STARTED``; a test holds them equal).
RUN_NOT_STARTED = "run_not_started"


def parallel_limit(profile: OrchestratorProfile) -> int:
    if profile.tool_execution == "sequential":
        return 1
    return max(
        1, min(MAX_PARALLEL_CALLS.get(profile.profile_id, 1), profile.max_agent_calls)
    )


def _failed(
    model_call_id: str,
    tool_name: str,
    status: Literal["failed", "canceled"],
    code: str,
) -> ToolResult:
    return ToolResult(
        call_id=model_call_id,
        tool_name=tool_name,
        status=status,
        content=[TextPart(text=FIXED_TEXT)],
        artifact_refs=[],
        error_code=code,
        error_message=FIXED_TEXT,
    )


def refused_tool_result(
    model_call_id: str, tool_name: str, code: str | None
) -> ToolResult:
    """A send the core refused (404 ``agent_not_found``, 409 ``agent_unavailable``)."""

    return _failed(model_call_id, tool_name, "failed", code or "step_failed")


def step_tool_result(model_call_id: str, tool_name: str, step: StepView) -> ToolResult:
    """The result the model sees for an ended Step (old 5.6 step 5, A4 D5).

    The fixed reasons win over ``error``: a ``canceled:<code>`` Step carries
    an error too. A ``failed`` Step's reason can be free text, so it is
    matched against the fixed reasons and never copied into a code.

    The completed row and the error row name the Step's returned files by
    ref, in order (B6 3.7); the fixed rows name none.
    """

    state = step.state
    reply = getattr(step, "reply", None)
    refs = [artifact_ref(file.file_id) for file in getattr(step, "reply_files", [])]
    if state == "completed":
        return ToolResult(
            call_id=model_call_id,
            tool_name=tool_name,
            status="completed",
            content=[TextPart(text=reply)] if reply else [],
            artifact_refs=refs,
        )
    if state == "denied":
        return _tool_error(
            ToolCall(call_id=model_call_id, tool_name=tool_name, arguments={}),
            AGENT_CALL_DENIED,
            _AGENT_CALL_DENIED_TEXT,
        )
    if state == "rejected":
        return _tool_error(
            ToolCall(call_id=model_call_id, tool_name=tool_name, arguments={}),
            AGENT_CALL_REFUSED,
            _AGENT_CALL_REFUSED_TEXT,
        )
    if state == "closed":
        return _failed(model_call_id, tool_name, "canceled", "session_closed")
    reason = step.reason
    if reason == RUN_NOT_STARTED:
        return _failed(model_call_id, tool_name, "failed", "run_not_started")
    if reason is not None and (reason == "canceled" or reason.startswith("canceled:")):
        return _failed(model_call_id, tool_name, "canceled", "step_canceled")
    error = getattr(step, "error", None)
    if error is not None:
        return ToolResult(
            call_id=model_call_id,
            tool_name=tool_name,
            status="failed",
            content=[TextPart(text=error.message)] if error.message else [],
            artifact_refs=refs,
            error_code=error.code,
            error_message=error.message,
            agent_error_code=error.agent_code,
            agent_error_message=error.agent_message,
        )
    return _failed(model_call_id, tool_name, "failed", "step_failed")


def _batch_index(run: OrchestratorRunState, assistant: AssistantMessage) -> int | None:
    return next(
        (
            index
            for index, batch in enumerate(run.tool_batches)
            if batch.assistant_message_id == assistant.message_id
            and not batch.results_flushed
        ),
        None,
    )


def _entry_index(run: OrchestratorRunState, batch_index: int, call_id: str) -> int:
    return next(
        index
        for index, entry in enumerate(run.tool_batches[batch_index].entries)
        if entry.call_id == call_id
    )


async def execute_tool_batch(
    host: ChatTurnHost,
    run: OrchestratorRunState,
    assistant: AssistantMessage,
    signal: CancellationSignal,
    *,
    lifecycle: KernelLifecycle | None = None,
) -> KernelRunResult | Literal["retry"] | None:
    """Run one batch. A cancel that ends one of its waits writes the calls
    whose end was already applied, then marks the turn ``canceling`` and
    returns ``cancellation_pending`` for the task's cancel finish.

    In a resumed batch, the Steps that ended while the turn had no task
    were never read: the cancel reads each open Step first, as recovery's
    cancel close does, so a completed one is not closed as canceled.
    """

    host.in_batch = True
    try:
        return await _execute(host, run, assistant, signal, lifecycle=lifecycle)
    except TurnCanceled:
        await _write_applied(host, assistant)
        host.in_batch = False
        cause = host.task.cancel_cause
        if host.resumed_batch and cause is not None:
            host.task.begin_cancel()
            await apply_open_steps(host)
            # ``mark_canceling`` refuses once the cancel has begun.
            await host.write_canceling(cause)
            current = host.turn.loop_state
            assert current is not None
            return KernelRunResult("cancellation_pending", current)
        # Outside the batch, the load marks the turn canceling.
        current = await host._load(host.turn.turn_id)
        return KernelRunResult("cancellation_pending", current)
    finally:
        host.in_batch = False


async def _write_applied(host: ChatTurnHost, assistant: AssistantMessage) -> None:
    """Write each call of the batch whose Step end a drain applied, so a
    cancel does not close a completed Step as canceled. Best effort, as
    ``_write_ended_for``: a lost or refused write is raised, another
    failure logged."""

    # host.py imports this module.
    from chat.orchestrator.host import HostWriteError

    batch_index = _batch_index(host.turn.loop_state, assistant)  # type: ignore[arg-type]
    if batch_index is None:
        return
    try:
        await _write_ended(host, set())
    except (TurnWriteConflict, HostWriteError):
        raise
    except Exception as exc:
        logger.emit(
            E.CHAT_TURN_FAILED,
            turn_id=log_id(host.turn.turn_id),
            error_class=type(exc).__name__,
            stage="write_ended",
        )


async def _execute(  # noqa: C901
    host: ChatTurnHost,
    run: OrchestratorRunState,
    assistant: AssistantMessage,
    signal: CancellationSignal,
    *,
    lifecycle: KernelLifecycle | None,
) -> KernelRunResult | Literal["retry"] | None:
    batch_index = _batch_index(run, assistant)
    if batch_index is None:
        run = await host._ensure_tool_batch(run, assistant)
        batch_index = _batch_index(run, assistant)
        assert batch_index is not None
    # The model position of the first rejected declaration: the calls the
    # model placed after it are skipped (K:1958-2002, 2128-2131).
    rejected_at: int | None = None
    position_of = {c.call_id: index for index, c in enumerate(assistant.tool_calls)}
    recoverable_declaration_failed = False
    accepted: list[ToolCall] = []
    # Calls stored before a restart (plan 2.4): already checked, reserved
    # and stored, so the resume runs them from their stored state.
    stored = {call.model_call_id for call in _batch_calls(host, assistant)}
    # The question tools first, as the kernel routes them (B5 4.5.6).
    ordered = [
        *(c for c in assistant.tool_calls if c.tool_name in choices.QUESTION_TOOLS),
        *(c for c in assistant.tool_calls if c.tool_name not in choices.QUESTION_TOOLS),
    ]
    for call in ordered:
        position = position_of[call.call_id]
        run = await host._load(run.run_id)
        entry_index = _entry_index(run, batch_index, call.call_id)
        entry = run.tool_batches[batch_index].entries[entry_index]
        if call.call_id in stored:
            if entry.state != "terminal" and host.call_of(call.call_id).join_of is None:
                accepted.append(call)
            continue
        if entry.state in _WAITS:
            # A resumed batch's surface or ``request_user_input`` entry (B5
            # 4.4, "Recovery"): it waits in the turn wait.
            continue
        if (
            entry.state == "terminal"
            and entry.acceptance is None
            and entry.buffered_terminal_result is not None
        ):
            code = entry.buffered_terminal_result.error_code
            if code == "invalid_tool_call":
                recoverable_declaration_failed = True
                # A refused surface skips no sibling (K:1977-1982).
                if entry.tool_name != SURFACE_AGENT_QUESTIONS_TOOL_NAME:
                    rejected_at = _first(rejected_at, position)
            elif code == "skipped_due_to_prior_rejection":
                rejected_at = _first(rejected_at, position)
            continue
        if (
            rejected_at is not None
            and position > rejected_at
            and entry.state == "pending"
        ):
            run = await host._set_entry(
                run,
                batch_index,
                entry_index,
                state="terminal",
                result=_tool_error(
                    call,
                    "skipped_due_to_prior_rejection",
                    "Skipped after an earlier declaration was rejected.",
                ),
                command=f"skip-tool:{call.call_id}",
            )
            continue
        if entry.state != "pending":
            # A started call is always stored.
            raise KernelConflict(f"unsupported recoverable tool state {entry.state}")
        if call.tool_name in choices.QUESTION_TOOLS:
            routed = await choices.route(
                host, run, batch_index, entry_index, call, assistant, lifecycle
            )
            if routed == "rejected":
                recoverable_declaration_failed = True
                # A refused ``request_user_input`` skips the batch's later
                # calls; a refused surface does not (K:2128-2131).
                if call.tool_name != SURFACE_AGENT_QUESTIONS_TOOL_NAME:
                    rejected_at = _first(rejected_at, position)
            continue
        try:
            resolved = host.tool_catalog.resolve(run, call.tool_name)
        except KeyError:
            run = await host._set_entry(
                run,
                batch_index,
                entry_index,
                state="terminal",
                result=_tool_error(
                    call,
                    "invalid_tool_call",
                    "Unknown tool. Choose a tool from the current catalog and retry.",
                ),
                command=f"invalid-tool:{call.call_id}",
            )
            rejected_at = _first(rejected_at, position)
            recoverable_declaration_failed = True
            continue
        errors = list(
            Draft202012Validator(resolved.definition.input_schema).iter_errors(
                cast(Any, call.arguments)
            )
        )
        if not errors and not strip_history_label(call.arguments["task"]).strip():
            # The task was only a history label copied from the transcript.
            run = await host._set_entry(
                run,
                batch_index,
                entry_index,
                state="terminal",
                result=_tool_error(
                    call,
                    "invalid_tool_call",
                    "task is empty after removing the history label",
                ),
                command=f"invalid-tool:{call.call_id}",
            )
            rejected_at = _first(rejected_at, position)
            recoverable_declaration_failed = True
            continue
        if errors:
            run = await host._set_entry(
                run,
                batch_index,
                entry_index,
                state="terminal",
                result=_tool_error(
                    call,
                    "invalid_tool_call",
                    _tool_schema_validation_message(errors[0]),
                ),
                command=f"invalid-tool:{call.call_id}",
            )
            rejected_at = _first(rejected_at, position)
            recoverable_declaration_failed = True
            continue
        if call_file_refs(call.arguments) and choices.join_target(run, call):
            # A reply to an agent's question carries text only (B5 4.5.2).
            run = await host._set_entry(
                run,
                batch_index,
                entry_index,
                state="terminal",
                result=_tool_error(call, "invalid_tool_call", choices.JOIN_FILES_TEXT),
                command=f"invalid-tool:{call.call_id}",
            )
            rejected_at = _first(rejected_at, position)
            recoverable_declaration_failed = True
            continue
        if len(call_file_refs(call.arguments)) > MAX_CALL_FILES:
            # The schema caps each ref field; JSON Schema cannot cap their sum.
            run = await host._set_entry(
                run,
                batch_index,
                entry_index,
                state="terminal",
                result=_tool_error(
                    call, "invalid_tool_call", "At most 10 files per call."
                ),
                command=f"invalid-tool:{call.call_id}",
            )
            rejected_at = _first(rejected_at, position)
            recoverable_declaration_failed = True
            continue
        try:
            host.budget_policy.before_tool_call(
                run.budget, run.profile, now=host.clock.now()
            )
        except BudgetExceeded as exc:
            if exc.reason != "tool_calls":
                return await host._terminate(
                    run, status="budget_exhausted", reason=exc.reason
                )
            if not entry.budget_reserved:
                run = await host._set_entry(
                    run,
                    batch_index,
                    entry_index,
                    state="terminal",
                    result=_tool_error(call, "tool_call_budget_exhausted", exc.reason),
                    command=f"tool-budget-exhausted:{call.call_id}",
                )
                continue
        if not entry.budget_reserved:
            run = await host._reserve_tool_budget(
                run,
                batch_index,
                entry_index,
                command=f"tool-budget-reserve:{assistant.message_id}:{call.call_id}",
            )
        target = choices.join_target(run, call)
        if target is not None:
            # A reply to the agent's held question (B5 4.5.2).
            routed = await choices.join(
                host, run, batch_index, entry_index, call, assistant, target, lifecycle
            )
            if routed == "rejected":
                recoverable_declaration_failed = True
            continue
        if run.consecutive_model_joins:
            await host._checkpoint(
                run,
                updates={"consecutive_model_joins": 0},
                command_id=f"join-reset-call:{call.call_id}",
            )
        accepted.append(call)

    if not accepted and stored and _closed_batch(_batch_calls(host, assistant)):
        # A resume after the batch's ends were stored, before the close
        # handler ran: the close ends the batch, as in ``_run_calls``.
        ended = await host.session_gone()
        if ended is not None:
            return ended
    new = [call for call in accepted if call.call_id not in stored]
    if new:
        run = await _store_calls(host, run, assistant, new)
    if accepted or _open_entries(host, batch_index):
        ended = await _run_calls(host, assistant, batch_index, lifecycle)
        if ended is not None:
            return ended
    return await _end_batch(
        host,
        assistant,
        batch_index,
        lifecycle,
        recoverable_declaration_failed=recoverable_declaration_failed,
    )


async def _store_calls(
    host: ChatTurnHost,
    run: OrchestratorRunState,
    assistant: AssistantMessage,
    accepted: list[ToolCall],
) -> OrchestratorRunState:
    """One checkpoint with every accepted call and its send body, without
    its files (``_send`` resolves them per Session); the turn waits from
    here (its clock stops)."""

    turn = host.turn
    targets = {target.tool_name: target for target in turn.tool_targets}
    assert run.tool_catalog is not None
    modes = {
        entry.definition.name: entry.input_modes for entry in run.tool_catalog.entries
    }
    remaining = (run.budget.deadline_at - host.clock.now()).total_seconds()
    time_limit = max(1, math.floor(remaining))
    calls = list(turn.calls)
    for call in accepted:
        index = len(calls)
        target = targets[call.tool_name]
        step_id = turns.step_id(turn.turn_id, index)
        body: dict[str, object] = {
            "session_id": turn.session_id,
            "agent_id": target.agent_id,
            "text": step_text(
                call.arguments["task"],
                turn.person_text,
                accepts_text(modes.get(call.tool_name, [])),
            ),
            "client_request_id": step_id,
            "time_limit_seconds": time_limit,
        }
        if target.skill_id is not None:
            body["skill_id"] = target.skill_id
        calls.append(
            TurnCall(
                call_id=turns.call_id(turn.turn_id, index),
                tool_name=call.tool_name,
                arguments=dict(call.arguments),
                step_id=step_id,
                agent_id=target.agent_id,
                skill_id=target.skill_id,
                send_body=body,
                model_call_id=call.call_id,
                assistant_message_id=assistant.message_id,
                file_refs=call_file_refs(call.arguments),
            )
        )
    return await host._commit(
        run,
        updates={},
        command_id=f"chat-store:{assistant.message_id}",
        turn_changes={"calls": calls},
        status="waiting",
    )


# Entry states a resumed batch waits on rather than routes again.
_WAITS = frozenset({"input_required", "auth_required", "waiting_external"})


def _open_entries(host: ChatTurnHost, batch_index: int) -> bool:
    run = host.turn.loop_state
    assert run is not None
    return any(
        entry.state != "terminal" for entry in run.tool_batches[batch_index].entries
    )


def _batch_calls(host: ChatTurnHost, assistant: AssistantMessage) -> list[TurnCall]:
    return [
        call
        for call in host.turn.calls
        if call.assistant_message_id == assistant.message_id
    ]


async def _run_calls(  # noqa: C901
    host: ChatTurnHost,
    assistant: AssistantMessage,
    batch_index: int,
    lifecycle: KernelLifecycle | None,
) -> KernelRunResult | Literal["decide"] | None:
    """Send the batch's calls as slots free and wait until every Step ended.

    The state comes from the stored calls, so a resume (plan 2.4) goes on
    where the turn stopped: a call with a result is not sent, one with a
    receipt is open (it counts against the limit) and read once by id, and
    the rest are queued (a send is idempotent by step id).

    Returns the turn's end when the stream fails, else ``None``.
    """

    notes = host.notes
    calls = _batch_calls(host, assistant)
    queue = [
        call.call_id
        for call in calls
        if call.result is None and call.receipt_at is None and call.join_of is None
    ]
    # Every Step of the turn still open, in any batch (B5 4.4, "Watch").
    open_calls = {
        call.call_id
        for call in host.turn.calls
        if call.result is None and call.receipt_at is not None
    }
    seeded = [
        call.call_id
        for call in host.turn.calls
        if call.call_id in open_calls
        and (host.resumed_batch or call.assistant_message_id == assistant.message_id)
    ]
    notes.watch.update(call.step_id for call in calls)
    notes.watch.update(host.call(call_id).step_id for call_id in open_calls)
    limit = parallel_limit((await host._load(host.turn.turn_id)).profile)
    read_once: set[str] = set()
    reads = _Reads()
    pass_ons = host.pass_ons
    reader = host.start_reader()

    async def restart_reader() -> None:
        nonlocal reader
        await host.stop_reader(reader)
        reader = None
        reader = host.start_reader()

    async def session_gone() -> KernelRunResult | None:
        """The close handler; after a switch, every call with no receipt and
        no result is sent again in the new Session (a refused call has a
        result)."""

        nonlocal queue, seeded
        ended = await host.session_gone()
        if ended is not None:
            return ended
        queue = [
            call.call_id
            for call in _batch_calls(host, assistant)
            if call.result is None and call.receipt_at is None
        ]
        open_calls.clear()
        seeded = []
        await restart_reader()
        return None

    try:
        while True:
            # Cleared before the notes are read: a note applied during any
            # await below (a send, a read, a checkpoint) sets it again, so
            # the wait at the end returns at once.
            notes.changed.clear()
            host.task.drain()
            if (
                notes.failed is not None
                and notes.failed.reason == "session_closed"
                and not host.has_receipt()
            ):
                # No Step was accepted: an end the old Session reported is
                # its close's, dropped by the switch, never a result.
                ended = await session_gone()
                if ended is not None:
                    return ended
                continue
            # Ended calls are written before any later send, and before a
            # stream failure ends the turn: neither may close a completed
            # call as open.
            await apply_answers(host)
            await _write_ended(host, open_calls)
            if host.question_end is not None:
                return await _question_end(host)
            if await choices.apply_decisions(host):
                await questions.show_next(host)
                if host.question_end is not None:
                    return await _question_end(host)
            failed = notes.failed
            if failed is not None and failed.reason == "session_closed":
                ended = await session_gone()
                if ended is not None:
                    return ended
                continue
            if failed is not None and failed.reason != "cursor_ahead":
                run = await host._load(host.turn.turn_id)
                return await host._terminate(run, status="failed", reason=failed.reason)
            try:
                if failed is not None and failed.reason == "cursor_ahead":
                    # The core no longer holds the cursor: read each open
                    # Step once, then the stream from its start.
                    await host.stop_reader(reader)
                    reader = None
                    for call_id in sorted(open_calls):
                        if await _read_open(host, host.call(call_id), reads):
                            open_calls.discard(call_id)
                    host.reset_cursor()
                    reader = host.start_reader()
                    continue
                while seeded:
                    call_id = seeded.pop(0)
                    read_once.add(call_id)
                    if await _read_open(host, host.call(call_id), reads):
                        open_calls.discard(call_id)
                await choices.send_replies(host, open_calls)
                # A ``request_user_input`` card queues with no read (4.11).
                await questions.show_next(host)
                await choices.send_pass_ons(host, pass_ons)
                _mark_questioned(host)
                reason = await _read_marked(host, reads)
                if reason is not None:
                    run = await host._load(host.turn.turn_id)
                    return await host._terminate(run, status="failed", reason=reason)
                while queue and _busy(host, open_calls) < limit:
                    call = host.call(queue.pop(0))
                    if await _send(host, call, assistant, batch_index, lifecycle):
                        open_calls.add(call.call_id)
                await _write_ended(host, open_calls)
                if host.question_end is not None:
                    return await _question_end(host)
                if choices.should_decide(host, notes.due | reads.pending()):
                    # Only the model's decision remains (B5 4.4, "Decide"):
                    # checked first.
                    await choices.decide(host, lifecycle)
                    return "decide"
                calls = _batch_calls(host, assistant)
                if not _open_entries(host, batch_index) and not (
                    # The model runs only when no input is visible (4.4).
                    choices.visible_input(host)
                ):
                    if _closed_batch(calls):
                        ended = await session_gone()
                        if ended is not None:
                            return ended
                    return None
                timeout = await _read_due(host, read_once, reads)
                timeout = _earliest(timeout, reads.wait(host.client_clock()))
                timeout = _earliest(timeout, pass_ons.wait(host.client_clock()))
                timeout = _earliest(timeout, await choices.expire_asks(host))
            except ClientApiError as error:
                gone = isinstance(error, SessionGone)
                if not gone or host.has_receipt():
                    # An end applied, or still queued, while the send or the
                    # read waited is written before the turn ends.
                    await _write_ended_for(host, open_calls, error)
                if not gone:
                    raise
                ended = await session_gone()
                if ended is not None:
                    return ended
                continue
            if timeout == 0.0:
                continue
            await host.task.wait(_wake(notes.changed, timeout, host.sleep))
    finally:
        await host.stop_reader(reader)


async def apply_answers(host: ChatTurnHost) -> None:
    """Apply the port's answer notes, in order, then show the next card."""

    if await questions.settle_answers(host):
        await questions.show_next(host)


async def _question_end(host: ChatTurnHost) -> KernelRunResult:
    """End the turn a card's Step ended (4.9): the owner canceled a shown
    question (canceled), or it expired (failed)."""

    # host.py imports this module.
    from chat.orchestrator.task import CANCEL_REASON

    run = await host._load(host.turn.turn_id)
    if host.question_end == "expired":
        return await host._terminate(
            run, status="failed", reason=questions.EXPIRED_REASON
        )
    return await host._terminate(
        run,
        status="canceled",
        reason=CANCEL_REASON,
        cancellation_cause="user_requested",
    )


def _closed_batch(calls: list[TurnCall]) -> bool:
    """Whether every call of the batch ended and the close ended one: the
    core gives a Step ``closed`` only when its Session's close ended it,
    and sends the Step states before ``session_closed``, so the close ends
    the batch, as that note would."""

    return all(call.result is not None for call in calls) and any(
        call.step_state == "closed" for call in calls
    )


async def _write_ended(host: ChatTurnHost, open_calls: set[str]) -> None:
    """Write each call of the batch whose Step the stream reported ended,
    after applying every note still queued.

    A ``closed`` end of a call with no receipt is not written: whether the
    close fails the turn or moves it to Session ``n + 1`` depends on the
    stored receipts, and the call's resend is refused once the Session has
    closed, which goes to the close handler. Any other end is the Step's
    result and is written."""

    host.task.drain()
    for call in list(host.turn.calls):
        call = host.call(call.call_id)
        if call.result is not None:
            open_calls.discard(call.call_id)
            continue
        ended = host.notes.ended(call.step_id)
        if ended is None or (ended.state == "closed" and call.receipt_at is None):
            continue
        await _end_call(host, call, ended)
        open_calls.discard(call.call_id)


async def _write_ended_for(
    host: ChatTurnHost, open_calls: set[str], error: ClientApiError
) -> None:
    """``_write_ended`` before ``error`` ends the turn.

    A failed write is logged and ``error`` still ends the turn, so the end
    and its log name the Client API error. A lost write (the turn has
    another writer) or a refused one (which leaves the turn open, O10) is
    raised after a log that names ``error``.
    """

    # host.py imports this module.
    from chat.orchestrator.host import HostWriteError

    try:
        await _write_ended(host, open_calls)
    except (TurnWriteConflict, HostWriteError):
        fields: dict[str, Any] = {}
        if error.code is not None:
            fields["code"] = log_id(error.code)
        logger.emit(
            E.CHAT_TURN_FAILED,
            turn_id=log_id(host.turn.turn_id),
            error_class=type(error).__name__,
            stage="write_ended",
            **fields,
        )
        raise
    except Exception as exc:
        logger.emit(
            E.CHAT_TURN_FAILED,
            turn_id=log_id(host.turn.turn_id),
            error_class=type(exc).__name__,
            stage="write_ended",
        )


async def _wake(
    changed: asyncio.Event,
    timeout: float | None,
    sleep: Callable[[float], Awaitable[None]],
) -> None:
    """Return when ``changed`` is set or after ``timeout`` seconds."""

    waiter = asyncio.ensure_future(changed.wait())
    waits: set[asyncio.Future[Any]] = {waiter}
    timer = None if timeout is None else asyncio.ensure_future(sleep(timeout))
    if timer is not None:
        waits.add(timer)
    try:
        await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for future in waits:
            future.cancel()
        await asyncio.wait(waits)


async def _read_due(
    host: ChatTurnHost, read_once: set[str], reads: _Reads
) -> float | None:
    """Read each Step due for its 60-s read; return the wait to the next one.

    Returns 0 when a read ended a call, or marked its Step for a read again,
    so the loop runs again at once. A Step that waits is reconciled as a
    marked read is (B5 plan 4.3.2).
    """

    now = host.clock.now()
    next_due: float | None = None
    for call in _current_calls(host):
        if (
            call.result is not None
            or call.receipt_at is None
            or call.call_id in read_once
            or call.step_id in host.notes.steps
        ):
            continue
        due = call.receipt_at + READ_AFTER
        if due > now:
            wait = (due - now).total_seconds()
            next_due = wait if next_due is None else min(next_due, wait)
            continue
        read_once.add(call.call_id)
        logger.emit(
            E.CHAT_STEP_READ_BY_ID,
            turn_id=log_id(host.turn.turn_id),
            step_id=log_id(call.step_id),
        )
        status = await host.client.read_step(
            host.session_id,
            call.step_id,
            waits=host.task,
            deadline=host.client_clock() + WAITING_CALL_SECONDS,
        )
        if status.state in ENDED_STATES and not undecided_end(status):
            await _end_call(host, call, status)
            return 0.0
        if status.state in questions.WAITING_STATES or undecided_end(status):
            # Reconciled by the marked reads, at once.
            host.notes.due.add(call.step_id)
            return 0.0
    return next_due


async def _read_open(host: ChatTurnHost, call: TurnCall, reads: _Reads) -> bool:
    """Read a call's Step once by id; write its end if it ended, else
    reconcile its questions. Returns whether it ended."""

    if call.result is not None:
        return True
    logger.emit(
        E.CHAT_STEP_READ_BY_ID,
        turn_id=log_id(host.turn.turn_id),
        step_id=log_id(call.step_id),
    )
    status = await host.client.read_step(
        host.session_id,
        call.step_id,
        waits=host.task,
        deadline=host.client_clock() + WAITING_CALL_SECONDS,
    )
    if status.state not in ENDED_STATES or undecided_end(status):
        if (
            status.state in questions.WAITING_STATES
            or undecided_end(status)
            or call.step_id in host.notes.questioned
            or _entry_of(host, call)[3].owner_wait
        ):
            # Reconciled by the marked reads of the loop's next pass.
            host.notes.due.add(call.step_id)
        return False
    await _end_call(host, call, status)
    return True


# -- questions (B5 plan 4.3) ---------------------------------------------------------


class _Reads:
    """The timed Step reads of a wait: an undecided read's backoff (I6) and
    the empty read's repeats (Q8), each a deadline on the wait's timer."""

    def __init__(self) -> None:
        # step id -> (first undecided read, current delay, next read)
        self.undecided: dict[str, tuple[float, float, float]] = {}
        # step id -> (empty reads so far, next read)
        self.empty: dict[str, tuple[int, float]] = {}

    def wait(self, now: float) -> float | None:
        times = [at for _, _, at in self.undecided.values()]
        times += [at for _, at in self.empty.values()]
        return None if not times else max(0.0, min(times) - now)

    def timed(self, now: float) -> set[str]:
        due = {step for step, (_, _, at) in self.undecided.items() if at <= now}
        due |= {step for step, (_, at) in self.empty.items() if at <= now}
        return due

    def undecided_read(self, step_id: str, now: float) -> float:
        """Schedule the next read; return how long the Step stayed undecided."""

        since, delay, _ = self.undecided.get(step_id, (now, 0.0, now))
        delay = (
            UNDECIDED_FIRST_SECONDS
            if delay == 0.0
            else min(delay * 2, UNDECIDED_MAX_SECONDS)
        )
        self.undecided[step_id] = (since, delay, now + delay)
        return now - since

    def empty_read(self, step_id: str, now: float) -> int:
        count = self.empty.get(step_id, (0, now))[0] + 1
        self.empty[step_id] = (count, now + EMPTY_READ_SECONDS)
        return count

    def pending(self) -> set[str]:
        """The Steps with a timed read still to come."""

        return set(self.undecided) | set(self.empty)

    def forget(self, step_id: str, *, empty: bool = True) -> None:
        self.undecided.pop(step_id, None)
        if empty:
            self.empty.pop(step_id, None)


def _earliest(first: float | None, second: float | None) -> float | None:
    if first is None:
        return second
    if second is None:
        return first
    return min(first, second)


def _batch_of(run: OrchestratorRunState, call: TurnCall) -> int:
    """The batch of a call's assistant message: a call with no result is
    in a batch not flushed; else the last one of that message."""

    found = [
        index
        for index, batch in enumerate(run.tool_batches)
        if batch.assistant_message_id == call.assistant_message_id
    ]
    open_ = [index for index in found if not run.tool_batches[index].results_flushed]
    return (open_ or found)[-1]


def _entry_of(host: ChatTurnHost, call: TurnCall):
    run = host.turn.loop_state
    assert run is not None and call.model_call_id is not None
    batch_index = _batch_of(run, call)
    entry_index = _entry_index(run, batch_index, call.model_call_id)
    return (
        run,
        batch_index,
        entry_index,
        run.tool_batches[batch_index].entries[entry_index],
    )


def _busy(host: ChatTurnHost, open_calls: set[str]) -> int:
    """The open Steps that hold a slot: a Step whose question is held for
    the model releases its slot while held (Q6). A join shares its parent's
    Step, which its newest open call stands for."""

    steps = {host.call(call_id).step_id for call_id in open_calls}
    return sum(
        1
        for call in _current_calls(host)
        if call.step_id in steps
        and _entry_of(host, call)[3].state not in questions.PARKED_STATES
    )


def _open_calls(host: ChatTurnHost) -> list[TurnCall]:
    """The turn's calls with no result, of every batch not flushed."""

    return [call for call in host.turn.calls if call.result is None]


def _current_calls(host: ChatTurnHost) -> list[TurnCall]:
    """Each open Step's current call: its newest call with no result (the
    parent, or the newest join, B5 plan 4.3.3)."""

    current: dict[str, TurnCall] = {}
    for call in _open_calls(host):
        current[call.step_id] = call
    return list(current.values())


def _mark_questioned(host: ChatTurnHost) -> None:
    host.notes.questioned = {
        call.step_id
        for call in _open_calls(host)
        if (entry := _entry_of(host, call)[3]).state in questions.QUESTION_STATES
        or entry.owner_wait
    } | {card.step_id for card in questions.open_cards(host) if card.step_id}


async def _read_marked(host: ChatTurnHost, reads: _Reads) -> str | None:
    """Read each Step due for a read once, and reconcile it.

    Returns the reason the turn ends with when a Step stayed undecided past
    the stream's failure bound, else ``None``.
    """

    due = host.notes.take_due() | reads.timed(host.client_clock())
    for call in _current_calls(host):
        if call.step_id not in due:
            continue
        if call.result is not None or host.notes.ended(call.step_id) is not None:
            reads.forget(call.step_id)
            continue
        status = await host.client.read_step(
            host.session_id,
            call.step_id,
            waits=host.task,
            deadline=host.client_clock() + WAITING_CALL_SECONDS,
        )
        reason = await _reconcile(host, host.call(call.call_id), status, reads)
        if reason is not None:
            return reason
        _mark_questioned(host)
    return None


async def _reconcile(
    host: ChatTurnHost,
    call: TurnCall,
    status: SessionStepStatus,
    reads: _Reads,
) -> str | None:
    """Apply one read of a call's Step (B5 plan 4.3.3, the entry table)."""

    now = host.client_clock()
    if status.state in ENDED_STATES and not undecided_end(status):
        reads.forget(call.step_id)
        await _end_call(host, call, status)
        return None
    await _show_owner_wait(host, call, status.state == "waiting_on_owner")
    if status.state == "waiting_on_owner":
        # Nothing to read until the owner decides; the stream reports that.
        reads.forget(call.step_id)
        return None
    undecided = status.state in ENDED_STATES or not await _reconcile_cards(
        host, call, status
    )
    run, batch_index, entry_index, entry = _entry_of(host, call)
    change = (
        questions.EntryChange("undecided")
        if undecided
        else questions.entry_change(entry, status, questions.carded(host, call.step_id))
    )
    if change.action == "undecided":
        # The empty read counts only reads that all show it.
        reads.empty.pop(call.step_id, None)
        if reads.undecided_read(call.step_id, now) >= FAILING_LIMIT_SECONDS:
            return "client_api_unavailable"
        return None
    if change.action == "empty":
        reads.forget(call.step_id, empty=False)
        if reads.empty_read(call.step_id, now) > EMPTY_READ_REPEATS:
            reads.forget(call.step_id)
            await _unsupported(host, call)
        return None
    reads.forget(call.step_id)
    if change.action == "card":
        assert change.question is not None
        await questions.queue_card(
            host,
            step_id=call.step_id,
            call_id=call.call_id,
            message_id=call.assistant_message_id,
            question=change.question,
        )
    elif change.action == "take":
        assert change.question is not None
        # A published question's Step asked again: its surface ends in the
        # park's checkpoint, as the kernel's one update does (K:754-800).
        batches = choices.surface_ends(
            run.tool_batches, call.step_id, choices.follow_up_result
        )
        entries = list(batches[batch_index].entries)
        entries[entry_index] = entries[entry_index].model_copy(
            update=questions.parked_update(call.step_id, change.question)
        )
        batches[batch_index] = batches[batch_index].model_copy(
            update={"entries": entries}
        )
        await host._commit(
            run,
            updates={"tool_batches": batches},
            command_id=(
                f"chat-question:{call.call_id}:{change.question.question_id}:"
                f"{change.question.round}"
            ),
        )
        logger.emit(
            E.CHAT_STEP_QUESTION_HELD,
            turn_id=log_id(host.turn.turn_id),
            step_id=log_id(call.step_id),
            question_id=log_id(change.question.question_id),
        )
    elif change.action == "external":
        await _write_entry(
            host,
            run,
            batch_index,
            entry_index,
            {"state": "waiting_external"},
            command=(
                f"chat-question-external:{call.call_id}:{entry.interaction_id}:"
                f"{entry.client_question_round or 0}"
            ),
        )
    await questions.show_next(host)
    return None


async def _show_owner_wait(host: ChatTurnHost, call: TurnCall, waits: bool) -> None:
    """Write the call's ``suspended`` frame when its Step waits for the owner,
    and its ``running`` frame when it no longer does, once each."""

    run, batch_index, entry_index, entry = _entry_of(host, call)
    if entry.owner_wait == waits:
        return
    reported = host.notes.steps.get(call.step_id)
    if waits and reported is not None and reported.state != "waiting_on_owner":
        # The owner decided while the read was under way.
        return
    update_index = entry.public_update_index + 1
    run = await _write_entry(
        host,
        run,
        batch_index,
        entry_index,
        {"owner_wait": waits, "public_update_index": update_index},
        command=f"chat-owner-wait:{call.call_id}:{update_index}",
    )
    await host._emit(
        host.lifecycle,
        "tool_execution_updated",
        run,
        choices.update_payload(
            host,
            run,
            entry,
            update_index,
            status="suspended" if waits else "running",
            text=OWNER_WAIT_TEXT if waits else "",
        ),
    )


async def _reconcile_cards(
    host: ChatTurnHost, call: TurnCall, status: SessionStepStatus
) -> bool:
    """The card table of plan 4.3.3, run before the entry table. Returns
    ``False`` when a card's read is undecided (I6)."""

    decided = True
    for card in questions.open_cards(host, call.step_id):
        action = questions.card_change(card, status)
        if action is None:
            decided = False
            continue
        if host.task.card(card.interaction_id, card.round).inflight:
            # I5: the port's answer in flight closes the card; its note
            # leaves the Step due again, and until then the read decides
            # nothing (the entry must not move past a card still shown).
            decided = False
            continue
        current = questions.card_state(card, status.question_states)
        shown = None if current == "later" else current
        if card.status == "passing_on":
            if not await _pass_on_read(host, card, status, action, shown):
                decided = False
            continue
        if (
            action == "canceled"
            and card.kind == "rule_ask"
            and shown is not None
            and shown.status == "canceled"
        ):
            # An Inbox cancel (Reject, Q12) or another side's: the end decides.
            continue
        await questions.close_card(host, card, action, shown, cause="read")
    return decided


async def _pass_on_read(
    host: ChatTurnHost,
    card: TurnQuestion,
    status: SessionStepStatus,
    action: questions.CardAction,
    current: SessionQuestionState | None,
) -> bool:
    """A ``passing_on`` card's read (4.5.1): published, it is queued with
    its question's requests; still ``held``, the pass-on is sent again or
    has failed; otherwise the card table decides. Returns ``False`` when
    the read is undecided: published, but its question's items are not
    listed yet (I6)."""

    if current is not None and current.status in ("held", "passing_on"):
        if choices.pass_on_read(host, host.pass_ons, card, status) == "failed":
            await choices.surface_failed(host, card)
        return True
    if action == "queue":
        filled = questions.published_requests(host, card, status)
        if filled is None:
            return False
        await questions.close_card(host, filled, "queue", current, cause="read")
        return True
    if action != "keep":
        # Never published (the core refused it, or the call moved on): the
        # surface entry fails at once (K:1581-1597).
        await choices.surface_failed(host, card)
    return True


def _first(at: int | None, position: int) -> int:
    return position if at is None else min(at, position)


async def _write_entry(
    host: ChatTurnHost,
    run: OrchestratorRunState,
    batch_index: int,
    entry_index: int,
    update: dict[str, object],
    *,
    command: str,
) -> OrchestratorRunState:
    batches = list(run.tool_batches)
    entries = list(batches[batch_index].entries)
    entries[entry_index] = entries[entry_index].model_copy(update=update)
    batches[batch_index] = batches[batch_index].model_copy(update={"entries": entries})
    return await host._commit(
        run, updates={"tool_batches": batches}, command_id=command
    )


async def _unsupported(host: ChatTurnHost, call: TurnCall) -> None:
    """Cancel a Step that waits with no question the orchestrator can read,
    and fail its call (Q8). A cancel that fails is tried again at the
    turn's end (``cancel_pending``)."""

    assert call.model_call_id is not None
    logger.emit(
        E.CHAT_STEP_QUESTION_UNSUPPORTED,
        turn_id=log_id(host.turn.turn_id),
        step_id=log_id(call.step_id),
    )
    canceled = True
    try:
        await host.client.cancel_step(
            host.session_id,
            call.step_id,
            waits=host.task,
            deadline=host.client_clock() + WAITING_CALL_SECONDS,
        )
    except SessionGone:
        raise
    except ClientApiError as exc:
        if exc.status != 404:
            canceled = False
            host._cancel_failed(call, exc)
    await _end_result(
        host,
        call,
        _failed(
            call.model_call_id, call.tool_name, "failed", AGENT_QUESTION_UNSUPPORTED
        ),
        "canceled",
        cancel_pending=not canceled,
    )


async def _send(
    host: ChatTurnHost,
    call: TurnCall,
    assistant: AssistantMessage,
    batch_index: int,
    lifecycle: KernelLifecycle | None,
) -> bool:
    """Start one call: its checkpoint, its start frame, its send.

    Returns whether its Step is open after the receipt.
    """

    assert call.model_call_id is not None and call.send_body is not None
    run = await host._load(host.turn.turn_id)
    entry_index = _entry_index(run, batch_index, call.model_call_id)
    run = await host._set_entry(
        run,
        batch_index,
        entry_index,
        state="accepted",
        public_id=call.call_id,
        command=f"chat-accept:{call.call_id}",
    )
    await host._emit(
        lifecycle,
        "tool_execution_started",
        run,
        {
            "call_id": call.model_call_id,
            "public_call_id": call.call_id,
            "internal_turn_id": run.active_internal_turn_id or assistant.message_id,
            "tool_name": call.tool_name,
            "agent_label": host._tool_label(run, call.tool_name),
            "arguments": call.arguments,
        },
    )
    host.wrote = True
    receipt = await _send_with_files(host, call)
    if receipt is None:
        return False
    run = await host._load(host.turn.turn_id)
    await host._commit(
        run,
        updates={},
        command_id=f"chat-receipt:{call.call_id}",
        turn_changes={
            "calls": host.calls_with(
                call.call_id, receipt_at=host.clock.now(), step_state=receipt.state
            )
        },
    )
    if receipt.state in ENDED_STATES:
        # The receipt carries no result: read the Step at once.
        status = await host.client.read_step(
            host.session_id,
            call.step_id,
            waits=host.task,
            deadline=host.client_clock() + WAITING_CALL_SECONDS,
        )
        if status.state in ENDED_STATES and not undecided_end(status):
            await _end_call(host, host.call(call.call_id), status)
            return False
        if undecided_end(status):
            # Read again by the marked reads (4.6), in this wait.
            host.notes.due.add(call.step_id)
            host.notes.changed.set()
    return True


async def _send_with_files(host: ChatTurnHost, call: TurnCall) -> StepReceipt | None:
    """Resolve the call's files in the turn's Session when its body has
    none, then send. A send refused ``file_not_found`` (a copy was swept;
    the core recorded nothing) copies the call's attachments again, once.
    ``None`` when the call ended without a Step."""

    assert call.send_body is not None
    if call.file_refs and "files" not in call.send_body:
        resolved = await _resolve(host, call, "chat-files")
        if isinstance(resolved, FileFailure):
            return await _end_file_failure(host, call, resolved)
        call = resolved
    try:
        return await _send_body(host, call)
    except FileNotFound:
        if call.files_recopied or not _has_attachment(host, call):
            return await _end_file_failure(host, call, FILE_NOT_FOUND)
    except StepRefused as exc:
        return await _end_refused(host, call, exc)
    resolved = await _resolve(host, call, "chat-recopy")
    if isinstance(resolved, FileFailure):
        return await _end_file_failure(host, call, resolved)
    logger.emit(
        E.CHAT_FILE_RECOPIED,
        turn_id=log_id(host.turn.turn_id),
        step_id=log_id(resolved.step_id),
    )
    try:
        return await _send_body(host, resolved)
    except FileNotFound:
        return await _end_file_failure(host, resolved, FILE_NOT_FOUND)
    except StepRefused as exc:
        return await _end_refused(host, resolved, exc)


async def _send_body(host: ChatTurnHost, call: TurnCall) -> StepReceipt:
    assert call.send_body is not None
    return await host.client.send_step(
        call.send_body,
        waits=host.task,
        deadline=host.client_clock() + WAITING_CALL_SECONDS,
    )


def _has_attachment(host: ChatTurnHost, call: TurnCall) -> bool:
    attachments = {file.ref_id for file in host.turn.files if file.kind == "attachment"}
    return any(ref in attachments for ref in call.file_refs)


async def _resolve(
    host: ChatTurnHost, call: TurnCall, kind: Literal["chat-files", "chat-recopy"]
) -> TurnCall | FileFailure:
    """Resolve the call's files in the turn's Session and store them in its
    body, in one checkpoint named for the call and the Session: after a
    switch the same call is resolved again under a new id."""

    recopy = kind == "chat-recopy"
    files = await resolve_files(host, call, recopy=recopy)
    if isinstance(files, FileFailure):
        return files
    assert call.send_body is not None
    changes: dict[str, object] = {"send_body": {**call.send_body, "files": files}}
    if recopy:
        changes["files_recopied"] = True
    run = await host._load(host.turn.turn_id)
    await host._commit(
        run,
        updates={},
        command_id=f"{kind}:{call.call_id}:{host.session_id}",
        turn_changes={"calls": host.calls_with(call.call_id, **changes)},
    )
    return host.call(call.call_id)


async def _end_refused(host: ChatTurnHost, call: TurnCall, exc: StepRefused) -> None:
    """A send the core refused: the call's failed result."""

    assert call.model_call_id is not None
    await _end_result(
        host,
        call,
        refused_tool_result(call.model_call_id, call.tool_name, exc.code),
        "refused",
    )


async def _end_file_failure(
    host: ChatTurnHost, call: TurnCall, failure: FileFailure
) -> None:
    """A call whose files cannot be sent: its failed result, stored as a
    refused send's (never ``closed``, which reads as a Session close)."""

    assert call.model_call_id is not None
    await _end_result(
        host,
        call,
        _tool_error(
            ToolCall(
                call_id=call.model_call_id, tool_name=call.tool_name, arguments={}
            ),
            failure.code,
            failure.message,
        ),
        "refused",
    )


async def _end_call(host: ChatTurnHost, call: TurnCall, step: StepView) -> None:
    """Write an ended call: first its Step's open cards close by the end
    rule (4.3.3), then the result, read by the question states (4.6)."""

    assert call.model_call_id is not None
    # Its end frame waits for the batch; the owner has nothing left to decide.
    await _show_owner_wait(host, call, False)
    states = list(getattr(step, "question_states", None) or [])
    shown = questions.carded(host, call.step_id)
    # I5: closing a shown card waits for the answer in flight and applies
    # its note first (questions.close_card).
    for card in questions.open_cards(host, call.step_id):
        action, current = questions.end_change(card, states)
        await questions.close_card(
            host,
            card,
            action,
            current,
            cause="end",
            inbox_reject=(
                step.state == "rejected"
                and card.kind == "rule_ask"
                and current is not None
                and current.status == "canceled"
            ),
        )
    outcome = questions.ended_outcome(step.state, states, shown)
    result = step_tool_result(call.model_call_id, call.tool_name, step)
    if outcome in ("canceled", "expired") and host.question_end is None:
        host.question_end = outcome
    await _end_result(
        host,
        call,
        result,
        step.state,
        # Only the files the model sees: a fixed row names none, and no
        # later turn may offer what this one never did.
        reply_files=[
            file.model_dump(mode="json") for file in getattr(step, "reply_files", [])
        ]
        if result.artifact_refs
        else [],
        # The Step's end is its surface entries' end too (three-way
        # consumption), in the same checkpoint.
        surfaces=True,
    )
    await questions.show_next(host)


async def _end_result(
    host: ChatTurnHost,
    call: TurnCall,
    result: ToolResult,
    state: str,
    *,
    reply_files: list[dict[str, Any]] | None = None,
    cancel_pending: bool = False,
    surfaces: bool = False,
) -> None:
    """Checkpoint an ended call in one write: its Step's state, result and
    returned files, the batch entry's terminal result, the same for every
    other open call of its Step (a join and its parent share one: the
    Step's end ends them all, K:2685-2712), with ``surfaces`` the Step's
    open surface entries' end, and the join count's reset (an agent's
    terminal result breaks the auto-reply chain, K:814-817). Its end frame
    is written when the batch ends."""

    assert call.model_call_id is not None
    validate_tool_result_correlation(
        ToolCall(call_id=call.model_call_id, tool_name=call.tool_name, arguments={}),
        result,
    )
    run = await host._load(host.turn.turn_id)
    batch_index = _batch_of(run, call)
    entry_index = _entry_index(run, batch_index, call.model_call_id)
    batches = list(run.tool_batches)
    entries = list(batches[batch_index].entries)
    entries[entry_index] = entries[entry_index].model_copy(
        update={"state": "terminal", "buffered_terminal_result": result}
    )
    batches[batch_index] = batches[batch_index].model_copy(update={"entries": entries})
    ended = {
        "step_state": state,
        "reply_files": reply_files or [],
        "cancel_pending": cancel_pending,
    }
    calls = list(host.turn.calls)
    for index, other in enumerate(calls):
        if other.result is not None or other.step_id != call.step_id:
            continue
        own = result
        if other.call_id != call.call_id:
            assert other.model_call_id is not None
            own = result.model_copy(
                update={"call_id": other.model_call_id, "tool_name": other.tool_name}
            )
            batches = _ended_entry(run, batches, other, own)
        calls[index] = other.model_copy(
            update={**ended, "result": own.model_dump(mode="json")}
        )
    if surfaces:
        batches = choices.surface_ends(
            batches, call.step_id, choices.end_result(result)
        )
    updates: dict[str, object] = {"tool_batches": batches}
    if run.consecutive_model_joins:
        updates["consecutive_model_joins"] = 0
    await host._commit(
        run,
        updates=updates,
        command_id=f"chat-ended:{call.call_id}",
        turn_changes={"calls": calls},
    )


def _ended_entry(
    run: OrchestratorRunState,
    batches: list[ToolCallBatch],
    call: TurnCall,
    result: ToolResult,
) -> list[ToolCallBatch]:
    """``batches`` with ``call``'s entry ended with ``result``, unless it
    ended already."""

    current = run.model_copy(update={"tool_batches": batches})
    batch_index = _batch_of(current, call)
    assert call.model_call_id is not None
    entry_index = _entry_index(current, batch_index, call.model_call_id)
    entries = list(batches[batch_index].entries)
    if entries[entry_index].state == "terminal":
        return batches
    entries[entry_index] = entries[entry_index].model_copy(
        update={"state": "terminal", "buffered_terminal_result": result}
    )
    out = list(batches)
    out[batch_index] = batches[batch_index].model_copy(update={"entries": entries})
    return out


async def _end_batch(
    host: ChatTurnHost,
    assistant: AssistantMessage,
    batch_index: int,
    lifecycle: KernelLifecycle | None,
    *,
    recoverable_declaration_failed: bool,
) -> Literal["retry"] | None:
    """Flush the batch and fold its returned files into the run's refs (the
    loop adds them to the manifest before the next model turn), restart the
    clock, then write its end frames."""

    run = await host._load(host.turn.turn_id)
    batches = list(run.tool_batches)
    transcript = list(run.transcript)
    flushed: list[ToolResult] = []
    # This batch, then any other a Step's end closed (a join's parent).
    for index in [batch_index, *range(len(batches))]:
        if not batches[index].results_flushed:
            flushed.extend(choices.buffered(batches[index]))
            transcript, batches[index] = _flush_batch(
                transcript, batches[index], host.clock.now()
            )
    artifact_refs = _merge_artifact_refs(run.artifact_refs, flushed)
    run = await host._commit(
        run,
        updates={
            "tool_batches": batches,
            "transcript": transcript,
            "artifact_refs": artifact_refs,
        },
        command_id=f"chat-batch-end:{assistant.message_id}",
        status="running",
    )
    await host.write_cursor()
    internal_turn_id = run.active_internal_turn_id or assistant.message_id
    for entry_index, entry in enumerate(run.tool_batches[batch_index].entries):
        result = entry.buffered_terminal_result
        if (
            entry.opaque_public_call_id is None
            or result is None
            or entry.public_terminal_emitted
        ):
            continue
        await host._emit(
            lifecycle,
            "tool_execution_completed",
            run,
            host.tool_end_payload(run, entry, result, internal_turn_id),
        )
        run = await host._set_entry(
            run,
            batch_index,
            entry_index,
            state="terminal",
            result=result,
            public_terminal_emitted=True,
            command=f"chat-end-emitted:{entry.call_id}",
        )
    # The ends a Step's end gave entries of earlier batches (a join's parent).
    run = await choices.publish_ends(host, run, lifecycle)
    for entry in run.tool_batches[batch_index].entries:
        await host._emit(
            lifecycle,
            "message_completed",
            run,
            {
                "call_id": entry.call_id,
                "message_kind": "tool_result",
                "agent_label": host._tool_label(
                    run, entry.buffered_terminal_result.tool_name
                )
                if entry.buffered_terminal_result is not None
                else None,
            },
        )
    if not recoverable_declaration_failed:
        return None
    closure = _canonical_turn_closure(run, internal_turn_id)
    if closure is None:
        return "retry"
    await host._emit(
        lifecycle,
        "turn_completed",
        run,
        {
            "internal_turn_id": internal_turn_id,
            "message_id": closure.message_id,
            "tool_call_ids": list(closure.public_tool_call_ids),
            "status": "error",
        },
    )
    await host._emit(
        lifecycle,
        "model_retry_scheduled",
        run,
        {
            "public_event_id": (
                f"public:{run.run_id}:{internal_turn_id}:retry:tool_failure"
            ),
            "internal_turn_id": internal_turn_id,
            "attempt": 2,
            "error_class": "tool_failure",
            "retry_delay_ms": 0,
        },
    )
    await host._checkpoint(
        run,
        updates={
            "active_internal_turn_id": None,
            "active_assistant_message_id": None,
            "active_attempt": None,
        },
        command_id=f"public-turn-error:{assistant.message_id}",
    )
    return "retry"


async def apply_open_steps(host: ChatTurnHost) -> None:
    """Read each started call's Step once by id and write the ended ones,
    so a cancel that follows does not close a completed Step as canceled.

    Best effort: a failed read is logged and the next call goes on. The
    cancel has begun, so no cancel ends a read: all of them share the Step
    cancels' 30-s deadline. A Session that is gone (404
    ``session_not_found``) stops the reads and marks the link closed, as it
    stops the Step cancels.
    """

    # host.py imports this module.
    from chat.orchestrator.host import CANCEL_DEADLINE_SECONDS

    deadline = host.client_clock() + CANCEL_DEADLINE_SECONDS
    run = await host._load(host.turn.turn_id)
    started = {
        entry.opaque_public_call_id
        for batch in run.tool_batches
        for entry in batch.entries
        if entry.opaque_public_call_id is not None and entry.state != "terminal"
    }
    for listed in list(host.turn.calls):
        # The current record: an end written in this loop ends every call
        # of its Step (a join and its parent).
        call = host.call(listed.call_id)
        if call.call_id not in started or call.result is not None:
            continue
        batch_index = next(
            (
                index
                for index, batch in enumerate(run.tool_batches)
                if batch.assistant_message_id == call.assistant_message_id
            ),
            None,
        )
        if batch_index is None:
            continue
        try:
            status = await host.client.read_step(
                host.session_id,
                call.step_id,
                waits=host.task,
                deadline=deadline,
            )
        except SessionGone:
            # The Session is gone, and its Steps with it: a closed Session's
            # Steps still read.
            await host.mark_link_closed()
            return
        except (ClientApiError, KernelConflict) as exc:
            logger.emit(
                E.CHAT_TURN_FAILED,
                turn_id=log_id(host.turn.turn_id),
                error_class=type(exc).__name__,
                stage="read_open_step",
            )
            continue
        if status.state in ENDED_STATES and not undecided_end(status):
            # A partial end decides nothing: the turn's close ends its
            # entry.
            await _end_call(host, host.call(call.call_id), status)


__all__ = [
    "FIXED_TEXT",
    "MAX_PARALLEL_CALLS",
    "READ_AFTER",
    "STEP_RESULT_CODES",
    "WAITING_CALL_SECONDS",
    "apply_open_steps",
    "execute_tool_batch",
    "parallel_limit",
    "refused_tool_result",
    "step_tool_result",
]
