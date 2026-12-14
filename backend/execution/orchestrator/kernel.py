"""Provider- and transport-neutral bounded agent loop."""

from __future__ import annotations

import asyncio
import re
import unicodedata
from collections.abc import Awaitable, Callable, Iterable
from contextvars import ContextVar
from hashlib import sha256
from typing import Literal, Protocol

from jsonschema import Draft202012Validator

from common.dto.hitl import held_for_client
from common.observability import events as E
from common.observability import get_logger, log_id, log_ids

from .budget import BudgetExceeded, BudgetPolicy, apply_suspension_clock
from .control import ClientCancellationRequested
from .models import (
    AssistantMessage,
    ClientQuestionAction,
    HeldCallAnswer,
    OrchestratorRunState,
    PendingTermination,
    PreparedResourceRef,
    ResolvedTool,
    RuleHold,
    SessionNotice,
    TextPart,
    ToolAcceptance,
    ToolBatchEntry,
    ToolBindingRef,
    ToolCall,
    ToolInteractionMessage,
    ToolInvocation,
    ToolObservation,
    ToolResult,
    ToolSuspension,
)
from .persistence import SUSPENDED_RUN_STATUSES, TERMINAL_RUN_STATUSES
from .ports import (
    AgentCallDenied,
    AgentCallNeedsAnswer,
    CancellationSignal,
    ContextCompactor,
    InvalidParkedInteractionTarget,
    ModelLoop,
    ModelLoopHost,
    ModelRuntime,
    OrchestratorRunStore,
    ParkedInteractionCloseout,
    ProjectionDriver,
    ToolCatalog,
    ToolRuntime,
)
from .public_text import (
    PublicTextSanitizer,
    SecretValuesSource,
    bind_secret_values,
    sanitize_public_text,
)
from .run_state import (
    _AGENT_CALL_DENIED_TEXT,
    _AGENT_CALL_REFUSED_TEXT,
    _JOIN_FAILURE_ERROR_CODES,
    _REQUEST_USER_INPUT_PENDING_AGENT_QUESTIONS_ERROR,
    AGENT_CALL_DENIED,
    AGENT_CALL_REFUSED,
    AGENT_QUESTION_REPEATED,
    JOIN_DISPATCH_RETRY_BACKOFF_SECONDS,
    MAX_CONSECUTIVE_MODEL_JOINS,
    MAX_JOIN_DISPATCH_RETRIES,
    REQUEST_USER_INPUT_TOOL_DEFINITION,
    REQUEST_USER_INPUT_TOOL_NAME,
    RULE_ASK_ARGUMENT_NAME_LIMIT,
    RULE_ASK_ARGUMENT_NAMES_SHOWN,
    RULE_ASK_LABEL_LIMIT,
    RULE_ASK_TASK_TEXT_LIMIT,
    SURFACE_AGENT_QUESTIONS_TOOL_NAME,
    KernelCancellationPending,
    KernelConflict,
    KernelLifecycle,
    KernelRunEnded,
    KernelRunResult,
    SupervisorHITLPort,
    SystemClock,
    UUIDFactory,
    _answered_question_count,
    _assistant_missing_tool_batch,
    _assistant_text,
    _batch_internal_turn_id,
    _batch_is_parked,
    _canonical_final_turn_closure,
    _canonical_turn_closure,
    _finalization_candidate,
    _find_entry,
    _find_invocation,
    _find_join_target,
    _find_presented_entry_by_presentation,
    _flush_batch,
    _forwarded_presentation_ids,
    _has_ellipsis_placeholder,
    _has_presentable_interactions,
    _has_presented_interactions,
    _has_visible_input,
    _has_working_call,
    _interaction_question_summary,
    _merge_artifact_refs,
    _new_tool_batch,
    _only_model_decision_remains,
    _opaque_public_call_id,
    _outcome_for_status,
    _owner_question_open,
    _parked_closeout_result,
    _parked_interaction_questions,
    _passthrough_answer_text,
    _passthrough_attachment_refs,
    _passthrough_call_rejected,
    _passthrough_denied,
    _passthrough_refused,
    _presentation_id,
    _presented_targets,
    _repeats_held_question,
    _request_user_input_choices,
    _result_text,
    _rule_hold_asked,
    _schema_ref_enum,
    _shown_in_an_earlier_round,
    _surface_agent_questions_tool_definition,
    _terminal_closure_is_complete,
    _terminal_closure_plan,
    _TerminalTurnClosurePlan,
    _tool_error,
    _tool_schema_validation_message,
    _TurnClosureFacts,
    _user_request_text,
    _wait_status,
    _waiting_call_runs_next,
    _with_interaction_answers,
    held_call_answer_observation,
    pass_on_in_round,
    run_level_answer_disposition,
    run_level_answer_observation,
    supervisor_answer_observation,
)
from .settlement import (
    TerminalCommitRequest,
    TerminalDecisionFacts,
    TerminalStatusCommitRequest,
    commit_terminal_decision,
    commit_terminal_status,
)
from .tools import deterministic_tool_name, validate_tool_result_correlation
from .transcript import unresolved_call_ids

_kernel_logger = get_logger(__name__)


class IDFactory(Protocol):
    def new_id(self, prefix: str) -> str: ...


# Characters a question shows as "?": controls (other than newline and tab),
# format characters such as bidi controls and tag characters, line and
# paragraph separators, private-use, surrogate and unassigned code points,
# variation selectors, and characters that render as blank (Hangul fillers,
# the braille blank, the combining grapheme joiner).
_RULE_ASK_HIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Co", "Cs", "Cn", "Zl", "Zp"})
_RULE_ASK_BLANK_CHARACTERS = frozenset("\u034f\u115f\u1160\u2800\u3164\uffa0")
# Combining marks shown on one base character; the rest of a run is hidden.
_RULE_ASK_MARKS_SHOWN = 2
_RULE_ASK_BLANK_LINES = re.compile(r"\n(?:[^\S\n]*\n){2,}")


def _rule_ask_hidden(char: str) -> bool:
    if char in "\n\t":
        return False
    point = ord(char)
    return (
        unicodedata.category(char) in _RULE_ASK_HIDDEN_CATEGORIES
        or char in _RULE_ASK_BLANK_CHARACTERS
        or 0xFE00 <= point <= 0xFE0F
        or 0xE0100 <= point <= 0xE01EF
    )


def _rule_ask_one_line(text: str) -> str:
    """Text for one line of a rule question.

    Hidden characters become spaces, and combining marks past the first two
    on one character are dropped, so the line cannot draw over the others.
    """
    kept: list[str] = []
    marks = 0
    for char in text:
        marks = marks + 1 if unicodedata.category(char).startswith("M") else 0
        if marks > _RULE_ASK_MARKS_SHOWN:
            continue
        kept.append(" " if _rule_ask_hidden(char) else char)
    return " ".join("".join(kept).split())


def _rule_ask_visible_text(text: str) -> tuple[str, int]:
    """Task text as the owner sees it, and how many characters it hid.

    Each hidden character, and each combining mark past the first two on one
    base character, is shown as "?"; other spaces become a plain space; and
    runs of blank lines collapse to one. Nothing in the text renders as
    nothing, draws over the lines above it, or pushes the rest out of view.
    """
    shown: list[str] = []
    hidden = 0
    marks = 0
    for char in text.replace("\r\n", "\n"):
        category = unicodedata.category(char)
        marks = marks + 1 if category.startswith("M") else 0
        if _rule_ask_hidden(char) or marks > _RULE_ASK_MARKS_SHOWN:
            shown.append("?")
            hidden += 1
        else:
            shown.append(" " if category == "Zs" else char)
    return _RULE_ASK_BLANK_LINES.sub("\n\n", "".join(shown)), hidden


def _rule_ask_argument_name(name: str, secrets: Iterable[str]) -> str:
    """One argument name as a rule question names it: plain and bounded."""
    safe = sanitize_public_text(name, secret_values=secrets)
    plain = "".join(
        char if char.isascii() and (char.isalnum() or char in "_-.") else "_"
        for char in safe
    )
    return plain[:RULE_ASK_ARGUMENT_NAME_LIMIT] or "_"


class _OwnModelLoop:
    """The default loop factory: the model loop's own ``model_loop_for``."""


OWN_MODEL_LOOP = _OwnModelLoop()
ModelLoopFactory = Callable[[ModelLoopHost], ModelLoop]


class OrchestratorKernel:
    def __init__(
        self,
        *,
        run_store: OrchestratorRunStore,
        model_runtime: ModelRuntime,
        tool_runtime: ToolRuntime,
        tool_catalog: ToolCatalog,
        context_compiler: object,
        budget_policy: BudgetPolicy,
        projection_driver: ProjectionDriver,
        clock: SystemClock | None = None,
        id_factory: IDFactory | None = None,
        context_compactor: ContextCompactor | None = None,
        public_secret_values: SecretValuesSource = (),
        canonical_event_reader: Callable[[str, str], Awaitable[list[dict[str, object]]]]
        | None = None,
        artifact_metadata_reader: Callable[..., Awaitable[PreparedResourceRef | None]]
        | None = None,
        supervisor_hitl: SupervisorHITLPort | None = None,
        rule_question: SupervisorHITLPort | None = None,
        run_question_closeout: Callable[[OrchestratorRunState], Awaitable[object]]
        | None = None,
        run_call_closeout: Callable[[OrchestratorRunState], Awaitable[object]]
        | None = None,
        model_loop: ModelLoopFactory | _OwnModelLoop | None = OWN_MODEL_LOOP,
    ) -> None:
        self.run_store = run_store
        self.model_runtime = model_runtime
        self.tool_runtime = tool_runtime
        self.tool_catalog = tool_catalog
        self.context_compiler = context_compiler
        self.budget_policy = budget_policy
        self.projection_driver = projection_driver
        self.clock = clock or SystemClock()
        self.id_factory = id_factory or UUIDFactory()
        self.context_compactor = context_compactor
        self._public_secret_values = bind_secret_values(public_secret_values)
        self.canonical_event_reader = canonical_event_reader
        self.artifact_metadata_reader = artifact_metadata_reader
        self.supervisor_hitl = supervisor_hitl
        # Creates the permission Question when a check rule answers "ask".
        self.rule_question = rule_question
        # Closes the owner Questions still open when the Run ends.
        self.run_question_closeout = run_question_closeout
        # Cancels the Agent calls still open when the Run ends.
        self.run_call_closeout = run_call_closeout
        # Builds the model loop of a ``fast`` or ``ultimate`` Run. With none,
        # such a Run ends ``failed`` ``interrupted`` when the kernel reaches it.
        self.model_loop_factory = model_loop
        self._lifecycle_context: ContextVar[KernelLifecycle | None] = ContextVar(
            f"kernel-lifecycle-{id(self)}", default=None
        )

    @property
    def public_secret_values(self) -> tuple[str, ...]:
        return self._public_secret_values()

    @public_secret_values.setter
    def public_secret_values(self, value: SecretValuesSource) -> None:
        self._public_secret_values = bind_secret_values(value)

    async def run(
        self,
        run_id: str,
        *,
        signal: CancellationSignal,
        lifecycle: KernelLifecycle | None = None,
    ) -> KernelRunResult:
        current = await self._load(run_id)
        if current.status == "canceling":
            return KernelRunResult("cancellation_pending", current)
        try:
            return await self._run_normal(run_id, signal=signal, lifecycle=lifecycle)
        except KernelRunEnded as ended:
            return self._pass_stopped(ended)
        except (KernelCancellationPending, ClientCancellationRequested):
            current = await self._load(run_id)
            if current.status == "canceling":
                return KernelRunResult("cancellation_pending", current)
            if current.status in TERMINAL_RUN_STATUSES:
                return self._pass_stopped(KernelRunEnded(current))
            raise KernelConflict(
                "cancellation control path observed without durable cancellation"
            ) from None

    async def _run_normal(
        self,
        run_id: str,
        *,
        signal: CancellationSignal,
        lifecycle: KernelLifecycle | None = None,
    ) -> KernelRunResult:
        self._lifecycle_context.set(lifecycle)
        model_loop = self._model_loop()
        recover_initial_state = True
        while True:
            run = await self._load(run_id)
            if run.status == "canceling":
                return KernelRunResult("cancellation_pending", run)
            if run.status in TERMINAL_RUN_STATUSES:
                return KernelRunResult(_outcome_for_status(run.status), run)
            if (pending := run.pending_termination) is not None:
                # The process died while ending the Run; finish ending it.
                return await self._terminate(
                    run,
                    status=pending.status,
                    reason=pending.reason,
                    cancellation_cause=pending.cancellation_cause,
                )
            if (
                model_loop is None
                and run.profile.profile_id != "passthrough"
                and run.status != "finalizing"
            ):
                return await self._end_without_model_loop(run, lifecycle)
            overflow = next(
                (
                    message
                    for message in reversed(run.transcript)
                    if isinstance(message, SessionNotice)
                    and message.code == "context_overflow"
                    and message.notice_id.startswith("context-overflow:")
                    and f"resumed:{message.notice_id}" not in run.processed_command_ids
                ),
                None,
            )
            if overflow is not None and model_loop is not None:
                recovered = await model_loop.resume_overflow(
                    run, overflow, signal=signal, lifecycle=lifecycle
                )
                if isinstance(recovered, KernelRunResult):
                    return recovered
                continue
            for batch_index, batch in enumerate(list(run.tool_batches)):
                run = await self._publish_checkpointed_tool_terminals(
                    run,
                    batch_index,
                    lifecycle=lifecycle,
                    internal_turn_id=_batch_internal_turn_id(batch),
                )
            if recover_initial_state and run.active_internal_turn_id:
                recover_initial_state = False
                recovered = await self._recover_active_canonical_attempt(run, lifecycle)
                if isinstance(recovered, KernelRunResult):
                    return recovered
                run, closed_turn_id = recovered
                if closed_turn_id is not None:
                    await self._emit(
                        lifecycle,
                        "model_retry_scheduled",
                        run,
                        {
                            "public_event_id": (
                                f"public:{run.run_id}:{closed_turn_id}:"
                                "retry:process_restart"
                            ),
                            "internal_turn_id": closed_turn_id,
                            "attempt": 2,
                            "error_class": "process_restart",
                            "retry_delay_ms": 0,
                        },
                    )
                continue

            if not _has_visible_input(run) and _has_presentable_interactions(run):
                run = await self._present_interactions(run, lifecycle=lifecycle)
                # As after a batch pass: a working Agent keeps the Run
                # waiting, and the loop returns at the waiting status.
                run = await self._checkpoint(
                    run,
                    updates={
                        "status": "waiting_external"
                        if _has_working_call(run.tool_batches)
                        else "running"
                    },
                    command_id=f"present-interactions:sync:{run.state_version}",
                )
                continue

            recover_initial_state = False
            if run.status == "finalizing":
                assistant = _finalization_candidate(run)
                if assistant is None:
                    return await self._terminate(
                        run, status="failed", reason="finalization candidate missing"
                    )
                return await self._complete(run, assistant)
            if signal.cancelled:
                current = await self._load(run.run_id)
                if current.status == "canceling":
                    return KernelRunResult("cancellation_pending", current)
                _not_ended(current)
                raise KernelConflict(
                    "cancellation signal observed without durable cancellation"
                )
            if run.status == "waiting_external":
                return KernelRunResult("waiting_external", run)
            if run.status == "awaiting_user":
                return KernelRunResult("awaiting_user", run)
            unflushed = next(
                (
                    batch
                    for batch in run.tool_batches
                    if not batch.results_flushed and not _batch_is_parked(batch)
                ),
                None,
            )
            if unflushed is not None:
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
                recovered = await self._execute_tool_batch(
                    run, assistant, signal, lifecycle=lifecycle
                )
                if recovered == "retry" and run.profile.profile_id == "passthrough":
                    # Restart inside a refused passthrough batch.
                    current = _not_ended(await self._load(run_id))
                    if await self._passthrough_publication_moved_on(current):
                        continue
                    return await self._passthrough_rejected(run_id)
                if recovered == "decide" or recovered == "retry":
                    # A refused declaration was flushed for the model to read;
                    # the next decision turn takes it, as without a restart.
                    continue
                if recovered is not None:
                    return recovered
                run = _not_ended(await self._load(run_id))
                owner = _batch_internal_turn_id(unflushed)
                closure = _canonical_turn_closure(run, owner)
                if closure is not None:
                    await self._emit(
                        lifecycle,
                        "turn_completed",
                        run,
                        {
                            "internal_turn_id": owner,
                            "message_id": closure.message_id,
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
                        },
                        command_id=f"public-turn-end:{owner}",
                    )
                continue
            torn_assistant = _assistant_missing_tool_batch(run)
            if torn_assistant is not None:
                try:
                    await self._ensure_tool_batch(run, torn_assistant)
                except KernelConflict:
                    return await self._terminate(
                        await self._load(run_id),
                        status="failed",
                        reason="unresolved tool batch could not be recovered",
                    )
                continue

            if run.profile.profile_id == "passthrough":
                # Passthrough advances by deterministic synthetic steps on the
                # same durable paths as model turns, without a model call.
                outcome = await self._run_passthrough_step(
                    run, signal, lifecycle=lifecycle
                )
                if outcome is not None:
                    return outcome
                continue

            assert model_loop is not None  # The guard above ended the Run.
            outcome = await model_loop.step(run, signal=signal, lifecycle=lifecycle)
            if outcome is not None:
                return outcome

    def _model_loop(self) -> ModelLoop | None:
        factory = self.model_loop_factory
        if isinstance(factory, _OwnModelLoop):
            from execution.model_loop import model_loop_for

            factory = model_loop_for
        return None if factory is None else factory(self)

    async def _end_without_model_loop(
        self, run: OrchestratorRunState, lifecycle: KernelLifecycle | None
    ) -> KernelRunResult:
        """End a model-loop Run on a kernel that has no model loop.

        The Run was started by the old chat path. A call whose terminal is
        checkpointed but not yet published gets its frame first; then the Run
        ends ``failed`` ``interrupted`` with no model turn and no tool call.
        """
        for batch_index, batch in enumerate(list(run.tool_batches)):
            run = await self._publish_checkpointed_tool_terminals(
                run,
                batch_index,
                lifecycle=lifecycle,
                internal_turn_id=_batch_internal_turn_id(batch),
            )
        return await self._terminate(
            run, status="failed", reason="interrupted", cancellation_cause=None
        )

    async def terminalize(
        self,
        run_id: str,
        *,
        status: Literal["failed", "canceled", "budget_exhausted"],
        reason: str,
        cancellation_cause: (
            Literal[
                "user_requested", "room_closed", "shutdown", "policy", "owner_refused"
            ]
            | None
        ) = None,
        lifecycle: KernelLifecycle | None = None,
    ) -> KernelRunResult:
        """Public family-specific terminalization entrypoint for HITL/recovery."""

        self._lifecycle_context.set(lifecycle)
        try:
            return await self._terminate(
                await self._load(run_id),
                status=status,
                reason=reason,
                cancellation_cause=cancellation_cause,
            )
        except KernelRunEnded as ended:
            return self._pass_stopped(ended)

    async def observe_tool(
        self,
        run_id: str,
        observation: ToolObservation,
        *,
        signal: CancellationSignal,
        lifecycle: KernelLifecycle | None = None,
    ) -> KernelRunResult:
        try:
            return await self._observe_tool(
                run_id, observation, signal=signal, lifecycle=lifecycle
            )
        except KernelRunEnded as ended:
            return self._pass_stopped(ended)

    def _pass_stopped(self, ended: KernelRunEnded) -> KernelRunResult:
        """End a pass whose Run ended under it, without writing anything."""

        run = ended.run
        late_call_ids = log_ids(call_id for call_id, _, _ in ended.late)
        _kernel_logger.emit(
            E.ORCHESTRATOR_ENDED_RUN_PASS_STOPPED,
            run_id=log_id(run.run_id),
            conversation_id=log_id(run.conversation_id),
            run_status=run.status,
            late_call_ids=late_call_ids,
            late_tools=log_ids(tool for _, tool, _ in ended.late),
            # Capped as the ids are, so the three lists line up.
            late_statuses=[status for _, _, status in ended.late][: len(late_call_ids)],
        )
        return KernelRunResult(_outcome_for_status(run.status), run)

    async def _observe_tool(
        self,
        run_id: str,
        observation: ToolObservation,
        *,
        signal: CancellationSignal,
        lifecycle: KernelLifecycle | None = None,
    ) -> KernelRunResult:
        self._lifecycle_context.set(lifecycle)
        run = await self._load(run_id)
        if run.status == "canceling":
            raise KernelConflict("canceling Run cannot accept a tool observation")
        if (
            pending := run.pending_termination
        ) is not None and run.status not in TERMINAL_RUN_STATUSES:
            # The process died while ending the Run; finish ending it.
            return await self._terminate(
                run,
                status=pending.status,
                reason=pending.reason,
                cancellation_cause=pending.cancellation_cause,
            )
        batch_index, entry_index = _find_invocation(run, observation.invocation_id)
        if batch_index is None or entry_index is None:
            raise KeyError(observation.invocation_id)
        entry = run.tool_batches[batch_index].entries[entry_index]
        if entry.invocation is None:
            raise KernelConflict("tool observation target has no invocation")
        if observation.invocation_id != entry.invocation.invocation_id:
            raise ValueError("observation invocation does not correlate")
        # A call a check rule held accepts only the owner's answer, and only
        # a held call accepts one. The flag decides, never the outcome's text.
        held_refusal = False
        if isinstance(observation.outcome, HeldCallAnswer) or (
            entry.rule_hold is not None and entry.rule_hold.state == "asked"
        ):
            decided = await self._observe_held_call(
                run,
                batch_index,
                entry_index,
                observation,
                signal=signal,
                lifecycle=lifecycle,
            )
            if isinstance(decided, KernelRunResult):
                return decided
            # The refusal is the call's terminal result; it ends the entry
            # as any terminal result does.
            observation = decided
            held_refusal = True
        if isinstance(observation.outcome, ClientQuestionAction):
            return await self._observe_client_question_action(
                run,
                batch_index,
                entry_index,
                observation,
                signal=signal,
                lifecycle=lifecycle,
            )
        if isinstance(observation.outcome, ToolResult):
            if (
                observation.outcome.call_id != entry.call_id
                or observation.outcome.tool_name != entry.tool_name
            ):
                raise ValueError("observation result does not correlate")
        elif (
            isinstance(observation.outcome, HeldCallAnswer)
            or observation.outcome.invocation_id != entry.invocation.invocation_id
        ):
            raise ValueError("observation suspension does not correlate")
        if run.status in TERMINAL_RUN_STATUSES:
            if observation.observation_id in entry.processed_observation_ids:
                return KernelRunResult(_outcome_for_status(run.status), run)
            raise KernelConflict("terminal Run cannot accept a new tool observation")
        if run.status not in SUSPENDED_RUN_STATUSES:
            raise KernelConflict("tool observations require a suspended Run")
        was_awaiting_user = run.status == "awaiting_user"
        if entry.state not in {"waiting_external", "input_required", "auth_required"}:
            raise KernelConflict("tool observation target is not suspended")
        if observation.observation_id in entry.processed_observation_ids:
            return KernelRunResult(
                "waiting_external"
                if run.status == "waiting_external"
                else "awaiting_user",
                run,
            )
        batches = list(run.tool_batches)
        batch = batches[batch_index]
        entries = list(batch.entries)
        reply_round = (
            observation.outcome.reply_round
            if isinstance(observation.outcome, ToolSuspension)
            else None
        )
        new_round = (
            reply_round is not None and reply_round > entry.client_question_round
        )
        late_round = (
            reply_round is not None and reply_round < entry.client_question_round
        )
        if late_round or (not new_round and _repeats_held_question(entry, observation)):
            # The first park's inbox row delivered again (the executor path
            # leaves it due), or a row of an earlier client reply's round. A
            # question held for its client stays held: record the row and
            # change nothing else, so the Run keeps waiting for the client
            # instead of becoming ``running``.
            entries[entry_index] = entry.model_copy(
                update={
                    "processed_observation_ids": [
                        *entry.processed_observation_ids,
                        observation.observation_id,
                    ]
                }
            )
            batches[batch_index] = batch.model_copy(update={"entries": entries})
            run = await self._checkpoint_observation(
                run, observation, updates={"tool_batches": batches}
            )
            return KernelRunResult(
                "waiting_external"
                if run.status == "waiting_external"
                else "awaiting_user",
                run,
            )
        new_interaction = False
        if isinstance(observation.outcome, ToolResult):
            state = "terminal"
            result = observation.outcome
            interaction_update: dict[str, object] = {}
            if held_refusal:
                assert entry.rule_hold is not None
                interaction_update["rule_hold"] = entry.rule_hold.model_copy(
                    update={"state": "refused"}
                )
        else:
            state = observation.outcome.status
            result = entry.buffered_terminal_result
            # A client reply's response opens a new round, even for the same
            # question asked again: it is held for the client again.
            new_interaction = (
                new_round
                or entry.interaction_id != observation.outcome.interaction_id
                or entry.interaction_fingerprint
                != observation.outcome.interaction_fingerprint
                or entry.interaction_questions != observation.outcome.questions
            )
            interaction_update = {
                "suspended_call_record_id": observation.outcome.call_record_id,
                "interaction_id": observation.outcome.interaction_id,
                "interaction_fingerprint": observation.outcome.interaction_fingerprint,
                "interaction_questions": observation.outcome.questions,
                # A distinct continuation round must receive a new private
                # presentation and another model-first decision. Reusing the
                # prior flag/ID would either bypass the model or target the
                # answered questionnaire.
                "presented": False if new_interaction else entry.presented,
                "presentation_id": None if new_interaction else entry.presentation_id,
                "held_interaction_id": (
                    None if new_interaction else entry.held_interaction_id
                ),
                "client_question_round": (
                    reply_round
                    if new_round and reply_round is not None
                    else entry.client_question_round
                ),
            }
        entries[entry_index] = entry.model_copy(
            update={
                "state": state,
                "buffered_terminal_result": result,
                "processed_observation_ids": [
                    *entry.processed_observation_ids,
                    observation.observation_id,
                ],
                "interaction_answers": _with_interaction_answers(
                    entry.interaction_answers, observation.interaction_answers
                ),
                **interaction_update,
            }
        )
        batch = batch.model_copy(update={"entries": entries})
        batches[batch_index] = batch
        if entry.suspended_call_record_id is not None and (
            isinstance(observation.outcome, ToolResult) or new_interaction
        ):
            # A terminal parent or a distinct follow-up interaction proves the
            # previously surfaced round has been consumed. Close its public
            # surface row before presenting the next private round; otherwise
            # canonical fold retains a phantom open Tool and the Composer sees
            # answered questions as queued.
            # The same question asked again closes its own live card: the
            # owner was shown it for this ask, so the round it was shown in
            # moves to the re-ask's round (#332 plan 4.1, Q13 (a)).
            same_question_asked_again = (
                not isinstance(observation.outcome, ToolResult)
                and observation.outcome.interaction_id == entry.interaction_id
                and observation.outcome.interaction_fingerprint
                == entry.interaction_fingerprint
            )
            for surface_batch_index, surface_batch in enumerate(batches):
                if surface_batch_index == batch_index:
                    continue
                surface_entries = list(surface_batch.entries)
                surface_changed = False
                for surface_entry_index, surface_entry in enumerate(surface_entries):
                    if (
                        surface_entry.surface_for_call_record_id
                        == entry.suspended_call_record_id
                        and surface_entry.state in {"input_required", "auth_required"}
                    ):
                        surface_result = (
                            observation.outcome.model_copy(
                                update={
                                    "call_id": surface_entry.call_id,
                                    "tool_name": SURFACE_AGENT_QUESTIONS_TOOL_NAME,
                                }
                            )
                            if isinstance(observation.outcome, ToolResult)
                            else ToolResult(
                                call_id=surface_entry.call_id,
                                tool_name=SURFACE_AGENT_QUESTIONS_TOOL_NAME,
                                status="completed",
                                content=[
                                    TextPart(
                                        text=(
                                            "The user's answers were applied; the "
                                            "Agent requested follow-up input."
                                        )
                                    )
                                ],
                                artifact_refs=[],
                            )
                        )
                        surface_update: dict[str, object] = {
                            "state": "terminal",
                            "buffered_terminal_result": surface_result,
                        }
                        if same_question_asked_again:
                            surface_update["surfaced_round"] = entries[
                                entry_index
                            ].client_question_round
                        surface_entries[surface_entry_index] = surface_entry.model_copy(
                            update=surface_update
                        )
                        surface_changed = True
                if surface_changed:
                    batches[surface_batch_index] = surface_batch.model_copy(
                        update={"entries": surface_entries}
                    )
        all_terminal = all(item.state == "terminal" for item in batch.entries)
        updates: dict[str, object] = {"tool_batches": batches}
        transcript = run.transcript
        if isinstance(observation.outcome, ToolResult):
            updates["artifact_refs"] = _merge_artifact_refs(
                run.artifact_refs, [observation.outcome]
            )
            # A user answer or terminal Agent result breaks the auto-reply
            # chain: the run-level join counter resets.
            if run.consecutive_model_joins:
                updates["consecutive_model_joins"] = 0
            # Materialize this result even while a presented sibling keeps the
            # batch open, so the next decision sees the answered child's result.
            transcript, batch = _flush_batch(transcript, batch, self.clock.now())
            batches[batch_index] = batch
            updates.update(tool_batches=batches, transcript=transcript)
        updates["status"] = "running" if all_terminal else _wait_status(batch)
        # Flush any other batch fully terminalized by the surface-entry closeout
        # so its ToolResultMessage resolves in the model context.
        flushed_other_indices: list[int] = []
        for flush_index, flush_batch in enumerate(list(batches)):
            if flush_index == batch_index or flush_batch.results_flushed:
                continue
            if not all(item.state == "terminal" for item in flush_batch.entries):
                continue
            transcript, flushed = _flush_batch(
                transcript, flush_batch, self.clock.now()
            )
            batches[flush_index] = flushed
            flushed_other_indices.append(flush_index)
            updates.update(
                tool_batches=batches,
                transcript=transcript,
                status="running",
            )
        # Waiting belongs to the remaining children, not to whichever
        # surface batch happened to flush during this observation. A later
        # remote completion can leave only private model decisions behind.
        if _has_visible_input(run.model_copy(update={"tool_batches": batches})):
            updates["status"] = "awaiting_user"
        elif _waiting_call_runs_next(batches):
            # A call that waited while an owner Question was open: the next
            # pass asks about it, whatever other Agents of its batch still
            # work.
            updates["status"] = "running"
        elif any(
            item.state in {"executing", "waiting_external"}
            for pending_batch in batches
            for item in pending_batch.entries
        ):
            updates["status"] = "waiting_external"
        else:
            updates["status"] = "running"
        run = await self._checkpoint_observation(run, observation, updates=updates)
        if not all_terminal:
            # A follow-up interaction may have terminalized the prior
            # surface_agent_questions batch while leaving the parent suspended.
            # Publish those checkpointed Tool ends before presenting the next
            # round so canonical fold never observes two open surface rows.
            for flush_index in [batch_index, *flushed_other_indices]:
                run = await self._publish_checkpointed_tool_terminals(
                    run,
                    flush_index,
                    lifecycle=lifecycle,
                    internal_turn_id=_batch_internal_turn_id(
                        run.tool_batches[flush_index]
                    ),
                )
            if run.status == "running" and _has_presentable_interactions(run):
                # Model-first re-suspension: the Agent asked a NEW question
                # after a user answer or model join. Present it to the model
                # rather than auto-publishing to the user.
                run = await self._present_interactions(run, lifecycle=lifecycle)
                run = await self._checkpoint(
                    run,
                    updates={
                        "status": "running",
                        "tool_batches": run.tool_batches,
                        "transcript": run.transcript,
                    },
                    command_id=(f"present-interactions:{observation.observation_id}"),
                )
                return await self.run(run_id, signal=signal, lifecycle=lifecycle)
            if run.status == "running" and _has_presented_interactions(run):
                # Answering one surfaced child can leave a previously presented
                # sibling awaiting a decision, not a worker or another answer.
                return await self.run(run_id, signal=signal, lifecycle=lifecycle)
            if run.status == "running" and _waiting_call_runs_next(run.tool_batches):
                # A call that waited while this one's Question was open: the
                # next pass reaches it and asks the owner about it.
                return await self.run(run_id, signal=signal, lifecycle=lifecycle)
            return KernelRunResult(
                "awaiting_user"
                if run.status == "awaiting_user"
                else "waiting_external",
                run,
            )
        internal_turn_id = run.active_internal_turn_id or entry.assistant_message_id
        if was_awaiting_user and not held_refusal:
            resumed_entry = run.tool_batches[batch_index].entries[entry_index]
            update_index = resumed_entry.public_update_index + 1
            await self._emit(
                lifecycle,
                "tool_execution_updated",
                run,
                {
                    "public_event_id": (
                        f"public:{run.run_id}:{resumed_entry.opaque_public_call_id}:"
                        f"update:{update_index}"
                    ),
                    "call_id": resumed_entry.call_id,
                    "public_call_id": resumed_entry.opaque_public_call_id
                    or _opaque_public_call_id(run.run_id, resumed_entry.call_id),
                    "internal_turn_id": internal_turn_id,
                    "tool_name": resumed_entry.tool_name,
                    "agent_label": self._tool_label(run, resumed_entry.tool_name),
                    "update_index": update_index,
                    "status": "running",
                    "partial_result": "",
                },
            )
            run = await self._update_entry(
                run,
                batch_index,
                entry_index,
                state="terminal",
                invocation=resumed_entry.invocation,
                acceptance=resumed_entry.acceptance,
                opaque_public_call_id=resumed_entry.opaque_public_call_id,
                result=resumed_entry.buffered_terminal_result,
                public_update_index=update_index,
                command=(f"public-tool-resumed:{resumed_entry.call_id}:{update_index}"),
            )
        run = await self._publish_checkpointed_tool_terminals(
            run,
            batch_index,
            lifecycle=lifecycle,
            internal_turn_id=internal_turn_id,
        )
        for flush_index in flushed_other_indices:
            run = await self._publish_checkpointed_tool_terminals(
                run,
                flush_index,
                lifecycle=lifecycle,
                internal_turn_id=internal_turn_id,
            )
        batch = run.tool_batches[batch_index]
        for item in batch.entries:
            await self._emit(
                lifecycle,
                "message_completed",
                run,
                {
                    "call_id": item.call_id,
                    "message_kind": "tool_result",
                    "agent_label": self._tool_label(run, result.tool_name)
                    if (result := item.buffered_terminal_result) is not None
                    else None,
                    "binding_id": self._tool_binding_id(run, result.tool_name)
                    if (result := item.buffered_terminal_result) is not None
                    else None,
                    "result_text": _result_text(result)
                    if (result := item.buffered_terminal_result) is not None
                    else None,
                    "result_status": result.status
                    if (result := item.buffered_terminal_result) is not None
                    else None,
                },
            )
        closure = _canonical_turn_closure(run, internal_turn_id)
        if closure is None:
            # Other batches can still own a remote or public input wait.
            # Only private decision work may re-enter the model loop.
            if run.status != "running":
                return KernelRunResult(
                    "awaiting_user"
                    if run.status == "awaiting_user"
                    else "waiting_external",
                    run,
                )
            return await self.run(run_id, signal=signal, lifecycle=lifecycle)
        closing_message_id = closure.message_id
        turn_public_ids = list(closure.public_tool_call_ids)
        await self._emit(
            lifecycle,
            "turn_completed",
            run,
            {
                "public_event_id": (
                    f"public:{run.run_id}:{internal_turn_id}:turn_end:completed"
                ),
                "internal_turn_id": internal_turn_id,
                "message_id": closing_message_id,
                "tool_call_ids": turn_public_ids,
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
            command_id=f"public-turn-end:{internal_turn_id}",
        )
        return await self.run(run_id, signal=signal, lifecycle=lifecycle)

    async def _observe_client_question_action(
        self,
        run: OrchestratorRunState,
        batch_index: int,
        entry_index: int,
        observation: ToolObservation,
        *,
        signal: CancellationSignal,
        lifecycle: KernelLifecycle | None,
    ) -> KernelRunResult:
        """Accept a client's pass on for the question its entry holds.

        The entry keeps its suspended state; the checkpoint only records the
        observation and sets the Run running, so the passthrough step can
        surface the question on this same call.
        """
        entry = run.tool_batches[batch_index].entries[entry_index]
        action = observation.outcome
        assert isinstance(action, ClientQuestionAction)
        if entry.interaction_id != action.interaction_id or entry.state not in {
            "input_required",
            "auth_required",
        }:
            raise KernelConflict(
                "client question action targets a question the Run does not hold"
            )
        if observation.observation_id in entry.processed_observation_ids:
            # A replayed pass on: the action is durable. A running Run is
            # driven by its own pass or recovery, never from here.
            if run.status in TERMINAL_RUN_STATUSES:
                return KernelRunResult(_outcome_for_status(run.status), run)
            if run.status in SUSPENDED_RUN_STATUSES:
                return KernelRunResult(
                    "waiting_external"
                    if run.status == "waiting_external"
                    else "awaiting_user",
                    run,
                )
            raise KernelConflict(
                "a replayed client question action does not drive a running Run"
            )
        if entry.held_interaction_id != action.interaction_id:
            raise KernelConflict(
                "client question action targets a question the Run does not hold"
            )
        if run.status in TERMINAL_RUN_STATUSES:
            raise KernelConflict("terminal Run cannot accept a new tool observation")
        if run.status not in SUSPENDED_RUN_STATUSES:
            raise KernelConflict("client question actions require a suspended Run")
        batches = list(run.tool_batches)
        batch = batches[batch_index]
        entries = list(batch.entries)
        entries[entry_index] = entry.model_copy(
            update={
                "processed_observation_ids": [
                    *entry.processed_observation_ids,
                    observation.observation_id,
                ]
            }
        )
        batches[batch_index] = batch.model_copy(update={"entries": entries})
        run = await self._checkpoint_observation(
            run,
            observation,
            updates={"tool_batches": batches, "status": "running"},
        )
        return await self.run(run.run_id, signal=signal, lifecycle=lifecycle)

    async def _observe_held_call(
        self,
        run: OrchestratorRunState,
        batch_index: int,
        entry_index: int,
        observation: ToolObservation,
        *,
        signal: CancellationSignal,
        lifecycle: KernelLifecycle | None,
    ) -> KernelRunResult | ToolObservation:
        """Apply the owner's answer to a call a check rule held.

        Returns the Run's result for an approval or a replayed answer, and for
        a refusal the observation of the refused result, which the caller ends
        the entry with as it ends any call.
        """
        entry = run.tool_batches[batch_index].entries[entry_index]
        held = entry.rule_hold
        answer = observation.outcome
        if held is None:
            raise KernelConflict("held-call answer targets a call that was not held")
        if not isinstance(answer, HeldCallAnswer):
            raise KernelConflict("a held call accepts only the owner's answer")
        assert entry.invocation is not None
        if answer.invocation_id != entry.invocation.invocation_id:
            raise ValueError("held-call answer does not correlate")
        if observation.observation_id in entry.processed_observation_ids:
            # A replayed answer: the decision is already durable. A running
            # Run is never driven from here, since its own pass may still be
            # going; after a crash the recovery watchdog resumes it.
            if run.status in TERMINAL_RUN_STATUSES:
                return KernelRunResult(_outcome_for_status(run.status), run)
            if run.status in SUSPENDED_RUN_STATUSES:
                return KernelRunResult(
                    "awaiting_user"
                    if run.status == "awaiting_user"
                    else "waiting_external",
                    run,
                )
            raise KernelConflict("a replayed answer does not drive a running Run")
        if held.state != "asked":
            raise KernelConflict("held call was already answered")
        if run.status in TERMINAL_RUN_STATUSES:
            raise KernelConflict("terminal Run cannot accept a new tool observation")
        if run.status != "awaiting_user" or entry.state != "input_required":
            raise KernelConflict("held-call answers require a suspended Run")
        if not answer.approved:
            return observation.model_copy(
                update={
                    "outcome": ToolResult(
                        call_id=entry.call_id,
                        tool_name=entry.tool_name,
                        status="rejected",
                        content=[TextPart(text=_AGENT_CALL_REFUSED_TEXT)],
                        artifact_refs=[],
                        error_code=AGENT_CALL_REFUSED,
                        error_message=_AGENT_CALL_REFUSED_TEXT,
                    )
                }
            )
        # Approved: the entry goes back to pending, marked approved, and the
        # Run runs again. The update index is stored with the decision, so a
        # crash before the running update never reuses its event id.
        update_index = entry.public_update_index + 1
        batches = list(run.tool_batches)
        batch = batches[batch_index]
        entries = list(batch.entries)
        entries[entry_index] = entry.model_copy(
            update={
                "state": "pending",
                "rule_hold": held.model_copy(update={"state": "approved"}),
                "processed_observation_ids": [
                    *entry.processed_observation_ids,
                    observation.observation_id,
                ],
                "public_update_index": update_index,
            }
        )
        batches[batch_index] = batch.model_copy(update={"entries": entries})
        run = await self._checkpoint_observation(
            run, observation, updates={"tool_batches": batches, "status": "running"}
        )
        public_call_id = entry.opaque_public_call_id or _opaque_public_call_id(
            run.run_id, entry.call_id
        )
        await self._emit(
            lifecycle,
            "tool_execution_updated",
            run,
            {
                "public_event_id": (
                    f"public:{run.run_id}:{public_call_id}:update:{update_index}"
                ),
                "call_id": entry.call_id,
                "public_call_id": public_call_id,
                "internal_turn_id": _batch_internal_turn_id(batch),
                "tool_name": entry.tool_name,
                "agent_label": self._tool_label(run, entry.tool_name),
                "update_index": update_index,
                "status": "running",
                "partial_result": "",
            },
        )
        return await self.run(run.run_id, signal=signal, lifecycle=lifecycle)

    async def _hold_for_rule_answer(
        self,
        run: OrchestratorRunState,
        batch_index: int,
        entry_index: int,
        call: ToolCall,
        invocation: ToolInvocation,
        assistant: AssistantMessage,
        *,
        rule_id: str | None,
        lifecycle: KernelLifecycle | None,
    ) -> OrchestratorRunState:
        """Hold a new call a check rule asks about until the owner answers.

        The Question is created first, then the entry is written, and only
        then is the tool row started, so a crash or a failed port never leaves
        a started row that no checkpointed entry owns.
        """
        if self.rule_question is None:
            raise KernelConflict("rule question port is not bound")
        interaction_id = self._stable_id(run, "rule-ask", call.call_id)
        try:
            await self.rule_question(
                run=run,
                interaction_id=interaction_id,
                call_id=call.call_id,
                question=self._rule_ask_question(run, call),
            )
        except Exception as exc:
            _kernel_logger.emit(
                E.RULE_ASK_CREATION_FAILED,
                exc=exc,
                run_id=run.run_id,
                conversation_id=run.conversation_id,
                client_request_id=log_id(run.client_request_id),
                call_id=log_id(call.call_id),
                interaction_id=log_id(interaction_id),
            )
            raise
        run = await self._update_entry(
            run,
            batch_index,
            entry_index,
            state="input_required",
            invocation=invocation,
            opaque_public_call_id=_opaque_public_call_id(run.run_id, call.call_id),
            rule_hold=RuleHold(rule_id=rule_id, state="asked"),
            command=f"rule-hold:{call.call_id}",
        )
        await self._emit_held_start(run, call, assistant, lifecycle=lifecycle)
        return run

    async def _emit_held_start(
        self,
        run: OrchestratorRunState,
        call: ToolCall,
        assistant: AssistantMessage,
        *,
        lifecycle: KernelLifecycle | None,
    ) -> None:
        """Start a held call's tool row under a restart-stable event id.

        It is emitted at the hold, again on every pass that meets the held
        entry, and again at dispatch; the store drops each repeat by its id.
        """
        public_call_id = _opaque_public_call_id(run.run_id, call.call_id)
        await self._emit(
            lifecycle,
            "tool_execution_started",
            run,
            {
                "public_event_id": f"public:{run.run_id}:{public_call_id}:start",
                "call_id": call.call_id,
                "public_call_id": public_call_id,
                "internal_turn_id": run.active_internal_turn_id or assistant.message_id,
                "tool_name": call.tool_name,
                "agent_label": self._tool_label(run, call.tool_name),
                "arguments": call.arguments,
            },
        )

    def _rule_ask_question(self, run: OrchestratorRunState, call: ToolCall) -> str:
        """Fixed question text, with the call's task text the owner approves.

        The kernel's notes (a cut task text, the other arguments) come right
        after the question line and before the task text, so nothing in the
        task text can add to them or move them. The text is cut after it is
        sanitized, so a cut never splits a secret before it is masked.
        """
        secrets = self.public_secret_values
        label = self._tool_label(run, call.tool_name) or call.tool_name
        label = _rule_ask_one_line(sanitize_public_text(label, secret_values=secrets))
        lines = [f"Allow this call to {label[:RULE_ASK_LABEL_LIMIT]}?"]
        task = call.arguments.get("task")
        body = ""
        if isinstance(task, str) and task.strip():
            shown, hidden = _rule_ask_visible_text(
                sanitize_public_text(task.strip(), secret_values=secrets)
            )
            # Again, for a secret a hidden character had split.
            shown = sanitize_public_text(shown, secret_values=secrets)
            body = shown[:RULE_ASK_TASK_TEXT_LIMIT]
            if len(shown) > RULE_ASK_TASK_TEXT_LIMIT:
                lines.append(
                    f"The task text is {len(shown):,} characters long; only "
                    f"the first {RULE_ASK_TASK_TEXT_LIMIT:,} are shown below."
                )
            if hidden:
                lines.append(
                    f"The task text has {hidden:,} hidden or control "
                    'characters, shown as "?".'
                )
        else:
            lines.append("The call has no task text.")
        others = sorted(
            _rule_ask_argument_name(name, secrets)
            for name in call.arguments
            if not (name == "task" and body)
        )
        if others:
            named = ", ".join(others[:RULE_ASK_ARGUMENT_NAMES_SHOWN])
            more = len(others) - RULE_ASK_ARGUMENT_NAMES_SHOWN
            if more > 0:
                named = f"{named}, and {more} more"
            lines.append(f"The call also sends these arguments, not shown: {named}.")
        text = "\n".join(lines)
        return f"{text}\n\n{body}" if body else text

    async def _suspend_for_supervisor_input(
        self,
        run: OrchestratorRunState,
        batch_index: int,
        entry_index: int,
        call: ToolCall,
        assistant: AssistantMessage,
    ) -> OrchestratorRunState | None:
        """Create the unified HITL interaction and suspend the ask_user call.

        Returns None after durably rejecting an invalid declaration (the batch
        continues with the preacceptance-failed path). On success the entry is
        ``input_required`` and the batch tail publishes the suspension update
        and the ``awaiting_user`` Run status.
        """
        errors = list(
            Draft202012Validator(
                REQUEST_USER_INPUT_TOOL_DEFINITION.input_schema
            ).iter_errors(call.arguments)
        )
        if errors:
            run = await self._update_entry(
                run,
                batch_index,
                entry_index,
                state="terminal",
                result=_tool_error(
                    call,
                    "invalid_tool_call",
                    "request_user_input arguments failed schema validation",
                ),
                command=f"invalid-ask:{call.call_id}",
            )
            return None
        question = str(call.arguments.get("question") or "").strip()
        choices = _request_user_input_choices(call.arguments)
        if any(_has_ellipsis_placeholder(choice) for choice in choices):
            # A placeholder choice (e.g. "Cloud providers: ...") cannot be
            # selected as a real answer and usually means the model merged
            # several independent questions into one choice list. Reject so
            # the model retries with real answers or omits choices.
            run = await self._update_entry(
                run,
                batch_index,
                entry_index,
                state="terminal",
                result=_tool_error(
                    call,
                    "invalid_tool_call",
                    "request_user_input choices contain placeholder text "
                    "(...). Provide real, mutually exclusive answers or omit "
                    "choices for free-form input.",
                ),
                command=f"invalid-ask-choices:{call.call_id}",
            )
            return None
        waited = run.tool_batches[batch_index].entries[entry_index].rule_deferred
        if not waited and _has_presented_interactions(run):
            # A composed single-question ask is structurally unable to keep an
            # Agent's typed questions separate (the model merges them, e.g.
            # "Please reply with both answers"). While questions are parked for
            # a decision, escalation must go through the verbatim forward tool.
            run = await self._update_entry(
                run,
                batch_index,
                entry_index,
                state="terminal",
                result=_tool_error(
                    call,
                    "invalid_tool_call",
                    _REQUEST_USER_INPUT_PENDING_AGENT_QUESTIONS_ERROR,
                ),
                command=f"invalid-ask-pending-agent:{call.call_id}",
            )
            return None
        interaction_id = self._stable_id(run, "ask", call.call_id)
        assert self.supervisor_hitl is not None
        try:
            await self.supervisor_hitl(
                run=run,
                interaction_id=interaction_id,
                call_id=call.call_id,
                question=question,
                choices=choices,
            )
        except Exception as exc:
            _kernel_logger.emit(
                E.SUPERVISOR_ASK_USER_CREATION_FAILED,
                exc=exc,
                run_id=run.run_id,
                conversation_id=run.conversation_id,
                client_request_id=log_id(run.client_request_id),
                call_id=log_id(call.call_id),
                interaction_id=log_id(interaction_id),
            )
            raise
        invocation = ToolInvocation(
            invocation_id=call.call_id,
            run_id=run.run_id,
            expected_run_version=run.state_version,
            assistant_message_id=assistant.message_id,
            source_index=entry_index,
            causation_id=assistant.message_id,
            idempotency_key=self._stable_id(run, "ask-invocation", call.call_id),
            tool=ResolvedTool(
                definition=REQUEST_USER_INPUT_TOOL_DEFINITION,
                binding=ToolBindingRef(
                    binding_id=f"ask:{run.run_id}:{call.call_id}",
                    binding_digest="structured-ask-user",
                ),
            ),
            arguments=call.arguments,
            deadline_at=run.budget.deadline_at,
        )
        return await self._update_entry(
            run,
            batch_index,
            entry_index,
            state="input_required",
            invocation=invocation,
            opaque_public_call_id=_opaque_public_call_id(run.run_id, call.call_id),
            command=f"ask-user:{call.call_id}",
        )

    async def _suspend_for_surface_forward(
        self,
        run: OrchestratorRunState,
        batch_index: int,
        entry_index: int,
        call: ToolCall,
        assistant: AssistantMessage,
        *,
        lifecycle: KernelLifecycle | None,
    ) -> OrchestratorRunState | None:
        """Publish a parked interaction verbatim and suspend into awaiting_user.

        Returns None after durably rejecting an invalid declaration; later
        surface declarations can still use the unclaimed slot. On success the
        entry is ``input_required`` and points at the parked parent call; the
        user's answer flows through the parent continuation, so
        ``observe_tool`` closes this entry when the parent resolves.
        """
        # The durable selected entry owns this batch's single publication slot.
        # Replaying that entry is permitted; rejected declarations own no slot.
        if any(
            entry.call_id != call.call_id
            and entry.surface_for_call_record_id is not None
            and (entry.state != "terminal" or entry.opaque_public_call_id is not None)
            for entry in run.tool_batches[batch_index].entries
        ):
            await self._update_entry(
                run,
                batch_index,
                entry_index,
                state="terminal",
                result=_tool_error(
                    call,
                    "surface_batch_limit",
                    "Only one Agent interaction may be forwarded per Assistant batch.",
                ),
                command=f"surface-batch-limit:{call.call_id}",
            )
            return None
        surface_definition = _surface_agent_questions_tool_definition(run)
        errors = list(
            Draft202012Validator(surface_definition.input_schema).iter_errors(
                call.arguments
            )
        )
        if errors:
            run = await self._update_entry(
                run,
                batch_index,
                entry_index,
                state="terminal",
                result=_tool_error(
                    call,
                    "invalid_tool_call",
                    "surface_agent_questions arguments failed schema validation",
                ),
                command=f"invalid-surface:{call.call_id}",
            )
            return None
        raw_presentation_id = call.arguments.get("presentation_id")
        presentation_id = (
            str(raw_presentation_id).strip()
            if raw_presentation_id is not None
            else None
        )
        located = _find_presented_entry_by_presentation(run, presentation_id)
        if located is None:
            run = await self._update_entry(
                run,
                batch_index,
                entry_index,
                state="terminal",
                result=_tool_error(
                    call,
                    "surface_target_not_presented",
                    "The Agent interaction to forward is not currently "
                    "awaiting a decision.",
                ),
                command=f"surface-target-missing:{call.call_id}",
            )
            return None
        _pb_index, _pe_index, parked_entry = located
        interaction_id = parked_entry.interaction_id
        parent_call_record_id = parked_entry.suspended_call_record_id
        if interaction_id is None:
            run = await self._update_entry(
                run,
                batch_index,
                entry_index,
                state="terminal",
                result=_tool_error(
                    call,
                    "surface_target_not_presented",
                    "The Agent interaction to forward has no durable target.",
                ),
                command=f"surface-target-no-interaction:{call.call_id}",
            )
            return None
        if parent_call_record_id is None:
            run = await self._update_entry(
                run,
                batch_index,
                entry_index,
                state="terminal",
                result=_tool_error(
                    call,
                    "surface_target_not_presented",
                    "The Agent interaction to forward has no parked call.",
                ),
                command=f"surface-target-no-call:{call.call_id}",
            )
            return None
        if _rule_hold_asked(run.tool_batches[batch_index], other_than=call.call_id):
            # One owner Question at a time: the forward goes out once the held
            # call's answer brings the next pass here.
            return run

        # Fence the exact publication identity before any visibility/event write.
        # Pending is intentional: ambiguous acknowledgements re-enter this same
        # declaration, not the model, after a Kernel/Host restart.
        batches = list(run.tool_batches)
        batch = batches[batch_index]
        entries = list(batch.entries)
        entries[entry_index] = entries[entry_index].model_copy(
            update={
                "suspended_call_record_id": parent_call_record_id,
                "surface_for_call_record_id": parent_call_record_id,
                "presentation_id": _presentation_id(run, parked_entry),
                "interaction_id": interaction_id,
                "interaction_fingerprint": parked_entry.interaction_fingerprint,
                "interaction_questions": parked_entry.interaction_questions,
            }
        )
        batches[batch_index] = batch.model_copy(update={"entries": entries})
        run = await self._checkpoint(
            run,
            updates={"tool_batches": batches},
            command_id=f"surface-target:{call.call_id}",
        )
        try:
            await self.tool_runtime.publish_parked_interaction(
                call_record_id=parent_call_record_id,
                interaction_id=interaction_id,
            )
        except InvalidParkedInteractionTarget:
            await self._update_entry(
                run,
                batch_index,
                entry_index,
                state="terminal",
                result=_tool_error(
                    call,
                    "surface_publication_failed",
                    "The Agent questions could not be published to the user.",
                ),
                command=f"surface-publication-failed:{call.call_id}",
            )
            return None
        public_call_id = _opaque_public_call_id(run.run_id, call.call_id)
        await self._emit(
            lifecycle,
            "tool_execution_started",
            run,
            {
                "public_event_id": f"public:{run.run_id}:{public_call_id}:start",
                "call_id": call.call_id,
                "public_call_id": public_call_id,
                "internal_turn_id": run.active_internal_turn_id or assistant.message_id,
                "tool_name": call.tool_name,
                "agent_label": self._tool_label(run, call.tool_name),
                # presentation_id is private model routing identity and must
                # never enter public lifecycle/SSE/snapshot payloads.
                "arguments": {},
            },
        )
        await self._emit(
            lifecycle,
            "model_decision",
            run,
            {
                "internal_turn_id": run.active_internal_turn_id or assistant.message_id,
                "decision": "forwarded_to_user",
                "agent_label": self._tool_label(run, parked_entry.tool_name)
                or parked_entry.tool_name,
                "question_summary": _interaction_question_summary(
                    parked_entry.interaction_questions
                ),
            },
        )

        return await self._update_entry(
            run,
            batch_index,
            entry_index,
            state="input_required",
            opaque_public_call_id=public_call_id,
            # The round the owner was shown, written only after a successful
            # publish: a refused publication leaves it None.
            surfaced_round=parked_entry.client_question_round,
            command=f"surface-questions:{call.call_id}",
        )

    @staticmethod
    def _tool_binding_id(run: OrchestratorRunState, tool_name: str) -> str | None:
        """Resolve the frozen binding id for a tool name."""
        if run.tool_catalog is None:
            return None
        for entry in run.tool_catalog.entries:
            if entry.definition.name == tool_name:
                return entry.binding.binding_id
        return None

    @staticmethod
    def _tool_label(run: OrchestratorRunState, tool_name: str) -> str | None:
        """Resolve the user-facing agent label for a tool name."""
        if run.tool_catalog is None:
            return None
        for entry in run.tool_catalog.entries:
            if entry.definition.name == tool_name:
                label = entry.definition.label.strip()
                return label or None
        return None

    async def _present_interactions(
        self,
        run: OrchestratorRunState,
        *,
        lifecycle: KernelLifecycle | None,
    ) -> OrchestratorRunState:
        """Surface parked agent interactions to the model as tool_interaction.

        Idempotent by deterministic ``interaction:<call_id>:<fingerprint>``
        message identity. Only canonical Runs use the model-first flow.
        ``interaction_received`` is emitted only on first presentation.
        """
        now = self.clock.now()
        transcript = list(run.transcript)
        batches = list(run.tool_batches)
        newly_presented: list[ToolBatchEntry] = []
        for batch_index, batch in enumerate(batches):
            entries = list(batch.entries)
            changed = False
            for entry_index, entry in enumerate(entries):
                if entry.state not in {"input_required", "auth_required"}:
                    continue
                if entry.presented:
                    continue
                # A surface_agent_questions entry is already user-visible;
                # never re-present it back to the model.
                if entry.surface_for_call_record_id is not None:
                    continue
                if (
                    entry.interaction_id is None
                    or entry.interaction_fingerprint is None
                ):
                    continue
                message_id = (
                    f"interaction:{entry.call_id}:{entry.interaction_fingerprint}"
                )
                presentation_id = _presentation_id(run, entry)
                interaction_message = ToolInteractionMessage(
                    message_id=message_id,
                    call_id=entry.call_id,
                    tool_name=entry.tool_name,
                    presentation_id=presentation_id,
                    interaction_id=entry.interaction_id,
                    interaction_fingerprint=entry.interaction_fingerprint,
                    questions=entry.interaction_questions,
                    artifact_refs=[],
                    agent_label=self._tool_label(run, entry.tool_name),
                    interaction_answers=entry.interaction_answers,
                    created_at=now,
                )
                existing_index = next(
                    (
                        index
                        for index, message in enumerate(transcript)
                        if isinstance(message, ToolInteractionMessage)
                        and message.message_id == message_id
                    ),
                    None,
                )
                if existing_index is None:
                    transcript.append(interaction_message)
                else:
                    # Backfill presentation identity/typed fields for Runs
                    # checkpointed before this contract existed.
                    transcript[existing_index] = interaction_message.model_copy(
                        update={"created_at": transcript[existing_index].created_at}
                    )
                presented_entry = entry.model_copy(
                    update={"presented": True, "presentation_id": presentation_id}
                )
                entries[entry_index] = presented_entry
                newly_presented.append(presented_entry)
                changed = True
            if changed:
                batches[batch_index] = batch.model_copy(update={"entries": entries})
        run = run.model_copy(update={"transcript": transcript, "tool_batches": batches})
        for entry in newly_presented:
            await self._emit(
                lifecycle,
                "model_decision",
                run,
                {
                    "internal_turn_id": run.active_internal_turn_id
                    or entry.assistant_message_id,
                    "decision": "interaction_received",
                    "agent_label": self._tool_label(run, entry.tool_name),
                    "question_summary": _interaction_question_summary(
                        entry.interaction_questions
                    ),
                },
            )
        return run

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
            ):
                continue
            # ask_user entries never pass through tool_runtime.accept, but they
            # carry an opaque public call id from suspension, so their
            # terminal (the user answer as ToolResult) is publishable too.
            if entry.acceptance is None and entry.opaque_public_call_id is None:
                continue
            await self._emit(
                lifecycle,
                "tool_execution_completed",
                run,
                {
                    "public_event_id": (
                        f"public:{run.run_id}:{entry.opaque_public_call_id}:end"
                    ),
                    "call_id": entry.call_id,
                    "public_call_id": entry.opaque_public_call_id
                    or _opaque_public_call_id(run.run_id, entry.call_id),
                    "internal_turn_id": internal_turn_id,
                    "status": result.status,
                    "result_status": result.status,
                    **_result_error_payload(result),
                    "tool_name": entry.tool_name,
                    "agent_label": self._tool_label(run, entry.tool_name),
                    "duration_ms": 0,
                    # The ask_user answer is the user's private input: the
                    # public end event carries no result text.
                    "result_text": (
                        ""
                        if entry.tool_name == REQUEST_USER_INPUT_TOOL_NAME
                        else _result_text(result)
                    ),
                },
            )
            run = await self._update_entry(
                run,
                batch_index,
                entry_index,
                state="terminal",
                result=result,
                public_terminal_emitted=True,
                command=f"public-tool-end:{entry.call_id}",
            )
        return run

    async def _publish_consumed_parent_terminals(
        self,
        run: OrchestratorRunState,
        batch_index: int,
        *,
        lifecycle: KernelLifecycle | None,
    ) -> OrchestratorRunState:
        """Publish Tool ends that a join's three-way consumption checkpointed.

        A model-reply join terminalizes the parked parent entry in an earlier
        batch. Its public ``tool_execution_end`` must precede any ``turn_end``
        whose inventory lists it.
        """

        for other_index in range(len(run.tool_batches)):
            if other_index == batch_index:
                continue
            run = await self._publish_checkpointed_tool_terminals(
                run,
                other_index,
                lifecycle=lifecycle,
                internal_turn_id=_batch_internal_turn_id(run.tool_batches[other_index]),
            )
        return run

    async def _publish_checkpointed_suspensions(
        self,
        run: OrchestratorRunState,
        batch_index: int,
        *,
        lifecycle: KernelLifecycle | None,
        internal_turn_id: str,
    ) -> OrchestratorRunState:
        for entry_index in range(len(run.tool_batches[batch_index].entries)):
            entry = run.tool_batches[batch_index].entries[entry_index]
            if entry.state not in {
                "waiting_external",
                "input_required",
                "auth_required",
            }:
                continue
            update_index = entry.public_update_index + 1
            await self._emit(
                lifecycle,
                "tool_execution_updated",
                run,
                {
                    "public_event_id": (
                        f"public:{run.run_id}:{entry.opaque_public_call_id}:"
                        f"update:{update_index}"
                    ),
                    "call_id": entry.call_id,
                    "public_call_id": entry.opaque_public_call_id
                    or _opaque_public_call_id(run.run_id, entry.call_id),
                    "internal_turn_id": internal_turn_id,
                    "tool_name": entry.tool_name,
                    "agent_label": self._tool_label(run, entry.tool_name),
                    "update_index": update_index,
                    "status": "suspended",
                    "partial_result": "",
                },
            )
            run = await self._update_entry(
                run,
                batch_index,
                entry_index,
                state=entry.state,
                invocation=entry.invocation,
                acceptance=entry.acceptance,
                opaque_public_call_id=entry.opaque_public_call_id,
                result=entry.buffered_terminal_result,
                public_update_index=update_index,
                command=f"public-tool-suspended:{entry.call_id}:{update_index}",
            )
        return run

    async def _ensure_tool_batch(
        self, run: OrchestratorRunState, assistant: AssistantMessage
    ) -> OrchestratorRunState:
        existing = next(
            (
                batch
                for batch in run.tool_batches
                if batch.assistant_message_id == assistant.message_id
            ),
            None,
        )
        if existing is not None:
            return run
        call_ids = {call.call_id for call in assistant.tool_calls}
        if not call_ids:
            raise KernelConflict("tool batch reconstruction is inconsistent")
        unresolved = unresolved_call_ids(run.transcript)
        presented_call_ids = {
            message.call_id
            for message in run.transcript
            if isinstance(message, ToolInteractionMessage)
        }
        if not call_ids.issubset(unresolved | presented_call_ids):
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

    async def _execute_tool_batch(  # noqa: C901
        self,
        run: OrchestratorRunState,
        assistant: AssistantMessage,
        signal: CancellationSignal,
        *,
        lifecycle: KernelLifecycle | None = None,
    ) -> KernelRunResult | Literal["retry", "decide"] | None:
        batch_index = next(
            (
                index
                for index, item in enumerate(run.tool_batches)
                if item.assistant_message_id == assistant.message_id
                and not item.results_flushed
            ),
            None,
        )
        if batch_index is None:
            run = await self._ensure_tool_batch(run, assistant)
            batch_index = next(
                index
                for index, item in enumerate(run.tool_batches)
                if item.assistant_message_id == assistant.message_id
                and not item.results_flushed
            )
        executable: list[tuple[ToolCall, ToolInvocation, ToolAcceptance]] = []
        join_calls: dict[str, tuple[ToolInvocation, str]] = {}
        join_outcomes: dict[str, ToolResult | ToolSuspension] = {}
        preacceptance_failed = False
        recoverable_declaration_failed = False
        fatal_preacceptance_failed = False
        for call in assistant.tool_calls:
            # A Stop may have ended the Run since the last call was accepted.
            # Its ending marks every entry terminal, so the loop would skip
            # the later calls and dispatch the accepted ones; stop instead.
            run = _not_ended(await self._load(run.run_id))
            batch = run.tool_batches[batch_index]
            entry_index = next(
                index
                for index, entry in enumerate(batch.entries)
                if entry.call_id == call.call_id
            )
            entry = batch.entries[entry_index]
            if (
                entry.state == "terminal"
                and entry.acceptance is None
                and entry.buffered_terminal_result is not None
            ):
                error_code = entry.buffered_terminal_result.error_code
                if (
                    error_code == "invalid_tool_call"
                    and entry.tool_name != SURFACE_AGENT_QUESTIONS_TOOL_NAME
                ):
                    recoverable_declaration_failed = True
                    preacceptance_failed = True
                elif entry.denied_by_rule:
                    recoverable_declaration_failed = True
                elif error_code == "acceptance_failed":
                    fatal_preacceptance_failed = True
                    preacceptance_failed = True
                elif error_code == "skipped_due_to_prior_rejection":
                    preacceptance_failed = True
            if preacceptance_failed and entry.state == "pending":
                run = await self._update_entry(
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
            # Model-first join entries are checkpointed without an acceptance
            # (join dispatch never passes through ToolRuntime.accept). On
            # re-entry — restart mid-join ("accepted") or after a recoverable
            # dispatch suspension ("waiting_external") — re-dispatch the SAME
            # invocation; the runtime's replay dedup (already_joined +
            # deterministic command id) makes this idempotent.
            if (
                entry.state in {"accepted", "waiting_external"}
                and entry.invocation is not None
                and entry.acceptance is None
            ):
                join_target = entry.suspended_call_record_id or (
                    _find_join_target(run, entry.tool_name)
                )
                if join_target is None:
                    run = await self._update_entry(
                        run,
                        batch_index,
                        entry_index,
                        state="terminal",
                        invocation=entry.invocation,
                        result=_tool_error(
                            call,
                            "join_target_missing",
                            "The Agent interaction this reply targeted is no "
                            "longer active.",
                        ),
                        command=f"join-target-missing:{entry.call_id}",
                    )
                    continue
                join_calls[entry.call_id] = (entry.invocation, join_target)
                continue
            if (
                entry.state == "input_required"
                and entry.rule_hold is not None
                and entry.rule_hold.state == "asked"
            ):
                # Heal a crash between the hold's checkpoint and its start.
                await self._emit_held_start(run, call, assistant, lifecycle=lifecycle)
                continue
            if entry.state in {
                "terminal",
                "waiting_external",
                "input_required",
                "auth_required",
            }:
                continue
            if (
                entry.state == "pending"
                and call.tool_name == REQUEST_USER_INPUT_TOOL_NAME
            ):
                if self.supervisor_hitl is None:
                    raise KernelConflict("supervisor HITL port is not bound")
                # Validate before publishing: only valid declarations get a
                # public tool entry, so rejected ask_user calls leave no open
                # tool row behind (the fold must never see a phantom
                # "running" ask that never suspends).
                declaration_errors = list(
                    Draft202012Validator(
                        REQUEST_USER_INPUT_TOOL_DEFINITION.input_schema
                    ).iter_errors(call.arguments)
                )
                has_placeholder_choice = any(
                    _has_ellipsis_placeholder(choice)
                    for choice in _request_user_input_choices(call.arguments)
                )
                # A call that waited was checked when it first came here; an
                # Agent question presented since then does not refuse it.
                has_pending_agent_questions = (
                    not entry.rule_deferred and _has_presented_interactions(run)
                )
                declaration_valid = (
                    not declaration_errors
                    and not has_placeholder_choice
                    and not has_pending_agent_questions
                )
                if declaration_valid and _owner_question_open(
                    run.tool_batches[batch_index], other_than=call.call_id
                ):
                    # One owner Question at a time: this one is asked once the
                    # open Question's answer brings the next pass here.
                    if not entry.rule_deferred:
                        run = await self._update_entry(
                            run,
                            batch_index,
                            entry_index,
                            state="pending",
                            rule_deferred=True,
                            command=f"rule-deferred:{call.call_id}",
                        )
                    continue
                if declaration_valid:
                    # The ask_user call never enters the tool-runtime dispatch
                    # loop, so publish its tool_execution_started here to
                    # satisfy the public protocol contract
                    # (tool_execution_update must extend an existing tool
                    # entry). The deterministic public_event_id collapses
                    # replays onto the original room event at append time.
                    public_call_id = _opaque_public_call_id(run.run_id, call.call_id)
                    await self._emit(
                        lifecycle,
                        "tool_execution_started",
                        run,
                        {
                            "public_event_id": (
                                f"public:{run.run_id}:{public_call_id}:start"
                            ),
                            "call_id": call.call_id,
                            "public_call_id": public_call_id,
                            "internal_turn_id": (
                                run.active_internal_turn_id or assistant.message_id
                            ),
                            "tool_name": call.tool_name,
                            "agent_label": self._tool_label(run, call.tool_name),
                            "arguments": call.arguments,
                        },
                    )
                suspended = await self._suspend_for_supervisor_input(
                    run,
                    batch_index,
                    entry_index,
                    call,
                    assistant,
                )
                if suspended is None:
                    preacceptance_failed = True
                    recoverable_declaration_failed = True
                    continue
                run = suspended
                if run.consecutive_model_joins:
                    run = await self._checkpoint(
                        run,
                        updates={"consecutive_model_joins": 0},
                        command_id=f"join-reset-ask:{call.call_id}",
                    )
                continue
            if (
                entry.state == "pending"
                and call.tool_name == SURFACE_AGENT_QUESTIONS_TOOL_NAME
            ):
                surface = await self._suspend_for_surface_forward(
                    run,
                    batch_index,
                    entry_index,
                    call,
                    assistant,
                    lifecycle=lifecycle,
                )
                if surface is None:
                    recoverable_declaration_failed = True
                    continue
                run = surface
                continue
            if entry.state in {"accepted", "executing"}:
                if entry.invocation is None or entry.acceptance is None:
                    raise KernelConflict("accepted tool entry is incomplete")
                if entry.opaque_public_call_id is None:
                    run = await self._update_entry(
                        run,
                        batch_index,
                        entry_index,
                        state=entry.state,
                        invocation=entry.invocation,
                        acceptance=entry.acceptance,
                        opaque_public_call_id=_opaque_public_call_id(
                            run.run_id, entry.call_id
                        ),
                        command=f"repair-public-call-id:{entry.call_id}",
                    )
                    entry = run.tool_batches[batch_index].entries[entry_index]
                executable.append((call, entry.invocation, entry.acceptance))
                continue
            if entry.state != "pending":
                raise KernelConflict(
                    f"unsupported recoverable tool state {entry.state}"
                )
            try:
                resolved = self.tool_catalog.resolve(run, call.tool_name)
            except KeyError:
                run = await self._update_entry(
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
                preacceptance_failed = True
                recoverable_declaration_failed = True
                continue
            errors = list(
                Draft202012Validator(resolved.definition.input_schema).iter_errors(
                    call.arguments
                )
            )
            if errors:
                run = await self._update_entry(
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
                preacceptance_failed = True
                recoverable_declaration_failed = True
                continue
            try:
                self.budget_policy.before_tool_call(
                    run.budget, run.profile, now=self.clock.now()
                )
            except BudgetExceeded as exc:
                if exc.reason != "tool_calls":
                    return await self._terminate(
                        run, status="budget_exhausted", reason=exc.reason
                    )
                # A unit this entry already reserved before a restart covers
                # it; only the count check is skipped, never the deadline.
                if not entry.budget_reserved:
                    run = await self._update_entry(
                        run,
                        batch_index,
                        entry_index,
                        state="terminal",
                        result=_tool_error(
                            call, "tool_call_budget_exhausted", exc.reason
                        ),
                        command=f"tool-budget-exhausted:{call.call_id}",
                    )
                    continue
            if not entry.budget_reserved:
                run = await self._reserve_tool_budget(
                    run,
                    batch_index,
                    entry_index,
                    command=(
                        f"tool-budget-reserve:{assistant.message_id}:{call.call_id}"
                    ),
                )
            invocation = ToolInvocation(
                invocation_id=call.call_id,
                run_id=run.run_id,
                expected_run_version=run.state_version,
                assistant_message_id=assistant.message_id,
                source_index=entry_index,
                causation_id=assistant.message_id,
                idempotency_key=self._stable_id(
                    run,
                    "tool",
                    assistant.message_id,
                    call.call_id,
                    entry_index,
                    resolved.binding.binding_digest,
                ),
                tool=resolved,
                arguments=call.arguments,
                deadline_at=run.budget.deadline_at,
            )
            # An approved held call is the new call the owner approved, and a
            # call that waited for the rule is a new call too; neither turns
            # into a reply to another parked call of the same Agent.
            held_approved = (
                entry.rule_hold is not None and entry.rule_hold.state == "approved"
            )
            # Model-first join routing: a re-invocation of the same agent+skill
            # while a presented interaction is parked continues the existing
            # task instead of opening a new one.
            join_target = (
                None
                if held_approved or entry.rule_deferred
                else _find_join_target(run, call.tool_name)
            )
            if join_target is not None:
                if run.consecutive_model_joins >= MAX_CONSECUTIVE_MODEL_JOINS:
                    run = await self._update_entry(
                        run,
                        batch_index,
                        entry_index,
                        state="terminal",
                        invocation=invocation,
                        result=_tool_error(
                            call,
                            "auto_reply_limit_reached",
                            "The platform will not keep auto-replying to "
                            "Agents. Ask the user or conclude from evidence.",
                        ),
                        command=f"join-limit:{call.call_id}",
                    )
                    await self._emit(
                        lifecycle,
                        "model_decision",
                        run,
                        {
                            "internal_turn_id": run.active_internal_turn_id
                            or assistant.message_id,
                            "decision": "no_progress",
                            "agent_label": self._tool_label(run, call.tool_name),
                            "question_summary": _interaction_question_summary(
                                _parked_interaction_questions(run, join_target)
                            ),
                            "reason": "auto_reply_limit_reached",
                        },
                    )
                    recoverable_declaration_failed = True
                    continue
                run = await self._checkpoint(
                    run,
                    updates={
                        "consecutive_model_joins": run.consecutive_model_joins + 1
                    },
                    command_id=f"join-count:{call.call_id}",
                )
                run = await self._update_entry(
                    run,
                    batch_index,
                    entry_index,
                    state="accepted",
                    invocation=invocation,
                    opaque_public_call_id=_opaque_public_call_id(
                        run.run_id, call.call_id
                    ),
                    command=f"accepted-join:{call.call_id}",
                )
                join_calls[call.call_id] = (invocation, join_target)
                continue
            try:
                acceptance = (
                    await self.tool_runtime.accept(invocation, rule_approved=True)
                    if held_approved
                    else await self.tool_runtime.accept(invocation)
                )
                if (
                    acceptance.invocation_id != invocation.invocation_id
                    or acceptance.idempotency_key != invocation.idempotency_key
                ):
                    raise ValueError("tool acceptance does not correlate")
            except AgentCallDenied as denied:
                # A check rule refused this new call. It is not a fault of the
                # Run: the refusal returns to the model (Room chat), or ends a
                # passthrough Run as denied. Its budget unit stays spent, which
                # bounds a model that keeps calling a denied agent.
                # The rule and the refused entry are written together, so a
                # restart never finds one without the other.
                run = await self._update_entry(
                    run,
                    batch_index,
                    entry_index,
                    state="terminal",
                    invocation=invocation,
                    result=_tool_error(
                        call, AGENT_CALL_DENIED, _AGENT_CALL_DENIED_TEXT
                    ),
                    command=f"call-denied:{call.call_id}",
                    denied_by_rule=True,
                    run_updates={"denied_rule_id": denied.rule_id},
                )
                recoverable_declaration_failed = True
                continue
            except AgentCallNeedsAnswer as needs:
                if held_approved:
                    # The owner already answered; asking again would loop.
                    run = await self._update_entry(
                        run,
                        batch_index,
                        entry_index,
                        state="terminal",
                        invocation=invocation,
                        result=_tool_error(
                            call,
                            "acceptance_failed",
                            "an approved call was held again",
                        ),
                        command=f"acceptance-failed:{call.call_id}",
                    )
                    preacceptance_failed = True
                    fatal_preacceptance_failed = True
                    continue
                if _owner_question_open(
                    run.tool_batches[batch_index], other_than=call.call_id
                ):
                    # One owner Question at a time: the rule asks about this
                    # call once the open Question is answered.
                    if not entry.rule_deferred:
                        run = await self._update_entry(
                            run,
                            batch_index,
                            entry_index,
                            state="pending",
                            rule_deferred=True,
                            command=f"rule-deferred:{call.call_id}",
                        )
                    continue
                run = await self._hold_for_rule_answer(
                    run,
                    batch_index,
                    entry_index,
                    call,
                    invocation,
                    assistant,
                    rule_id=needs.rule_id,
                    lifecycle=lifecycle,
                )
                continue
            except Exception as exc:
                run = await self._update_entry(
                    run,
                    batch_index,
                    entry_index,
                    state="terminal",
                    invocation=invocation,
                    result=_tool_error(call, "acceptance_failed", str(exc)),
                    command=f"acceptance-failed:{call.call_id}",
                )
                preacceptance_failed = True
                fatal_preacceptance_failed = True
                continue
            run = await self._update_entry(
                run,
                batch_index,
                entry_index,
                state="accepted",
                invocation=invocation,
                acceptance=acceptance,
                opaque_public_call_id=_opaque_public_call_id(run.run_id, call.call_id),
                command=f"accepted-tool:{call.call_id}",
            )
            if run.consecutive_model_joins:
                run = await self._checkpoint(
                    run,
                    updates={"consecutive_model_joins": 0},
                    command_id=f"join-reset:{call.call_id}",
                )
            executable.append((call, invocation, acceptance))

        if executable or join_calls:
            # A Stop may have ended the Run after the last acceptance.
            run = _not_ended(await self._load(run.run_id))
        # A held call's row was started at the hold, under its own event id;
        # its dispatch start repeats that id so the store drops it.
        held_call_ids = {
            item.call_id
            for item in run.tool_batches[batch_index].entries
            if item.rule_hold is not None
        }
        sequential = run.profile.tool_execution == "sequential" or any(
            item[1].tool.definition.execution_mode == "sequential"
            for item in executable
        )
        outcomes: list[tuple[str, ToolResult | ToolSuspension]] = []
        if sequential:
            for call, invocation, acceptance in executable:
                if outcomes:
                    # A cancel may have ended the Run during the last call.
                    _not_ended(
                        await self._load(run.run_id),
                        _late_outcomes(assistant, outcomes),
                    )
                await self._emit(
                    lifecycle,
                    "tool_execution_started",
                    run,
                    {
                        **self._held_start_id(run, call, held_call_ids),
                        "call_id": call.call_id,
                        "public_call_id": _opaque_public_call_id(
                            run.run_id, call.call_id
                        ),
                        "internal_turn_id": run.active_internal_turn_id
                        or assistant.message_id,
                        "tool_name": call.tool_name,
                        "agent_label": self._tool_label(run, call.tool_name),
                        "arguments": call.arguments,
                    },
                )
                outcome = await self._execute_one(invocation, acceptance, signal=signal)
                outcomes.append((call.call_id, outcome))
        else:
            semaphore = asyncio.Semaphore(run.profile.max_parallel_calls)
            returned: list[str] = []

            async def execute_bounded(
                call: ToolCall,
                invocation: ToolInvocation,
                acceptance: ToolAcceptance,
            ) -> ToolResult | ToolSuspension | None:
                async with semaphore:
                    if returned and (
                        (await self._load(run.run_id)).status in TERMINAL_RUN_STATUSES
                    ):
                        # A cancel ended the Run while this call waited.
                        return None
                    await self._emit(
                        lifecycle,
                        "tool_execution_started",
                        run,
                        {
                            **self._held_start_id(run, call, held_call_ids),
                            "call_id": call.call_id,
                            "public_call_id": _opaque_public_call_id(
                                run.run_id, call.call_id
                            ),
                            "internal_turn_id": run.active_internal_turn_id
                            or assistant.message_id,
                            "tool_name": call.tool_name,
                            "agent_label": self._tool_label(run, call.tool_name),
                            "arguments": call.arguments,
                        },
                    )
                    outcome = await self._execute_one(
                        invocation, acceptance, signal=signal
                    )
                    returned.append(call.call_id)
                    return outcome

            values = await asyncio.gather(
                *(
                    execute_bounded(call, invocation, acceptance)
                    for call, invocation, acceptance in executable
                )
            )
            outcomes = [
                (call.call_id, outcome)
                for (call, _, _), outcome in zip(executable, values, strict=True)
                # A skipped call saw the Run ended; the reload below stops.
                if outcome is not None
            ]

        # Model-first join continuations execute after ordinary dispatch; each
        # join blocks until the Agent responds on the existing task/context.
        for call in assistant.tool_calls:
            if call.call_id not in join_calls:
                continue
            if outcomes:
                # A cancel may have ended the Run during an earlier call.
                _not_ended(
                    await self._load(run.run_id), _late_outcomes(assistant, outcomes)
                )
            invocation, parent_call_record_id = join_calls[call.call_id]
            await self._emit(
                lifecycle,
                "tool_execution_started",
                run,
                {
                    "call_id": call.call_id,
                    "public_call_id": _opaque_public_call_id(run.run_id, call.call_id),
                    "internal_turn_id": run.active_internal_turn_id
                    or assistant.message_id,
                    "tool_name": call.tool_name,
                    "agent_label": self._tool_label(run, call.tool_name),
                    "arguments": call.arguments,
                },
            )
            questions = _parked_interaction_questions(run, parent_call_record_id)
            await self._emit(
                lifecycle,
                "model_decision",
                run,
                {
                    "internal_turn_id": run.active_internal_turn_id
                    or assistant.message_id,
                    "decision": "answered_from_context",
                    "agent_label": self._tool_label(run, call.tool_name)
                    or call.tool_name,
                    "question_summary": _interaction_question_summary(questions),
                    "source_summary": "from earlier messages and attachments",
                },
            )
            # Bounded re-dispatch: a recoverable transport suspension carries
            # the parent call identity and parked-interaction metadata. Retry
            # the same idempotent command instead of stalling in
            # waiting_external; exhaust with a diagnostic failure so the model
            # can decide (e.g. request_user_input) on the next turn.
            outcome: ToolResult | ToolSuspension
            retries = 0
            while True:
                try:
                    outcome = await self.tool_runtime.dispatch_model_reply(
                        invocation,
                        parent_call_record_id=parent_call_record_id,
                        interaction_fingerprint=None,
                        signal=signal,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    outcome = ToolResult(
                        call_id=invocation.invocation_id,
                        tool_name=invocation.tool.definition.name,
                        status="failed",
                        content=[],
                        artifact_refs=[],
                        error_code="tool_execution_failed",
                        error_message=str(exc)[:500],
                    )
                    break
                if not isinstance(outcome, ToolSuspension):
                    break
                if outcome.status != "waiting_external":
                    break
                if outcome.delivery_state == "accepted":
                    # The Agent acknowledged the reply and is still working. The
                    # response observation arrives asynchronously on the parent
                    # call and is translated to this join invocation. Re-sending
                    # would duplicate a delivered message; keep the entry in
                    # waiting_external and let the observation complete it.
                    break
                # transport_uncertain (or a legacy suspension without the
                # discriminator): the idempotent command is safe to re-dispatch.
                retries += 1
                if retries >= MAX_JOIN_DISPATCH_RETRIES:
                    outcome = ToolResult(
                        call_id=invocation.invocation_id,
                        tool_name=invocation.tool.definition.name,
                        status="failed",
                        content=[],
                        artifact_refs=[],
                        error_code="model_reply_dispatch_failed",
                        error_message=(
                            "The platform could not deliver the reply to the "
                            "Agent after repeated attempts."
                        ),
                    )
                    break
                await asyncio.sleep(JOIN_DISPATCH_RETRY_BACKOFF_SECONDS)
            if (
                isinstance(outcome, ToolResult)
                and outcome.error_code == "auto_reply_limit_reached"
            ):
                await self._emit(
                    lifecycle,
                    "model_decision",
                    run,
                    {
                        "internal_turn_id": run.active_internal_turn_id
                        or assistant.message_id,
                        "decision": "no_progress",
                        "agent_label": self._tool_label(run, call.tool_name),
                        "question_summary": _interaction_question_summary(questions),
                        "reason": "auto_reply_limit_reached",
                    },
                )
            outcomes.append((call.call_id, outcome))
            join_outcomes[parent_call_record_id] = outcome

        run = _not_ended(
            await self._load(run.run_id), _late_outcomes(assistant, outcomes)
        )
        batch = run.tool_batches[batch_index]
        entries = list(batch.entries)
        for call_id, outcome in outcomes:
            index = next(i for i, item in enumerate(entries) if item.call_id == call_id)
            entry = entries[index]
            if isinstance(outcome, ToolResult):
                call = next(
                    item for item in assistant.tool_calls if item.call_id == call_id
                )
                validate_tool_result_correlation(call, outcome)
                entries[index] = entry.model_copy(
                    update={"state": "terminal", "buffered_terminal_result": outcome}
                )
            else:
                entries[index] = entry.model_copy(
                    update={
                        "state": outcome.status,
                        "suspended_call_record_id": outcome.call_record_id,
                        "interaction_id": outcome.interaction_id,
                        "interaction_fingerprint": outcome.interaction_fingerprint,
                        "interaction_questions": outcome.questions,
                    }
                )
        batch = batch.model_copy(update={"entries": entries})
        batches = list(run.tool_batches)
        batches[batch_index] = batch
        # Three-way consumption: a join terminal result also closes every other
        # presented entry parked on the same parent call.
        for parent_call_record_id, join_outcome in join_outcomes.items():
            if not isinstance(join_outcome, ToolResult):
                continue
            if join_outcome.error_code in _JOIN_FAILURE_ERROR_CODES:
                # A failed join (dispatch failed, limit reached, invalid target)
                # does not resolve the Agent's question. Leave the parked parent
                # entries eligible for request_user_input / a user answer /
                # abandon so the runtime parent call and the Run stay consistent.
                continue
            for other_index, other_batch in enumerate(list(batches)):
                other_entries = list(other_batch.entries)
                changed = False
                for other_entry_index, other_entry in enumerate(other_entries):
                    if (
                        other_entry.suspended_call_record_id == parent_call_record_id
                        and other_entry.state in {"input_required", "auth_required"}
                    ):
                        other_entries[other_entry_index] = other_entry.model_copy(
                            update={
                                "state": "terminal",
                                "buffered_terminal_result": join_outcome.model_copy(
                                    update={"call_id": other_entry.call_id}
                                ),
                            }
                        )
                        changed = True
                if changed:
                    batches[other_index] = other_batch.model_copy(
                        update={"entries": other_entries}
                    )
        artifact_refs = _merge_artifact_refs(
            run.artifact_refs,
            [outcome for _, outcome in outcomes if isinstance(outcome, ToolResult)],
        )
        # Three-way consumption may have closed a parked entry in the SAME
        # batch; re-read it before flushing so its terminal result is honored.
        batch = batches[batch_index]
        transcript, batch = _flush_batch(run.transcript, batch, self.clock.now())
        batches[batch_index] = batch
        # Flush any other batch fully terminalized by three-way consumption so
        # its call ids resolve in the model context before the next turn.
        for flush_index, flush_batch in enumerate(list(batches)):
            if flush_index == batch_index or flush_batch.results_flushed:
                continue
            if not all(entry.state == "terminal" for entry in flush_batch.entries):
                continue
            transcript, flushed = _flush_batch(
                transcript, flush_batch, self.clock.now()
            )
            batches[flush_index] = flushed
        if fatal_preacceptance_failed and not batch.results_flushed:
            # A fatal local declaration invalidates the whole Run even when a
            # sibling is parked. Checkpoint the mixed batch, then delegate all
            # descendant Tool/interaction closure and the single full-inventory
            # turn_end to the canonical terminalizer.
            run = await self._checkpoint(
                run,
                updates={
                    "tool_batches": batches,
                    "transcript": transcript,
                    "artifact_refs": artifact_refs,
                },
                command_id=f"fatal-mixed-tool-batch:{assistant.message_id}",
            )
            return await self._terminate(run, status="failed", reason="tool_failure")
        if batch.results_flushed:
            run = await self._checkpoint(
                run,
                updates={
                    "tool_batches": batches,
                    "transcript": transcript,
                    "artifact_refs": artifact_refs,
                },
                command_id=f"complete-tool-batch:{assistant.message_id}",
            )
            run = await self._publish_checkpointed_tool_terminals(
                run,
                batch_index,
                lifecycle=lifecycle,
                internal_turn_id=run.active_internal_turn_id or assistant.message_id,
            )
            run = await self._publish_consumed_parent_terminals(
                run, batch_index, lifecycle=lifecycle
            )
            batch = run.tool_batches[batch_index]
            for entry in batch.entries:
                await self._emit(
                    lifecycle,
                    "message_completed",
                    run,
                    {
                        "call_id": entry.call_id,
                        "message_kind": "tool_result",
                        "agent_label": self._tool_label(
                            run, entry.buffered_terminal_result.tool_name
                        )
                        if entry.buffered_terminal_result is not None
                        else None,
                    },
                )
            if fatal_preacceptance_failed:
                # Terminalization owns descendant closure. Do not manufacture
                # an early turn_end here: _close_active_attempt first closes
                # every accepted/suspended Tool row, then emits one complete
                # ordered turn inventory.
                return await self._terminate(
                    run, status="failed", reason="tool_failure"
                )
            if recoverable_declaration_failed:
                turn_id = run.active_internal_turn_id or assistant.message_id
                closure = _canonical_turn_closure(run, turn_id)
                if closure is None:
                    # A parked parent from an earlier batch still owns this
                    # internal turn. Keep the turn open and return the local
                    # diagnostic to the model for an in-turn retry.
                    return "retry"
                closing_message_id = closure.message_id
                public_ids = list(closure.public_tool_call_ids)
                await self._emit(
                    lifecycle,
                    "turn_completed",
                    run,
                    {
                        "internal_turn_id": turn_id,
                        "message_id": closing_message_id,
                        "tool_call_ids": public_ids,
                        "status": "error",
                    },
                )
                await self._emit_declaration_retry(run, turn_id, lifecycle)
                run = await self._checkpoint(
                    run,
                    updates={
                        "active_internal_turn_id": None,
                        "active_assistant_message_id": None,
                        "active_attempt": None,
                    },
                    command_id=f"public-turn-error:{assistant.message_id}",
                )
                # A model-authored declaration can be incompatible with the
                # frozen Agent Card schema even though the Agent itself is
                # healthy. Its durable ToolResult becomes a bounded diagnostic
                # observation on the next model turn. Local rejection does not
                # consume Agent-call budget or manufacture a public Tool row.
                return "retry"
            return None
        status = _wait_status(batch)
        if _only_model_decision_remains(
            run.model_copy(update={"tool_batches": batches}), batch
        ):
            # The batch's other calls ended beside an Agent question already
            # presented to the model: the model decides next, nobody else.
            status = "running"
        run = await self._checkpoint(
            run,
            updates={
                "tool_batches": batches,
                "status": status,
                "artifact_refs": artifact_refs,
                "transcript": transcript,
            },
            # Each pass that follows an owner's answer writes its own
            # suspension; a fixed id would replay the first and drop this one.
            # Batches without an answered Question keep the plain id.
            command_id=(
                f"suspend-tool-batch:{assistant.message_id}"
                + (
                    f":{answered}"
                    if (answered := _answered_question_count(batch))
                    else ""
                )
            ),
        )
        run = await self._publish_checkpointed_tool_terminals(
            run,
            batch_index,
            lifecycle=lifecycle,
            internal_turn_id=run.active_internal_turn_id or assistant.message_id,
        )
        run = await self._publish_consumed_parent_terminals(
            run, batch_index, lifecycle=lifecycle
        )
        run = await self._publish_checkpointed_suspensions(
            run,
            batch_index,
            lifecycle=lifecycle,
            internal_turn_id=run.active_internal_turn_id or assistant.message_id,
        )
        if status == "running":
            return "decide"
        if _has_visible_input(run) or not _has_presentable_interactions(run):
            return KernelRunResult(
                "awaiting_user" if status == "awaiting_user" else "waiting_external",
                run,
            )
        # Canonical model-first HITL: present parked agent interactions to the
        # model as tool_interaction messages instead of suspending the Run into
        # awaiting_user. The same internal turn continues with the decision.
        run = await self._present_interactions(run, lifecycle=lifecycle)
        # While another Agent still works, the Run waits on it; the model
        # decides once only private decisions remain (observe_tool re-enters
        # for presented questions then).
        working = _has_working_call(run.tool_batches)
        run = await self._checkpoint(
            run,
            updates={
                "status": "waiting_external" if working else "running",
                "tool_batches": run.tool_batches,
                "transcript": run.transcript,
            },
            command_id=f"present-interactions:{assistant.message_id}",
        )
        if working:
            return KernelRunResult("waiting_external", run)
        return "decide"

    async def _emit_declaration_retry(
        self,
        run: OrchestratorRunState,
        turn_id: str,
        lifecycle: KernelLifecycle | None,
    ) -> None:
        """Record that the model is called again after a rejected declaration.

        The turn closed as an error and the model reads the refusal on a new
        turn. The Room records that as a retry of the failed turn, which a
        completed settlement requires of every earlier error turn. A
        passthrough Run ends instead, so it gets no retry.
        """
        if run.profile.profile_id == "passthrough":
            return
        await self._emit(
            lifecycle,
            "model_retry_scheduled",
            run,
            {
                "public_event_id": f"public:{run.run_id}:{turn_id}:retry:tool_failure",
                "internal_turn_id": turn_id,
                "attempt": 2,
                "error_class": "tool_failure",
                "retry_delay_ms": 0,
            },
        )

    @staticmethod
    def _held_start_id(
        run: OrchestratorRunState, call: ToolCall, held_call_ids: set[str]
    ) -> dict[str, object]:
        if call.call_id not in held_call_ids:
            return {}
        public_call_id = _opaque_public_call_id(run.run_id, call.call_id)
        return {"public_event_id": f"public:{run.run_id}:{public_call_id}:start"}

    async def _execute_one(
        self,
        invocation: ToolInvocation,
        acceptance: ToolAcceptance,
        *,
        signal: CancellationSignal,
    ) -> ToolResult | ToolSuspension:
        if (
            acceptance.invocation_id != invocation.invocation_id
            or acceptance.idempotency_key != invocation.idempotency_key
        ):
            return ToolResult(
                call_id=invocation.invocation_id,
                tool_name=invocation.tool.definition.name,
                status="rejected",
                content=[],
                artifact_refs=[],
                error_code="acceptance_mismatch",
                error_message="tool acceptance does not correlate",
            )
        try:
            return await self.tool_runtime.execute(
                invocation, acceptance, signal=signal
            )
        except (asyncio.CancelledError, ClientCancellationRequested):
            raise
        except Exception as exc:
            return ToolResult(
                call_id=invocation.invocation_id,
                tool_name=invocation.tool.definition.name,
                status="failed",
                content=[],
                artifact_refs=[],
                error_code="tool_execution_failed",
                error_message=str(exc)[:500],
            )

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
            run,
            updates=updates,
            command_id=f"assistant:{assistant.message_id}",
        )

    async def _reserve_model_retry(
        self, run: OrchestratorRunState
    ) -> OrchestratorRunState | KernelRunResult:
        """Reserve one reschedule per unsuccessful durable provider invocation.

        Attempt identity survives clearing the canonical active pointers. A
        committed Assistant distinguishes a successful model turn from a retry;
        compaction attempts have no Assistant identity and are not reschedules.
        The reservation key shares BudgetPolicy's idempotent attempt ledger with
        Gateway retries, but is not a second charge for the next attempt 1.
        """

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
        if (
            run.active_internal_turn_id is None
            and self.canonical_event_reader is not None
        ):
            # Closure can commit immediately before the retry append crashes.
            # The budget identity still owns the closed Turn, even though the
            # advisory active pointers no longer identify it.
            turn_id = invocation_key.split(":", 1)[0]
            records = await self.canonical_event_reader(run.conversation_id, run.run_id)
            kinds = {
                data.get("type")
                for record in records
                if isinstance(data := record.get("payload_public"), dict)
                and data.get("run_id") == run.run_id
                and isinstance(payload := data.get("payload"), dict)
                and payload.get("internal_turn_id") == turn_id
            }
            if "turn_end" in kinds and "retry_scheduled" not in kinds:
                await self._emit(
                    self._lifecycle_context.get(),
                    "model_retry_scheduled",
                    run,
                    {
                        "public_event_id": (
                            f"public:{run.run_id}:{turn_id}:retry:process_restart"
                        ),
                        "internal_turn_id": turn_id,
                        "attempt": 2,
                        "error_class": "process_restart",
                        "retry_delay_ms": 0,
                    },
                )
        return run

    async def _record_model_event(
        self,
        run: OrchestratorRunState,
        turn_id: str,
        event,
        *,
        message_id: str | None = None,
    ) -> OrchestratorRunState:
        attempt = event.attempt or 1
        # Include the assistant message identity so a model-first decision
        # continuation (which reuses the public internal turn id) still records
        # a distinct provider attempt instead of colliding with the turn's
        # original model call.
        attempt_key = (
            f"{turn_id}:{message_id}:{attempt}"
            if message_id is not None
            else f"{turn_id}:{attempt}"
        )
        if event.kind == "attempt_started":
            budget = self.budget_policy.record_provider_attempt(
                run.budget,
                run.profile,
                attempt_key=attempt_key,
                retry=attempt > 1,
            )
            return await self._checkpoint(
                run,
                updates={"budget": budget},
                command_id=f"provider-attempt:{attempt_key}",
            )
        if event.kind == "usage" and event.usage is not None:
            budget = self.budget_policy.record_usage_snapshot(
                run.budget,
                attempt_key=attempt_key,
                usage=event.usage,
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

    async def _emit(
        self,
        lifecycle: KernelLifecycle | None,
        event_type: str,
        run: OrchestratorRunState,
        payload: dict[str, object],
    ) -> None:
        if lifecycle is not None:
            await lifecycle(event_type, run, payload)

    async def _recover_active_canonical_attempt(
        self,
        run: OrchestratorRunState,
        lifecycle: KernelLifecycle | None,
    ) -> tuple[OrchestratorRunState, str | None] | KernelRunResult:
        """Resume from durable room events, never advisory Run text state."""

        internal_turn_id = run.active_internal_turn_id
        assert internal_turn_id is not None
        if (
            self.canonical_event_reader is None
            and run.active_assistant_message_id is None
            and _has_presented_interactions(run)
        ):
            # The message-end checkpoint already cleared the active message.
            # A parked decision continuation is not an interrupted model call;
            # without public history, do not adopt an older Assistant as one.
            return run, None
        records = (
            await self.canonical_event_reader(run.conversation_id, run.run_id)
            if self.canonical_event_reader is not None
            else []
        )
        text = ""
        terminal: dict[str, object] | None = None
        turn_started = False
        message_started = False
        turn_ended = False
        turn_end_status: object = None
        retried = False
        message_id = run.active_assistant_message_id
        for record in sorted(records, key=lambda item: int(item.get("room_seq") or 0)):
            data = record.get("payload_public")
            if not isinstance(data, dict) or data.get("run_id") != run.run_id:
                continue
            payload = data.get("payload")
            if not isinstance(payload, dict):
                continue
            if payload.get("internal_turn_id") != internal_turn_id:
                continue
            kind = data.get("type")
            if kind == "turn_start":
                turn_started = True
            elif kind == "message_start":
                candidate = payload.get("message_id")
                if not isinstance(candidate, str):
                    continue
                if run.active_assistant_message_id is not None:
                    if candidate == run.active_assistant_message_id:
                        message_id = candidate
                        message_started = True
                    continue
                if candidate != message_id:
                    text = ""
                    terminal = None
                message_id = candidate
                message_started = True
            elif kind == "message_update" and payload.get("message_id") == message_id:
                nested = payload.get("assistant_message_event")
                if not isinstance(nested, dict):
                    continue
                delta = nested.get("delta")
                start = nested.get("start_offset")
                end = nested.get("end_offset")
                if (
                    isinstance(delta, str)
                    and start == len(text)
                    and end == len(text) + len(delta)
                ):
                    text += delta
            elif kind == "message_end" and payload.get("message_id") == message_id:
                terminal_text = str(payload.get("text") or "")
                if text and terminal_text != text:
                    raise KernelConflict(
                        "durable message_end contradicts assembled public deltas"
                    )
                terminal = payload
                text = terminal_text
            elif kind == "turn_end":
                turn_ended = True
                turn_end_status = payload.get("status")
            elif kind == "retry_scheduled":
                retried = True

        # The active-state CAS intentionally precedes public starts. Recovery
        # must adopt/restore those missing semantic parents before it emits any
        # message_end/turn_end child. Deterministic public identities make both
        # boundaries exactly-once across repeated recovery.
        if not turn_started:
            await self._emit(
                lifecycle,
                "turn_started",
                run,
                {
                    "internal_turn_id": internal_turn_id,
                    "attempt": run.active_attempt or 1,
                },
            )
        if message_id is not None and not message_started:
            await self._emit(
                lifecycle,
                "message_started",
                run,
                {
                    "internal_turn_id": internal_turn_id,
                    "message_id": message_id,
                    "role": "assistant",
                },
            )

        checkpointed_assistant = next(
            (
                item
                for item in reversed(run.transcript)
                if isinstance(item, AssistantMessage) and item.message_id == message_id
            ),
            None,
        )
        finalization_candidate = _finalization_candidate(run)
        if terminal is None and finalization_candidate is not None:
            return await self._finalize_canonical_answer(
                run, finalization_candidate, lifecycle=lifecycle
            )

        if (
            checkpointed_assistant is not None
            and checkpointed_assistant.tool_calls
            and terminal is not None
            and (
                terminal.get("disposition") != "commentary"
                or terminal.get("text") != _assistant_text(checkpointed_assistant)
            )
        ):
            raise KernelConflict(
                "durable commentary contradicts checkpointed Assistant"
            )
        if (
            terminal is None
            and checkpointed_assistant is not None
            and checkpointed_assistant.message_id == run.active_assistant_message_id
            and checkpointed_assistant.tool_calls
        ):
            if text != _assistant_text(checkpointed_assistant) and (
                self.canonical_event_reader is not None
            ):
                raise KernelConflict(
                    "checkpointed Assistant contradicts assembled public deltas"
                )
            run = await self._ensure_tool_batch(run, checkpointed_assistant)
            terminal = {
                "message_id": checkpointed_assistant.message_id,
                "disposition": "commentary",
                "stop_reason": "tool_use",
                "text": _assistant_text(checkpointed_assistant),
            }
            await self._emit(
                lifecycle,
                "message_completed",
                run,
                {
                    "public_event_id": (
                        f"public:{run.run_id}:{internal_turn_id}:"
                        f"{checkpointed_assistant.message_id}:message_end"
                    ),
                    "internal_turn_id": internal_turn_id,
                    **terminal,
                },
            )

        if terminal is None:
            inferred_message_id = message_id or (
                checkpointed_assistant.message_id if checkpointed_assistant else None
            )
            updates: dict[str, object] = {
                "active_public_text": text,
                "greatest_public_text_offset": len(text),
            }
            if inferred_message_id is not None:
                updates["active_assistant_message_id"] = inferred_message_id
            if updates != {
                "active_public_text": run.active_public_text,
                "greatest_public_text_offset": run.greatest_public_text_offset,
            }:
                run = await self._checkpoint(
                    run,
                    updates=updates,
                    command_id=f"public-repair-offset:{internal_turn_id}:{len(text)}",
                )
            retry_reserved = await self._reserve_model_retry(run)
            if isinstance(retry_reserved, KernelRunResult):
                return retry_reserved
            return await self._close_active_attempt(
                retry_reserved, disposition="aborted"
            )

        disposition = str(terminal.get("disposition") or "")
        if disposition in {"error", "aborted"}:
            retry_reserved = await self._reserve_model_retry(run)
            if isinstance(retry_reserved, KernelRunResult):
                return retry_reserved
            # Replay the complete closeout, not just turn_end: a message end
            # can be durable while parked children still need reconciliation.
            return await self._close_active_attempt(
                retry_reserved,
                disposition="error" if disposition == "error" else "aborted",
            )
        terminal_message_id = str(terminal.get("message_id") or message_id or "")
        if disposition != "final" and (
            run.active_assistant_message_id is not None or run.active_public_text
        ):
            run = await self._checkpoint(
                run,
                updates={
                    "active_assistant_message_id": None,
                    "active_public_text": "",
                    "greatest_public_text_offset": 0,
                },
                command_id=f"public-adopt-message-end:{terminal_message_id}",
            )

        if disposition == "commentary":
            if not turn_ended:
                closure = _canonical_turn_closure(run, internal_turn_id)
                if closure is None:
                    # The active internal turn still has open entries (for
                    # example presented interactions awaiting a model join
                    # reply). Keep the turn active instead of emitting a
                    # premature turn_end; the decision loop will close it once
                    # every entry is terminal.
                    return run, None
                # A refused passthrough call closes its one turn as an error,
                # as it does without a restart; the settlement needs it.
                closed = (
                    "error"
                    if run.profile.profile_id == "passthrough"
                    and _passthrough_call_rejected(run)
                    else "completed"
                )
                await self._emit(
                    lifecycle,
                    "turn_completed",
                    run,
                    {
                        "public_event_id": (
                            f"public:{run.run_id}:{internal_turn_id}:turn_end:{closed}"
                        ),
                        "internal_turn_id": internal_turn_id,
                        "message_id": closure.message_id,
                        "tool_call_ids": list(closure.public_tool_call_ids),
                        "status": closed,
                    },
                )
            elif turn_end_status == "error" and not retried:
                # A rejected declaration's turn ended as an error, and the
                # process died before its retry row: write it now.
                await self._emit_declaration_retry(run, internal_turn_id, lifecycle)
            run = await self._checkpoint(
                run,
                updates={
                    "active_internal_turn_id": None,
                    "active_assistant_message_id": None,
                    "active_attempt": None,
                    "active_public_text": "",
                    "greatest_public_text_offset": 0,
                },
                command_id=f"public-adopt-turn-end:{internal_turn_id}",
            )
            return run, None

        status = "completed" if disposition == "final" else disposition
        terminal_tool_ids: list[str] = []
        if disposition == "final":
            if not _terminal_closure_is_complete(run):
                raise KernelConflict("final message retained an incomplete Tool child")
            closure = _canonical_final_turn_closure(
                run, internal_turn_id, terminal_message_id
            )
            if closure is None:
                raise KernelConflict("final message has no complete Turn inventory")
            terminal_tool_ids = list(closure.public_tool_call_ids)
        if not turn_ended:
            await self._emit(
                lifecycle,
                "turn_completed",
                run,
                {
                    "public_event_id": (
                        f"public:{run.run_id}:{internal_turn_id}:turn_end:{status}"
                    ),
                    "internal_turn_id": internal_turn_id,
                    "message_id": terminal_message_id,
                    "tool_call_ids": terminal_tool_ids,
                    "status": status,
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
            command_id=f"public-adopt-turn-end:{internal_turn_id}:{status}",
        )
        if disposition == "final":
            if checkpointed_assistant is None:
                return await self._terminate(
                    run, status="failed", reason="finalization candidate missing"
                )
            return await self._complete(run, checkpointed_assistant)
        return run, internal_turn_id

    async def _finalize_canonical_answer(
        self,
        run: OrchestratorRunState,
        assistant: AssistantMessage,
        *,
        lifecycle: KernelLifecycle | None,
    ) -> KernelRunResult:
        """Close unused canonical children before publishing a final answer."""

        if assistant.tool_calls:
            raise KernelConflict("canonical finalization requires a no-tool answer")
        if run.proposed_final_message_id != assistant.message_id:
            raise KernelConflict("canonical finalization candidate does not correlate")
        internal_turn_id = run.active_internal_turn_id
        if internal_turn_id is None:
            raise KernelConflict("canonical finalization has no active Turn")
        if run.active_assistant_message_id != assistant.message_id:
            raise KernelConflict("canonical finalization has no active message")

        for batch in run.tool_batches:
            for entry in batch.entries:
                if entry.state == "terminal":
                    continue
                if entry.state not in {"input_required", "auth_required"}:
                    raise KernelConflict(
                        "canonical finalization retained a non-parked Tool child"
                    )
                if not entry.suspended_call_record_id or not entry.interaction_id:
                    raise KernelConflict(
                        "canonical finalization found incomplete parked ownership"
                    )

        canonical_records = (
            await self.canonical_event_reader(run.conversation_id, run.run_id)
            if self.canonical_event_reader is not None
            else []
        )
        plan = _terminal_closure_plan(
            run,
            canonical_records,
            canonical_reader_available=self.canonical_event_reader is not None,
            public_secret_values=self.public_secret_values,
        )
        closeouts: dict[tuple[str, str], ParkedInteractionCloseout] = {}
        for call_record_id, interaction_id in plan.interactions:
            closeouts[
                (call_record_id, interaction_id)
            ] = await self.tool_runtime.abandon_parked_interaction(
                call_record_id=call_record_id,
                interaction_id=interaction_id,
            )

        for batch_index in range(len(run.tool_batches)):
            for entry_index in range(len(run.tool_batches[batch_index].entries)):
                entry = run.tool_batches[batch_index].entries[entry_index]
                if entry.state == "terminal":
                    continue
                assert entry.suspended_call_record_id is not None
                assert entry.interaction_id is not None
                closeout = closeouts[
                    (entry.suspended_call_record_id, entry.interaction_id)
                ]
                result = _parked_closeout_result(entry, closeout)
                run = await self._update_entry(
                    run,
                    batch_index,
                    entry_index,
                    state="terminal",
                    result=result,
                    command=(
                        f"final-abandon-tool:{assistant.message_id}:{entry.call_id}"
                    ),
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
            if not all(entry.state == "terminal" for entry in batch.entries):
                raise KernelConflict("canonical finalization left an open Tool child")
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

        active_plan: _TerminalTurnClosurePlan | None = None
        for turn_plan in plan.turns:
            closure = _canonical_turn_closure(run, turn_plan.internal_turn_id)
            expected = _TurnClosureFacts(
                message_id=turn_plan.message_id,
                public_tool_call_ids=turn_plan.public_tool_call_ids,
            )
            if closure != expected:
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

    async def _run_passthrough_step(
        self,
        run: OrchestratorRunState,
        signal: CancellationSignal,
        *,
        lifecycle: KernelLifecycle | None,
    ) -> KernelRunResult | None:
        """Take the next model-free step of a passthrough Run.

        The Run sends the user's text to its single mentioned Agent, forwards
        a typed Agent interaction to the user, and publishes the Agent's answer
        as the final message. Each step appends one synthetic Assistant message
        in the same checkpoint that opens it, so recovery always finds the
        message it has to finish and never needs a model retry. Returns None
        when the loop should take another step.
        """
        presented = _presented_targets(run)
        forwarded = _forwarded_presentation_ids(run)
        unanswered = [target for target in presented if target[0] not in forwarded]
        if unanswered:
            run, held = await self._passthrough_hold(
                run, unanswered, signal, lifecycle=lifecycle
            )
            if held is not None:
                return held
            return await self._passthrough_surface(
                run, unanswered, signal, lifecycle=lifecycle
            )
        if presented:
            if _shown_in_an_earlier_round(run, presented):
                # The Agent asked again, after a client reply, a question
                # already shown in an earlier round. R15 keeps the earlier
                # answer from being sent, and nothing else would wake the Run
                # (#332): the Step ends with an error.
                return await self._passthrough_fail(
                    run, reason=AGENT_QUESTION_REPEATED, lifecycle=lifecycle
                )
            # The owner's answer already closed the surface call; the Agent's
            # continuation result arrives later as a tool observation.
            if run.status != "waiting_external":
                command_id = f"passthrough-await-continuation:{presented[0][0]}"
                if presented[0][3].client_question_round > 0:
                    # After a client reply the same presentation can come
                    # back (an identical re-ask); its wait needs a new id.
                    command_id = f"{command_id}:{run.state_version}"
                run = await self._checkpoint(
                    run,
                    updates={"status": "waiting_external"},
                    command_id=command_id,
                )
            return KernelRunResult("waiting_external", run)
        if not run.tool_batches:
            return await self._passthrough_dispatch(run, signal, lifecycle=lifecycle)
        if _passthrough_refused(run):
            # The owner refused the held call: the step ends rejected, decided
            # from the flag and never from the result's error code.
            return await self._passthrough_fail(
                run,
                reason=AGENT_CALL_REFUSED,
                lifecycle=lifecycle,
                status="canceled",
                cancellation_cause="owner_refused",
            )
        result = run.tool_batches[0].entries[0].buffered_terminal_result
        if result is None:
            return await self._terminate(
                run, status="failed", reason="passthrough_result_missing"
            )
        if _passthrough_call_rejected(run):
            # Restart after the refused batch was flushed.
            return await self._passthrough_rejected(run.run_id)
        if result.status != "completed":
            return await self._passthrough_fail(
                run, reason=f"agent_{result.status}", lifecycle=lifecycle
            )
        return await self._passthrough_final(run, result, lifecycle=lifecycle)

    async def _passthrough_rejected(self, run_id: str) -> KernelRunResult:
        """End a passthrough Run whose call was refused before dispatch.

        A check rule's refusal ends it as denied (canceled for ``policy``);
        any other local rejection fails it, as there is no model to correct
        the declaration.
        """
        current = await self._load(run_id)
        if _passthrough_denied(current):
            return await self._terminate(
                current,
                status="canceled",
                reason=AGENT_CALL_DENIED,
                cancellation_cause="policy",
            )
        return await self._terminate(
            current, status="failed", reason="passthrough_call_rejected"
        )

    async def _passthrough_fail(
        self,
        run: OrchestratorRunState,
        *,
        reason: str,
        lifecycle: KernelLifecycle | None,
        status: Literal["failed", "canceled"] = "failed",
        cancellation_cause: Literal["owner_refused"] | None = None,
    ) -> KernelRunResult:
        """End the Run inside a Turn of its own that closes unfinished.

        The dispatch Turn already closed when its call finished, and a failed
        or canceled settlement requires a last Turn that closed as an error or
        was aborted, as a failing model turn would leave. The Turn identity includes the state version so that a
        restart inside it opens a fresh one after the recovery retry.
        """
        turn_id = self._stable_id(run, "passthrough-turn", "failure", run.state_version)
        message_id = (
            "assistant-"
            f"{self._stable_id(run, 'passthrough-failure', run.state_version)[:32]}"
        )
        run = await self._checkpoint(
            run,
            updates={
                "active_internal_turn_id": turn_id,
                "active_assistant_message_id": message_id,
                "active_attempt": 1,
                "active_public_text": "",
                "greatest_public_text_offset": 0,
            },
            command_id=f"passthrough-failure:{message_id}",
        )
        await self._emit(
            lifecycle,
            "turn_started",
            run,
            {"internal_turn_id": turn_id, "attempt": 1},
        )
        await self._emit(
            lifecycle,
            "message_started",
            run,
            {"internal_turn_id": turn_id, "message_id": message_id},
        )
        return await self._terminate(
            run,
            status=status,
            reason=reason,
            cancellation_cause=cancellation_cause,
        )

    async def _passthrough_dispatch(
        self,
        run: OrchestratorRunState,
        signal: CancellationSignal,
        *,
        lifecycle: KernelLifecycle | None,
    ) -> KernelRunResult | None:
        scope = run.candidate_scope
        if scope.source != "mention" or len(set(scope.agent_ids)) != 1:
            return await self._terminate(
                run, status="failed", reason="passthrough_requires_one_agent"
            )
        # The frozen catalog holds only the mentioned Agent's tools, one per
        # skill in Agent Card order; the first is the card's first skill.
        tools = self.tool_catalog.list_tools(run)
        if not tools:
            return await self._terminate(
                run, status="failed", reason="passthrough_agent_unavailable"
            )
        tool = tools[0]
        if run.request.skill_id is not None:
            # The scope is one mentioned Agent (checked above). A named skill
            # always gives a skill-qualified name, never the whole-Agent one.
            name = deterministic_tool_name(scope.agent_ids[0], run.request.skill_id)
            named = next((t for t in tools if t.name == name), None)
            if named is None:
                return await self._terminate(
                    run, status="failed", reason="passthrough_skill_not_found"
                )
            tool = named
        task = _user_request_text(run)
        if not task:
            return await self._terminate(
                run, status="failed", reason="passthrough_requires_text"
            )
        arguments: dict[str, object] = {"task": task}
        # The step's files, from the Run's frozen manifest, so a restart
        # builds the same call.
        attachment_refs = _passthrough_attachment_refs(run)
        if attachment_refs:
            accepted = _schema_ref_enum(tool.input_schema, "attachment_refs")
            if any(ref not in accepted for ref in attachment_refs):
                return await self._terminate(
                    run, status="failed", reason="passthrough_file_not_accepted"
                )
            arguments["attachment_refs"] = attachment_refs
        turn_id = self._stable_id(run, "passthrough-turn", "dispatch")
        assistant = AssistantMessage(
            message_id=f"assistant-{self._stable_id(run, 'passthrough-dispatch')[:32]}",
            content=[],
            tool_calls=[
                ToolCall(
                    call_id=f"call-{self._stable_id(run, 'passthrough-call')[:32]}",
                    tool_name=tool.name,
                    arguments=arguments,
                )
            ],
            finish_reason="tool_calls",
            usage=None,
            created_at=self.clock.now(),
        )
        run = await self._open_passthrough_message(
            run, assistant, turn_id=turn_id, lifecycle=lifecycle
        )
        return await self._passthrough_execute(
            run, assistant, turn_id, signal, lifecycle=lifecycle
        )

    async def _passthrough_hold(
        self,
        run: OrchestratorRunState,
        presented: list[tuple[str, int, int, ToolBatchEntry]],
        signal: CancellationSignal,
        *,
        lifecycle: KernelLifecycle | None,
    ) -> tuple[OrchestratorRunState, KernelRunResult | None]:
        """Hold a client's question instead of surfacing it, or let a pass on through.

        Returns the Run, and the result when the question waits for its
        client. A pass on already recorded writes ``passed_on`` and returns
        no result, so the caller surfaces it on this same pass.
        """
        for _presentation, batch_index, entry_index, entry in presented:
            if not held_for_client(
                (question.interaction_kind for question in entry.interaction_questions),
                run.request.client_question_kinds,
            ):
                continue
            call_record_id = entry.suspended_call_record_id
            if call_record_id is None:
                return run, None
            # The current question is the parent call's pending interaction,
            # never whichever presented entry happens to be first.
            pending = await self.tool_runtime.read_pending_interaction(call_record_id)
            if pending is None:
                if entry.held_interaction_id is None:
                    return run, None
                # The held question's call is not parked: a client reply is
                # on its way to the Agent. Wait; never surface it.
                return run, await self._passthrough_wait_call(run, entry)
            interaction_id = pending.interaction_id
            request_ids = [
                question.question_id for question in entry.interaction_questions
            ]
            round_ = entry.client_question_round
            round_suffix = f":{round_}" if round_ > 0 else ""
            if pass_on_in_round(entry, interaction_id, pending.revision):
                await self.tool_runtime.record_client_question(
                    conversation_id=run.conversation_id,
                    run_id=run.run_id,
                    client_request_id=run.client_request_id,
                    interaction_id=interaction_id,
                    action="passed_on",
                    request_ids=request_ids,
                    round=round_,
                )
                batches = list(run.tool_batches)
                batch = batches[batch_index]
                entries = list(batch.entries)
                entries[entry_index] = entry.model_copy(
                    update={"held_interaction_id": None}
                )
                batches[batch_index] = batch.model_copy(update={"entries": entries})
                run = await self._checkpoint(
                    run,
                    updates={"tool_batches": batches},
                    command_id=(
                        f"passthrough-passed-on:{entry.call_id}:{interaction_id}"
                        f"{round_suffix}"
                    ),
                )
                return run, None
            if entry.held_interaction_id != interaction_id:
                await self.tool_runtime.record_client_question(
                    conversation_id=run.conversation_id,
                    run_id=run.run_id,
                    client_request_id=run.client_request_id,
                    interaction_id=interaction_id,
                    action="held",
                    request_ids=request_ids,
                    round=round_,
                )
                batches = list(run.tool_batches)
                batch = batches[batch_index]
                entries = list(batch.entries)
                entries[entry_index] = entry.model_copy(
                    update={"held_interaction_id": interaction_id}
                )
                batches[batch_index] = batch.model_copy(update={"entries": entries})
                run = await self._checkpoint(
                    run,
                    updates={"tool_batches": batches},
                    command_id=(
                        f"passthrough-hold:{entry.call_id}:{interaction_id}"
                        f"{round_suffix}"
                    ),
                )
                entry = run.tool_batches[batch_index].entries[entry_index]
            if run.status != "waiting_external":
                run = await self._checkpoint(
                    run,
                    updates={"status": "waiting_external"},
                    # The state version makes the id new on every drive, so
                    # a Run left ``running`` after an earlier wait still
                    # reaches ``waiting_external``.
                    command_id=(
                        f"passthrough-wait-client:{entry.call_id}:"
                        f"{interaction_id}:{run.state_version}"
                    ),
                )
            return run, KernelRunResult("waiting_external", run)
        return run, None

    async def _passthrough_wait_call(
        self, run: OrchestratorRunState, entry: ToolBatchEntry
    ) -> KernelRunResult:
        """Wait while a held question's call is not parked (a reply in flight)."""
        if run.status != "waiting_external":
            run = await self._checkpoint(
                run,
                updates={"status": "waiting_external"},
                command_id=(
                    f"passthrough-wait-call:{entry.call_id}:"
                    f"{entry.held_interaction_id}:{run.state_version}"
                ),
            )
        return KernelRunResult("waiting_external", run)

    async def _passthrough_publication_moved_on(
        self, run: OrchestratorRunState
    ) -> bool:
        """Whether a refused surface publication's call already moved on.

        A refusal is not always a call that moved: it is also raised with the
        call still parked. Reading the parent call tells them apart, so a held
        question whose call went terminal or asked again is taken over by the
        call's new state instead of ending the Step.
        """
        surface_entries = [
            entry
            for batch in run.tool_batches
            for entry in batch.entries
            if entry.tool_name == SURFACE_AGENT_QUESTIONS_TOOL_NAME
        ]
        if not surface_entries:
            return False
        # An earlier round's refusal cannot speak for the current one.
        entry = surface_entries[-1]
        result = entry.buffered_terminal_result
        if (
            result is None
            or result.error_code != "surface_publication_failed"
            or entry.suspended_call_record_id is None
            or entry.interaction_id is None
        ):
            return False
        pending = await self.tool_runtime.read_pending_interaction(
            entry.suspended_call_record_id
        )
        return pending is None or pending.interaction_id != entry.interaction_id

    async def _passthrough_surface(
        self,
        run: OrchestratorRunState,
        presented: list[tuple[str, int, int, ToolBatchEntry]],
        signal: CancellationSignal,
        *,
        lifecycle: KernelLifecycle | None,
    ) -> KernelRunResult | None:
        presentation_id, _batch_index, _entry_index, _entry = presented[0]
        # One presented target needs no arguments; several need the target.
        arguments: dict[str, object] = (
            {} if len(presented) == 1 else {"presentation_id": presentation_id}
        )
        turn_id = run.active_internal_turn_id or self._stable_id(
            run, "passthrough-turn", "surface", presentation_id
        )
        identity = self._stable_id(run, "passthrough-surface", presentation_id)
        assistant = AssistantMessage(
            message_id=f"assistant-{identity[:32]}",
            content=[],
            tool_calls=[
                ToolCall(
                    call_id=f"call-{identity[32:]}",
                    tool_name=SURFACE_AGENT_QUESTIONS_TOOL_NAME,
                    arguments=arguments,
                )
            ],
            finish_reason="tool_calls",
            usage=None,
            created_at=self.clock.now(),
        )
        run = await self._open_passthrough_message(
            run, assistant, turn_id=turn_id, lifecycle=lifecycle
        )
        return await self._passthrough_execute(
            run, assistant, turn_id, signal, lifecycle=lifecycle
        )

    async def _passthrough_final(
        self,
        run: OrchestratorRunState,
        result: ToolResult,
        *,
        lifecycle: KernelLifecycle | None,
    ) -> KernelRunResult:
        sanitizer = PublicTextSanitizer(secret_values=lambda: self.public_secret_values)
        try:
            sanitizer.feed(_passthrough_answer_text(result))
            sanitizer.flush()
        except ValueError:
            return await self._terminate(
                run, status="failed", reason="public_text_oversized"
            )
        text = sanitizer.public_text
        assistant = AssistantMessage(
            message_id=f"assistant-{self._stable_id(run, 'passthrough-final')[:32]}",
            content=[TextPart(text=text)] if text else [],
            tool_calls=[],
            finish_reason="stop",
            usage=None,
            created_at=self.clock.now(),
        )
        run = await self._open_passthrough_message(
            run,
            assistant,
            turn_id=self._stable_id(run, "passthrough-turn", "final"),
            lifecycle=lifecycle,
        )
        return await self._finalize_canonical_answer(
            run, assistant, lifecycle=lifecycle
        )

    async def _open_passthrough_message(
        self,
        run: OrchestratorRunState,
        assistant: AssistantMessage,
        *,
        turn_id: str,
        lifecycle: KernelLifecycle | None,
    ) -> OrchestratorRunState:
        """Open the Turn and message and append the Assistant atomically."""
        new_turn = run.active_internal_turn_id != turn_id
        updates: dict[str, object] = {
            "active_internal_turn_id": turn_id,
            "active_assistant_message_id": assistant.message_id,
            "active_attempt": 1,
            "active_public_text": "",
            "greatest_public_text_offset": 0,
            "transcript": [*run.transcript, assistant],
        }
        if assistant.tool_calls:
            updates["tool_batches"] = [
                *run.tool_batches,
                _new_tool_batch(assistant, internal_turn_id=turn_id),
            ]
        else:
            updates.update(
                proposed_final_message_id=assistant.message_id, status="finalizing"
            )
        run = await self._checkpoint(
            run,
            updates=updates,
            command_id=f"passthrough-message:{assistant.message_id}",
        )
        if new_turn:
            await self._emit(
                lifecycle,
                "turn_started",
                run,
                {"internal_turn_id": turn_id, "attempt": 1},
            )
        await self._emit(
            lifecycle,
            "message_started",
            run,
            {"internal_turn_id": turn_id, "message_id": assistant.message_id},
        )
        return run

    async def _passthrough_execute(
        self,
        run: OrchestratorRunState,
        assistant: AssistantMessage,
        turn_id: str,
        signal: CancellationSignal,
        *,
        lifecycle: KernelLifecycle | None,
    ) -> KernelRunResult | None:
        """Close a synthetic tool-call message and run its batch."""
        await self._emit(
            lifecycle,
            "message_completed",
            run,
            {
                "public_event_id": (
                    f"public:{run.run_id}:{turn_id}:{assistant.message_id}:message_end"
                ),
                "internal_turn_id": turn_id,
                "message_id": assistant.message_id,
                "stop_reason": "tool_use",
                "disposition": "commentary",
                "text": "",
            },
        )
        run = await self._checkpoint(
            run,
            updates={
                "active_assistant_message_id": None,
                "active_public_text": "",
                "greatest_public_text_offset": 0,
            },
            command_id=f"public-message-end:{assistant.message_id}",
        )
        try:
            result = await self._execute_tool_batch(
                run, assistant, signal, lifecycle=lifecycle
            )
        except asyncio.CancelledError:
            if signal.cancelled:
                current = await self._load(run.run_id)
                if current.status == "canceling":
                    return KernelRunResult("cancellation_pending", current)
                _not_ended(current)
                raise KernelConflict(
                    "tool cancellation observed without durable cancellation"
                ) from None
            raise
        if result == "retry":
            current = _not_ended(await self._load(run.run_id))
            if await self._passthrough_publication_moved_on(current):
                return None
            return await self._passthrough_rejected(run.run_id)
        if result == "decide":
            return None
        if result is not None:
            return result
        completed = _not_ended(await self._load(run.run_id))
        closure = _canonical_turn_closure(completed, turn_id)
        if closure is None:
            return None
        await self._emit(
            lifecycle,
            "turn_completed",
            completed,
            {
                "internal_turn_id": turn_id,
                "message_id": closure.message_id,
                "tool_call_ids": list(closure.public_tool_call_ids),
                "status": "completed",
            },
        )
        await self._checkpoint(
            completed,
            updates={
                "active_internal_turn_id": None,
                "active_assistant_message_id": None,
                "active_attempt": None,
            },
            command_id=f"public-turn-end:{turn_id}",
        )
        return None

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
        if committed.outcome != "accepted":
            return await self._terminate(
                run, status="failed", reason=committed.evaluation.reason
            )
        stored = await self.run_store.cas_mutate(
            committed.run,
            expected_state_version=run.state_version,
            command_id=request.command_id,
        )
        if stored.run is None:
            raise KernelConflict("terminal completion CAS failed")
        if stored.outcome not in {"accepted", "replayed"}:
            if stored.run.status == "canceling":
                return KernelRunResult("cancellation_pending", stored.run)
            _not_ended(stored.run)
            raise KernelConflict("terminal completion CAS lost")
        settled = await self.projection_driver.settle(run.run_id)
        await self._close_run_calls(settled)
        return KernelRunResult("final_answer", settled)

    async def _close_active_attempt(
        self,
        run: OrchestratorRunState,
        *,
        disposition: Literal["error", "aborted"],
        error_summary: str | None = None,
        termination: PendingTermination | None = None,
    ) -> tuple[OrchestratorRunState, str | None]:
        """Close every incomplete canonical descendant before root termination.

        Suspended multi-turn Runs can lose their active-Turn pointer after a
        crash while an accepted parent Tool remains parked in an older batch.
        Closing only ``active_internal_turn_id`` both missed that row and, when
        a newer Turn was active, attributed its public Tool end to the wrong
        owner.  Recovery instead sweeps all durable batches, preserves each
        batch's canonical owner, and proves the full terminal inventory.
        """

        lifecycle = self._lifecycle_context.get()
        active_turn_id = run.active_internal_turn_id
        canonical_records = (
            await self.canonical_event_reader(run.conversation_id, run.run_id)
            if self.canonical_event_reader is not None
            else []
        )
        # Pure, immutable preflight for every historical and active owner. No
        # HITL/store/lifecycle effect is allowed before this succeeds.
        plan = _terminal_closure_plan(
            run,
            canonical_records,
            canonical_reader_available=self.canonical_event_reader is not None,
            public_secret_values=self.public_secret_values,
        )

        # Exact HITL ownership must converge before the Run or any public child
        # can be closed. The finalizer is idempotent, so a retry after an
        # ambiguous acknowledgement safely repeats these exact identities.
        closeouts: dict[tuple[str, str], ParkedInteractionCloseout] = {}
        for call_record_id, interaction_id in plan.interactions:
            closeouts[
                (call_record_id, interaction_id)
            ] = await self.tool_runtime.abandon_parked_interaction(
                call_record_id=call_record_id,
                interaction_id=interaction_id,
            )
        if termination is not None and run.pending_termination is None:
            # Store the decision before the first public close effect: a
            # restart after the turn's end finishes it instead of calling the
            # model. The HITL finalizer above is idempotent and publishes
            # nothing, so a restart before this point repeats it safely.
            run = await self._checkpoint(
                run,
                updates={"pending_termination": termination},
                command_id=f"terminate-intent:{run.run_id}",
            )

        # A canonical Tool end can win immediately before the aggregate flag
        # checkpoint. Reconcile that exact opaque public identity first so the
        # normal checkpointed-terminal publisher does not emit it again.
        for public_id in plan.replayed_public_tool_call_ids:
            matched = False
            for batch_index, batch in enumerate(run.tool_batches):
                for entry_index, entry in enumerate(batch.entries):
                    if entry.opaque_public_call_id != public_id:
                        continue
                    assert entry.buffered_terminal_result is not None
                    run = await self._update_entry(
                        run,
                        batch_index,
                        entry_index,
                        state="terminal",
                        result=entry.buffered_terminal_result,
                        public_terminal_emitted=True,
                        command=f"recover-public-tool-end:{public_id}",
                    )
                    matched = True
                    break
                if matched:
                    break
            if not matched:  # pragma: no cover - immutable preflight proof
                raise KernelConflict("canonical Tool end child disappeared")

        if plan.active_message_end is not None:
            message_owner, message_id = plan.active_message_end
            payload: dict[str, object] = {
                "public_event_id": (
                    f"public:{run.run_id}:{message_owner}:{message_id}:message_end"
                ),
                "internal_turn_id": message_owner,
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

        # Publish crash-checkpointed terminals after preflight and HITL
        # convergence. Their durable batch owns the public child event.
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
                if entry.acceptance is not None and entry.opaque_public_call_id is None:
                    raise KernelConflict(
                        "accepted Tool child has no canonical public identity"
                    )
                public_child = entry.opaque_public_call_id is not None
                is_parked = (
                    entry.state in {"input_required", "auth_required"}
                    and entry.suspended_call_record_id is not None
                    and entry.interaction_id is not None
                )
                closeout = None
                if is_parked:
                    assert entry.suspended_call_record_id is not None
                    assert entry.interaction_id is not None
                    closeout = closeouts[
                        (entry.suspended_call_record_id, entry.interaction_id)
                    ]
                if closeout is not None:
                    result = _parked_closeout_result(entry, closeout)
                else:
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
                run = await self._update_entry(
                    run,
                    batch_index,
                    entry_index,
                    state="terminal",
                    result=result,
                    command=f"public-close-tool:{entry.call_id}:{disposition}",
                )
                if not public_child:
                    continue
                await self._emit(
                    lifecycle,
                    "tool_execution_completed",
                    run,
                    {
                        "public_event_id": (
                            f"public:{run.run_id}:{entry.opaque_public_call_id}:end"
                        ),
                        "call_id": entry.call_id,
                        "public_call_id": entry.opaque_public_call_id
                        or _opaque_public_call_id(run.run_id, entry.call_id),
                        "internal_turn_id": owner,
                        "status": result.status,
                        "result_status": result.status,
                        **_result_error_payload(result),
                        "tool_name": entry.tool_name,
                        "agent_label": self._tool_label(run, entry.tool_name),
                        "duration_ms": 0,
                        "result_text": "",
                    },
                )
                run = await self._update_entry(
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

        has_active_lifecycle_state = any(
            (
                run.active_internal_turn_id,
                run.active_assistant_message_id,
                run.active_attempt,
                run.active_public_text,
                run.greatest_public_text_offset,
            )
        )
        if has_active_lifecycle_state:
            closure_owner = active_turn_id or "orphaned"
            run = await self._checkpoint(
                run,
                updates={
                    "active_internal_turn_id": None,
                    "active_assistant_message_id": None,
                    "active_attempt": None,
                    "active_public_text": "",
                    "greatest_public_text_offset": 0,
                },
                command_id=(f"public-close-attempt:{closure_owner}:{disposition}"),
            )
        return run, active_turn_id or (
            plan.turns[-1].internal_turn_id if plan.turns else None
        )

    async def _terminate(
        self,
        run: OrchestratorRunState,
        *,
        status: Literal["failed", "canceled", "budget_exhausted"],
        reason: str,
        cancellation_cause: (
            Literal[
                "user_requested", "room_closed", "shutdown", "policy", "owner_refused"
            ]
            | None
        ) = None,
    ) -> KernelRunResult:
        current = await self._load(run.run_id)
        if current.status == "canceling" and not _same_cancel(
            current, status, cancellation_cause
        ):
            # A Stop got there first; its own cause settles the Run.
            return KernelRunResult("cancellation_pending", current)
        if current.status in TERMINAL_RUN_STATUSES:
            return KernelRunResult(_outcome_for_status(current.status), current)
        run = current
        if (stored := run.pending_termination) is not None and run.status != (
            "canceling"
        ):
            # A restart finishes the first decision, not a later one. A Stop
            # still wins over it: a canceling Run settles with its own cause.
            status = stored.status
            reason = stored.reason
            cancellation_cause = stored.cancellation_cause
        try:
            run, _ = await self._close_active_attempt(
                run,
                termination=PendingTermination(
                    status=status,
                    reason=reason,
                    cancellation_cause=cancellation_cause,
                ),
                disposition="aborted" if status == "canceled" else "error",
                error_summary=(
                    "The response exceeded its safe public output limit."
                    if reason == "public_text_oversized"
                    else "The request could not be completed."
                ),
            )
        except ValueError:
            # Canonical projection/fold validation is fail-closed. Persistent
            # legacy history rejection is a bounded recovery invariant failure,
            # not a reason to relax the public contract.
            raise KernelConflict(
                "canonical terminal lifecycle publication rejected"
            ) from None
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
                cancellation_cause or "user_requested" if status == "canceled" else None
            ),
            created_at=self.clock.now(),
        )
        committed = commit_terminal_status(run, request=request)
        if committed.outcome != "accepted":
            raise KernelConflict("terminal status CAS rejected")
        stored = await self.run_store.cas_mutate(
            committed.run,
            expected_state_version=run.state_version,
            command_id=request.command_id,
        )
        if stored.run is None:
            raise KernelConflict("terminal status store CAS failed")
        if stored.outcome not in {"accepted", "replayed"}:
            if stored.run.status == "canceling" and not _same_cancel(
                stored.run, status, cancellation_cause
            ):
                return KernelRunResult("cancellation_pending", stored.run)
            if (
                run.status == "canceling"
                and stored.run.status == "canceling"
                and stored.run.cancellation_command_id == run.cancellation_command_id
            ):
                # Another writer changed the Run this cancel is settling, as
                # at a checkpoint; the Run is still canceling for it.
                raise KernelCancellationPending
            _not_ended(stored.run)
            raise KernelConflict("terminal status store CAS lost")
        settled = await self.projection_driver.settle(run.run_id)
        await self._close_run_questions(settled)
        await self._close_run_calls(settled)
        return KernelRunResult(_outcome_for_status(status), settled)

    async def _close_run_questions(self, run: OrchestratorRunState) -> None:
        """Close the owner Questions of a Run that just ended.

        A Stop closes them before the Run ends; any other end (a failed
        sibling, the budget, an interrupted driver) leaves them open, and
        they would keep asking the owner about a Run that is over.
        """
        if self.run_question_closeout is None:
            return
        try:
            await self.run_question_closeout(run)
        except Exception as exc:
            # An answer to such a Question is closed when it is applied.
            _kernel_logger.emit(
                E.RUN_QUESTION_CLOSEOUT_FAILED,
                exc=exc,
                run_id=run.run_id,
                conversation_id=run.conversation_id,
            )

    async def _close_run_calls(self, run: OrchestratorRunState) -> None:
        """Cancel the Agent calls still open when a Run ends for good.

        The terminal status is already stored, so the Run cannot resume and
        its calls have nothing left to answer. Each open call is canceled on
        the ledger and its Agent gets a best-effort remote cancel. A failure
        or a crash before this leaves the calls to call recovery, which
        closes any open call of an ended Run.
        """
        if self.run_call_closeout is None:
            return
        try:
            await self.run_call_closeout(run)
        except Exception as exc:
            _kernel_logger.emit(
                E.RUN_CALL_CLOSEOUT_FAILED,
                exc=exc,
                run_id=run.run_id,
                conversation_id=run.conversation_id,
            )

    async def _reserve_tool_budget(
        self,
        run: OrchestratorRunState,
        batch_index: int,
        entry_index: int,
        *,
        command: str,
    ) -> OrchestratorRunState:
        """Store one Agent-call unit and mark the entry in one checkpoint.

        A restart before the call is decided finds the mark and goes on to
        acceptance with the unit already spent, instead of counting it twice.
        """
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

    async def _update_entry(
        self,
        run: OrchestratorRunState,
        batch_index: int,
        entry_index: int,
        *,
        state: str,
        command: str,
        invocation: ToolInvocation | None = None,
        acceptance: ToolAcceptance | None = None,
        opaque_public_call_id: str | None = None,
        result: ToolResult | None = None,
        public_update_index: int | None = None,
        public_terminal_emitted: bool | None = None,
        denied_by_rule: bool | None = None,
        rule_hold: RuleHold | None = None,
        rule_deferred: bool | None = None,
        surfaced_round: int | None = None,
        run_updates: dict[str, object] | None = None,
    ) -> OrchestratorRunState:
        """Write one tool entry, with any Run fields in the same checkpoint."""
        batches = list(run.tool_batches)
        batch = batches[batch_index]
        entries = list(batch.entries)
        original_entry = entries[entry_index]
        update: dict[str, object] = {
            "state": state,
            "buffered_terminal_result": result,
        }
        if invocation is not None:
            update["invocation"] = invocation
        if acceptance is not None:
            update["acceptance"] = acceptance
        if opaque_public_call_id is not None:
            update["opaque_public_call_id"] = opaque_public_call_id
        if public_update_index is not None:
            update["public_update_index"] = public_update_index
        if public_terminal_emitted is not None:
            update["public_terminal_emitted"] = public_terminal_emitted
        if denied_by_rule is not None:
            update["denied_by_rule"] = denied_by_rule
        if rule_hold is not None:
            update["rule_hold"] = rule_hold
        if rule_deferred is not None:
            update["rule_deferred"] = rule_deferred
        if surfaced_round is not None:
            update["surfaced_round"] = surfaced_round
        desired_entry = original_entry.model_copy(update=update)
        entries[entry_index] = desired_entry
        batches[batch_index] = batch.model_copy(update={"entries": entries})
        try:
            return await self._checkpoint(
                run,
                updates={**(run_updates or {}), "tool_batches": batches},
                command_id=command,
            )
        except KernelConflict:
            current = _not_ended(await self._load(run.run_id))
            current_batch_index, current_entry_index = _find_entry(
                current,
                assistant_message_id=original_entry.assistant_message_id,
                call_id=original_entry.call_id,
            )
            if current_batch_index is None or current_entry_index is None:
                raise KernelConflict(
                    "tool entry disappeared during CAS retry"
                ) from None
            current_entry = current.tool_batches[current_batch_index].entries[
                current_entry_index
            ]
            if current_entry == desired_entry:
                return current
            if current_entry != original_entry:
                raise KernelConflict("tool entry changed during CAS retry") from None
            current_batches = list(current.tool_batches)
            current_batch = current_batches[current_batch_index]
            current_entries = list(current_batch.entries)
            current_entries[current_entry_index] = desired_entry
            current_batches[current_batch_index] = current_batch.model_copy(
                update={"entries": current_entries}
            )
            return await self._checkpoint(
                current,
                updates={**(run_updates or {}), "tool_batches": current_batches},
                command_id=command,
            )

    async def _checkpoint_observation(
        self,
        run: OrchestratorRunState,
        observation: ToolObservation,
        *,
        updates: dict[str, object],
    ) -> OrchestratorRunState:
        """Checkpoint a new observation, refusing it if the Run ended first.

        A Run that ended after this pass read it refuses the observation as
        the terminal check above does, so a caller never counts an answer
        the Run did not take.
        """

        try:
            return await self._checkpoint(
                run,
                updates=updates,
                command_id=f"tool-observation:{observation.observation_id}",
            )
        except KernelRunEnded as ended:
            raise KernelConflict(
                "terminal Run cannot accept a new tool observation"
            ) from ended

    async def _checkpoint(
        self,
        run: OrchestratorRunState,
        *,
        updates: dict[str, object],
        command_id: str,
    ) -> OrchestratorRunState:
        now = self.clock.now()
        # The deadline clock stops while the persisted status is suspended and
        # restarts, with the deadline extended by the pause, when it leaves.
        budget = updates.get("budget", run.budget)
        clocked = apply_suspension_clock(
            budget,  # type: ignore[arg-type]
            suspended=updates.get("status", run.status) in SUSPENDED_RUN_STATUSES,
            now=now,
        )
        if clocked is not budget:
            updates = {**updates, "budget": clocked}
        candidate = run.model_copy(
            update={
                **updates,
                "state_version": run.state_version + 1,
                "updated_at": now,
            }
        )
        result = await self.run_store.cas_mutate(
            candidate,
            expected_state_version=run.state_version,
            command_id=command_id,
        )
        if result.outcome in {"accepted", "replayed"} and result.run is not None:
            return result.run
        if result.outcome == "conflict":
            current = await self._load(run.run_id)
            if current.status == "canceling":
                raise KernelCancellationPending
            if command_id in current.processed_command_ids:
                return current
            _not_ended(current)
        raise KernelConflict(f"checkpoint failed: {command_id}:{result.outcome}")

    async def _load(self, run_id: str) -> OrchestratorRunState:
        run = await self.run_store.load(run_id)
        if run is None:
            raise KeyError(run_id)
        return run

    def _stable_id(self, run: OrchestratorRunState, *parts: object) -> str:
        raw = ":".join([run.run_id, *(str(part) for part in parts)])
        return sha256(raw.encode()).hexdigest()


def _result_error_payload(result: ToolResult) -> dict[str, str | None]:
    """The error fields of a ``tool_execution_completed`` payload.

    The agent's own code and message when it sent them, otherwise Hybro's,
    as the frame showed them before the agent's error had fields of its own.
    """
    return {
        "result_error_code": result.agent_error_code or result.error_code,
        "result_error_message": result.agent_error_message or result.error_message,
    }


def _same_cancel(run: OrchestratorRunState, status: str, cause: str | None) -> bool:
    """Whether this terminal status is the cancel the canceling Run awaits."""
    return status == "canceled" and (cause or "user_requested") == (
        run.cancellation_cause
    )


__all__ = [
    "KernelConflict",
    "held_call_answer_observation",
    "run_level_answer_disposition",
    "run_level_answer_observation",
    "KernelLifecycle",
    "KernelRunResult",
    "OrchestratorKernel",
    "SystemClock",
    "UUIDFactory",
    "supervisor_answer_observation",
]


def _not_ended(
    run: OrchestratorRunState, late: tuple[tuple[str, str, str], ...] = ()
) -> OrchestratorRunState:
    """Return ``run``, or stop the pass when it has ended under the pass."""

    if run.status in TERMINAL_RUN_STATUSES:
        raise KernelRunEnded(run, late)
    return run


def _late_outcomes(
    assistant: AssistantMessage,
    outcomes: list[tuple[str, ToolResult | ToolSuspension]],
) -> tuple[tuple[str, str, str], ...]:
    names = {call.call_id: call.tool_name for call in assistant.tool_calls}
    return tuple(
        (call_id, names.get(call_id, ""), outcome.status)
        for call_id, outcome in outcomes
    )
