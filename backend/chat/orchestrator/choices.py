"""The model's choices on a question (B5 plan 4.4, 4.5, 4.11).

A Step question held for the orchestrator's client is presented to the
model, which passes it on (``surface_agent_questions``: a card), replies
(the same agent tool again: a join), drops it (a final answer), or asks the
person itself (``request_user_input``: a card of its own). Ports of the
kernel's ``_present_interactions``, ``_suspend_for_surface_forward``, its
join routing and ``_suspend_for_supervisor_input``
(``execution/orchestrator/kernel.py``), over the room's Session.

The imports from ``execution.orchestrator`` are B1 debt, listed in
``tests/test_module_boundaries.py`` and removed in PR 8.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Literal

from jsonschema import Draft202012Validator

from chat.orchestrator import questions
from chat.orchestrator.client import CallOutcome, ClientApiError, ClientApiRefused
from chat.orchestrator.stream import FAILING_LIMIT_SECONDS
from chat.orchestrator.turns import QuestionDecision, TurnCall, TurnQuestion
from common.observability import events as E
from common.observability import log_id
from common.utils.logger import get_logger
from execution.orchestrator.models import (
    AssistantMessage,
    OrchestratorRunState,
    ToolBatchEntry,
    ToolCall,
    ToolCallBatch,
    ToolInteractionMessage,
    ToolResult,
)
from execution.orchestrator.run_state import (
    _REQUEST_USER_INPUT_PENDING_AGENT_QUESTIONS_ERROR,
    MAX_CONSECUTIVE_MODEL_JOINS,
    REQUEST_USER_INPUT_TOOL_DEFINITION,
    REQUEST_USER_INPUT_TOOL_NAME,
    SURFACE_AGENT_QUESTIONS_TOOL_NAME,
    _find_join_target,
    _find_presented_entry_by_presentation,
    _flush_batch,
    _has_ellipsis_placeholder,
    _has_presented_interactions,
    _interaction_question_summary,
    _merge_artifact_refs,
    _opaque_public_call_id,
    _parked_interaction_questions,
    _presentation_id,
    _request_user_input_choices,
    _surface_agent_questions_tool_definition,
    _tool_error,
    supervisor_answer_observation,
)
from models.session import SessionStepStatus

if TYPE_CHECKING:
    from chat.orchestrator.host import ChatTurnHost
    from execution.orchestrator.run_state import KernelLifecycle

logger = get_logger(__name__)

QUESTION_TOOLS = frozenset(
    {REQUEST_USER_INPUT_TOOL_NAME, SURFACE_AGENT_QUESTIONS_TOOL_NAME}
)
# A pass-on that the read shows ``passing_on`` this long is sent again
# (``execution/orchestrator_routing.py`` ``CLIENT_QUESTION_WAKE_GRACE_SECONDS``).
PASSING_ON_RESEND_SECONDS = 120.0
# The wait between pass-on sends while the read shows ``held``, doubling.
PASS_ON_FIRST_SECONDS = 1.0
PASS_ON_MAX_SECONDS = 30.0
# Core codes that refuse a pass-on or a reply outright (4.3.3, 4.5.2).
_REFUSED = frozenset(
    {
        (409, "question_not_held"),
        (409, "question_not_pending"),
        (404, "question_not_found"),
        (409, "questions_not_held"),
    }
)
SURFACE_PUBLICATION_FAILED = "surface_publication_failed"
_SURFACE_PUBLICATION_FAILED_TEXT = (
    "The Agent questions could not be published to the user."
)
# The kernel's surface result when a published question's Step asks again
# (``kernel.py`` ``_observe_tool``).
FOLLOW_UP_TEXT = "The user's answers were applied; the Agent requested follow-up input."
_AUTO_REPLY_LIMIT_TEXT = (
    "The platform will not keep auto-replying to Agents. Ask the user or "
    "conclude from evidence."
)
_JOIN_NOT_INTERACTIVE_TEXT = "The Agent's question is no longer waiting for a reply."
_REPLY_FAILED_TEXT = "The reply could not be delivered to the Agent."
_REPLY_INVALID_TEXT = "The reply could not be sent."
# The reply route takes text only (``SessionQuestionReply``): a join's files
# are refused, never dropped.
JOIN_FILES_TEXT = "A reply to an agent's question carries text only."
# The ``request_user_input`` card's expiry reason (``approval`` HITL's).
WORKING_STATES = frozenset({"pending", "accepted", "executing", "waiting_external"})


class _ChatSupervisorHITL:
    """``supervisor_hitl`` for the shared model loop: set, so the loop
    offers ``request_user_input`` and ``surface_agent_questions``; the chat
    batch routes both itself and never calls it."""

    async def __call__(self, **_: Any) -> None:
        raise RuntimeError("chat routes request_user_input itself")


SUPERVISOR_HITL = _ChatSupervisorHITL()


# -- the decision (4.4) --------------------------------------------------------------


def _is_surface(entry: ToolBatchEntry) -> bool:
    return entry.surface_for_call_record_id is not None


def _is_ask(entry: ToolBatchEntry) -> bool:
    return entry.tool_name == REQUEST_USER_INPUT_TOOL_NAME


def _held(entry: ToolBatchEntry) -> bool:
    """An agent's question held for the model (presented or not)."""

    return (
        entry.state in questions.PARKED_STATES
        and not _is_surface(entry)
        and not _is_ask(entry)
        and entry.interaction_id is not None
    )


def working(host: ChatTurnHost, *, due: set[str] | None = None) -> bool:
    """Whether anything works (4.4, condition 1): a non-terminal entry that
    is not a held question, a surface entry or a ``request_user_input``
    entry; a pending surface; a call queued for its send; a Step due for a
    read. A replied call's entry is not counted: the newer call of its
    Step stands for it."""

    run = host.turn.loop_state
    assert run is not None
    if due:
        return True
    replaced = _replaced(host)
    for batch in run.tool_batches:
        for entry in batch.entries:
            if entry.state == "terminal" or _held(entry):
                continue
            if _superseded(entry, replaced):
                continue
            if _is_surface(entry) and entry.state in questions.PARKED_STATES:
                continue
            if _is_ask(entry) and entry.state in questions.PARKED_STATES:
                continue
            return True
    return False


def _replaced(host: ChatTurnHost) -> frozenset[str]:
    """The model call ids of the open calls a newer open call of the same
    Step stands for: a join's parent, an earlier join."""

    newest: dict[str, str | None] = {}
    for call in host.turn.calls:
        if call.result is None:
            newest[call.step_id] = call.call_id
    return frozenset(
        call.model_call_id
        for call in host.turn.calls
        if call.result is None
        and call.model_call_id is not None
        and newest[call.step_id] != call.call_id
    )


def visible_input(host: ChatTurnHost) -> bool:
    """Whether any input is visible to the person (4.4, condition 2)."""

    return any(
        card.status in ("passing_on", "queued", "shown") for card in host.turn.questions
    )


def presentable(run: OrchestratorRunState) -> bool:
    """A held question not yet presented (4.4, condition 3)."""

    return any(
        _held(entry) and not entry.presented and entry.interaction_fingerprint
        for batch in run.tool_batches
        for entry in batch.entries
    )


def _superseded(entry: ToolBatchEntry, replaced: frozenset[str]) -> bool:
    """An entry whose question was replied to: it waits on the Step with
    the newer call that stands for it (``_replaced``)."""

    return entry.state == "waiting_external" and entry.call_id in replaced


def superseded(host: ChatTurnHost, entry: ToolBatchEntry) -> bool:
    """A replied entry the Step's newer call stands for: the kernel keeps
    it parked (K:2685-2712), so a run's end abandons it as a held one."""

    return _superseded(entry, _replaced(host))


def only_decisions(host: ChatTurnHost) -> bool:
    """Every open entry of every batch is a presented held question, or a
    replied one that the Step's newer call stands for."""

    run = host.turn.loop_state
    assert run is not None
    replaced = _replaced(host)
    open_ = [
        entry
        for batch in run.tool_batches
        if not batch.results_flushed
        for entry in batch.entries
        if entry.state != "terminal" and not _superseded(entry, replaced)
    ]
    return bool(open_) and all(_held(entry) and entry.presented for entry in open_)


def parked(host: ChatTurnHost, batch: ToolCallBatch) -> bool:
    """A batch a resume does not re-enter: the kernel's parked batch
    (K ``_batch_is_parked``), where a replied entry counts as presented."""

    replaced = _replaced(host)
    return bool(batch.entries) and all(
        (entry.state == "terminal" and entry.result_flushed)
        or (entry.state in questions.PARKED_STATES and entry.presented)
        or _superseded(entry, replaced)
        for entry in batch.entries
    )


def should_present(host: ChatTurnHost) -> bool:
    """The ``driver._loop`` guard: held questions not yet presented, with
    nothing working and no input visible."""

    run = host.turn.loop_state
    assert run is not None
    return presentable(run) and not working(host) and not visible_input(host)


def buffered(batch: ToolCallBatch) -> list[ToolResult]:
    """The batch's buffered results, in entry order: what its flush adds to
    the transcript, and whose returned files the run's refs then name."""

    return [
        entry.buffered_terminal_result
        for entry in batch.entries
        if entry.buffered_terminal_result is not None
    ]


def should_decide(host: ChatTurnHost, due: set[str]) -> bool:
    run = host.turn.loop_state
    assert run is not None
    if working(host, due=due) or visible_input(host):
        return False
    return presentable(run) or only_decisions(host)


async def decide(
    host: ChatTurnHost, lifecycle: KernelLifecycle | None
) -> OrchestratorRunState:
    """Flush the ended siblings, write their ends and the suspensions,
    present the held questions, and set the turn ``running``, in the
    kernel's order (K:2855-2905)."""

    run = await host._load(host.turn.turn_id)
    batches = list(run.tool_batches)
    transcript = list(run.transcript)
    flushed: list[ToolResult] = []
    for index, batch in enumerate(batches):
        if batch.results_flushed:
            continue
        flushed.extend(buffered(batch))
        transcript, batches[index] = _flush_batch(transcript, batch, host.clock.now())
    run = await host._checkpoint(
        run,
        updates={
            "tool_batches": batches,
            "transcript": transcript,
            # The ended siblings' returned files, as a batch's end adds them.
            "artifact_refs": _merge_artifact_refs(run.artifact_refs, flushed),
        },
        command_id=f"chat-decide-flush:{run.state_version}",
    )
    run = await publish_ends(host, run, lifecycle)
    run, presented = _present(host, run)
    run = await host._commit(
        run,
        updates={"tool_batches": run.tool_batches, "transcript": run.transcript},
        command_id=f"chat-present:{run.state_version}",
        status="running",
    )
    run = await _publish_suspensions(host, run, presented, lifecycle)
    for entry in presented:
        await host._emit(
            lifecycle,
            "model_decision",
            run,
            {
                "internal_turn_id": run.active_internal_turn_id
                or entry.assistant_message_id,
                "decision": "interaction_received",
                "agent_label": host._tool_label(run, entry.tool_name),
                "question_summary": _interaction_question_summary(
                    entry.interaction_questions
                ),
            },
        )
    return run


def _present(
    host: ChatTurnHost, run: OrchestratorRunState
) -> tuple[OrchestratorRunState, list[ToolBatchEntry]]:
    """``_present_interactions``: a ``ToolInteractionMessage`` per held
    question not yet presented, idempotent by its message id."""

    now = host.clock.now()
    transcript = list(run.transcript)
    batches = list(run.tool_batches)
    presented: list[ToolBatchEntry] = []
    for batch_index, batch in enumerate(batches):
        entries = list(batch.entries)
        changed = False
        for entry_index, entry in enumerate(entries):
            if not _held(entry) or entry.presented or not entry.interaction_fingerprint:
                continue
            assert entry.interaction_id is not None
            message_id = f"interaction:{entry.call_id}:{entry.interaction_fingerprint}"
            presentation_id = _presentation_id(run, entry)
            message = ToolInteractionMessage(
                message_id=message_id,
                call_id=entry.call_id,
                tool_name=entry.tool_name,
                presentation_id=presentation_id,
                interaction_id=entry.interaction_id,
                interaction_fingerprint=entry.interaction_fingerprint,
                questions=entry.interaction_questions,
                artifact_refs=[],
                agent_label=host._tool_label(run, entry.tool_name),
                interaction_answers=entry.interaction_answers,
                created_at=now,
            )
            if not any(
                isinstance(item, ToolInteractionMessage)
                and item.message_id == message_id
                for item in transcript
            ):
                transcript.append(message)
            entries[entry_index] = entry.model_copy(
                update={"presented": True, "presentation_id": presentation_id}
            )
            presented.append(entries[entry_index])
            changed = True
        if changed:
            batches[batch_index] = batch.model_copy(update={"entries": entries})
    return (
        run.model_copy(update={"transcript": transcript, "tool_batches": batches}),
        presented,
    )


async def publish_ends(
    host: ChatTurnHost,
    run: OrchestratorRunState,
    lifecycle: KernelLifecycle | None,
) -> OrchestratorRunState:
    """The end frame of every ended entry of every batch not yet written:
    a Step's end closes entries in other batches (a join's parent)."""

    from execution.orchestrator.run_state import _batch_internal_turn_id

    for batch_index in range(len(run.tool_batches)):
        run = await host._publish_checkpointed_tool_terminals(
            run,
            batch_index,
            lifecycle=lifecycle,
            internal_turn_id=_batch_internal_turn_id(run.tool_batches[batch_index]),
        )
    return run


async def _publish_suspensions(
    host: ChatTurnHost,
    run: OrchestratorRunState,
    presented: list[ToolBatchEntry],
    lifecycle: KernelLifecycle | None,
) -> OrchestratorRunState:
    """``tool_execution_updated`` ``suspended`` for each newly presented
    entry (``_publish_checkpointed_suspensions``)."""

    for item in presented:
        batch_index, entry_index, entry = _locate(run, item.call_id)
        if entry.opaque_public_call_id is None:
            continue
        update_index = entry.public_update_index + 1
        await host._emit(
            lifecycle,
            "tool_execution_updated",
            run,
            {
                "public_event_id": (
                    f"public:{run.run_id}:{entry.opaque_public_call_id}:"
                    f"update:{update_index}"
                ),
                "call_id": entry.call_id,
                "public_call_id": entry.opaque_public_call_id,
                "internal_turn_id": run.active_internal_turn_id
                or entry.assistant_message_id,
                "tool_name": entry.tool_name,
                "agent_label": host._tool_label(run, entry.tool_name),
                "update_index": update_index,
                "status": "suspended",
                "partial_result": "",
            },
        )
        run = await _write_entry(
            host,
            run,
            batch_index,
            entry_index,
            {"public_update_index": update_index},
            command=f"public-tool-suspended:{entry.call_id}:{update_index}",
        )
    return run


def _locate(run: OrchestratorRunState, call_id: str) -> tuple[int, int, ToolBatchEntry]:
    for batch_index, batch in enumerate(run.tool_batches):
        for entry_index, entry in enumerate(batch.entries):
            if entry.call_id == call_id:
                return batch_index, entry_index, entry
    raise LookupError("no such tool entry")


async def _write_entry(
    host: ChatTurnHost,
    run: OrchestratorRunState,
    batch_index: int,
    entry_index: int,
    update: dict[str, object],
    *,
    command: str,
    turn_changes: dict[str, object] | None = None,
    status: str | None = None,
) -> OrchestratorRunState:
    batches = list(run.tool_batches)
    entries = list(batches[batch_index].entries)
    entries[entry_index] = entries[entry_index].model_copy(update=update)
    batches[batch_index] = batches[batch_index].model_copy(update={"entries": entries})
    return await host._commit(
        run,
        updates={"tool_batches": batches},
        command_id=command,
        turn_changes=turn_changes,
        status=status,
    )


# -- routing (4.5) -------------------------------------------------------------------

Routed = Literal["done", "rejected", "deferred"]


async def route(
    host: ChatTurnHost,
    run: OrchestratorRunState,
    batch_index: int,
    entry_index: int,
    call: ToolCall,
    assistant: AssistantMessage,
    lifecycle: KernelLifecycle | None,
) -> Routed:
    """A question tool's call, before any agent call (K:2051-2156)."""

    if call.tool_name == SURFACE_AGENT_QUESTIONS_TOOL_NAME:
        return await surface(
            host, run, batch_index, entry_index, call, assistant, lifecycle
        )
    return await ask_user(
        host, run, batch_index, entry_index, call, assistant, lifecycle
    )


async def _refuse(
    host: ChatTurnHost,
    run: OrchestratorRunState,
    batch_index: int,
    entry_index: int,
    call: ToolCall,
    code: str,
    text: str,
) -> Routed:
    await host._set_entry(
        run,
        batch_index,
        entry_index,
        state="terminal",
        result=_tool_error(call, code, text),
        command=f"chat-{code}:{call.call_id}",
    )
    return "rejected"


# -- pass on (4.5.1) -----------------------------------------------------------------


def _rule_ask_open(host: ChatTurnHost) -> bool:
    return any(card.open and card.kind == "rule_ask" for card in host.turn.questions)


async def surface(  # noqa: C901 - the kernel's checks, in its order
    host: ChatTurnHost,
    run: OrchestratorRunState,
    batch_index: int,
    entry_index: int,
    call: ToolCall,
    assistant: AssistantMessage,
    lifecycle: KernelLifecycle | None,
) -> Routed:
    """Pass a presented question on (``_suspend_for_surface_forward``): the
    surface entry and a ``passing_on`` card in one checkpoint (I0), then
    its start frames; the pass-on itself is sent from the turn wait."""

    entries = run.tool_batches[batch_index].entries
    if any(
        entry.call_id != call.call_id
        and entry.surface_for_call_record_id is not None
        and (entry.state != "terminal" or entry.opaque_public_call_id is not None)
        for entry in entries
    ):
        return await _refuse(
            host,
            run,
            batch_index,
            entry_index,
            call,
            "surface_batch_limit",
            "Only one Agent interaction may be forwarded per Assistant batch.",
        )
    definition = _surface_agent_questions_tool_definition(run)
    if list(Draft202012Validator(definition.input_schema).iter_errors(call.arguments)):
        return await _refuse(
            host,
            run,
            batch_index,
            entry_index,
            call,
            "invalid_tool_call",
            "surface_agent_questions arguments failed schema validation",
        )
    raw = call.arguments.get("presentation_id")
    located = _find_presented_entry_by_presentation(
        run, str(raw).strip() if raw is not None else None
    )
    if located is None:
        return await _refuse(
            host,
            run,
            batch_index,
            entry_index,
            call,
            "surface_target_not_presented",
            "The Agent interaction to forward is not currently awaiting a decision.",
        )
    _pb, _pe, parked = located
    step_id = parked.suspended_call_record_id
    if parked.interaction_id is None or step_id is None:
        return await _refuse(
            host,
            run,
            batch_index,
            entry_index,
            call,
            "surface_target_not_presented",
            "The Agent interaction to forward has no durable target.",
        )
    if _rule_ask_open(host):
        # One owner question at a time: the pass-on waits for the rule's ask.
        return "deferred"
    parent = _current_call(host, step_id)
    public_id = _opaque_public_call_id(run.run_id, call.call_id)
    card = TurnQuestion(
        interaction_id=parked.interaction_id,
        source="step",
        kind=_kind_of(parked),
        step_id=step_id,
        call_id=parent.call_id if parent is not None else None,
        round=parked.client_question_round or 0,
        message_id=assistant.message_id,
        status="passing_on",
        created_at=host.clock.now(),
    )
    run = await _write_entry(
        host,
        run,
        batch_index,
        entry_index,
        {
            "state": "input_required",
            "suspended_call_record_id": step_id,
            "surface_for_call_record_id": step_id,
            "presentation_id": _presentation_id(run, parked),
            "interaction_id": parked.interaction_id,
            "interaction_fingerprint": parked.interaction_fingerprint,
            "interaction_questions": parked.interaction_questions,
            "opaque_public_call_id": public_id,
        },
        command=f"chat-surface:{call.call_id}",
        turn_changes={"questions": [*host.turn.questions, card]},
        status="waiting",
    )
    await host._emit(
        lifecycle,
        "tool_execution_started",
        run,
        {
            "public_event_id": f"public:{run.run_id}:{public_id}:start",
            "call_id": call.call_id,
            "public_call_id": public_id,
            "internal_turn_id": run.active_internal_turn_id or assistant.message_id,
            "tool_name": call.tool_name,
            "agent_label": host._tool_label(run, call.tool_name),
            # The presentation id is private routing identity.
            "arguments": {},
        },
    )
    await host._emit(
        lifecycle,
        "model_decision",
        run,
        {
            "internal_turn_id": run.active_internal_turn_id or assistant.message_id,
            "decision": "forwarded_to_user",
            "agent_label": host._tool_label(run, parked.tool_name) or parked.tool_name,
            "question_summary": _interaction_question_summary(
                parked.interaction_questions
            ),
        },
    )
    return "done"


def _kind_of(entry: ToolBatchEntry) -> Literal["information", "permission", "sign_in"]:
    kinds = {question.interaction_kind for question in entry.interaction_questions}
    if "auth_challenge" in kinds or entry.state == "auth_required":
        return "sign_in"
    if kinds == {"policy_decision"}:
        return "permission"
    return "information"


def _current_call(host: ChatTurnHost, step_id: str) -> TurnCall | None:
    found = [
        call
        for call in host.turn.calls
        if call.step_id == step_id and call.result is None
    ]
    return found[-1] if found else None


@dataclass
class _PassOn:
    started: float
    next_at: float = 0.0
    wait: float = PASS_ON_FIRST_SECONDS
    refused: bool = False
    passing_since: float | None = None


@dataclass
class PassOns:
    """The pass-ons the turn sends (4.3.3, "The pass-on"): per card, when
    the next send is due, and whether the core refused one outright."""

    cards: dict[str, _PassOn] = field(default_factory=dict)

    def wait(self, now: float) -> float | None:
        due = [item.next_at - now for item in self.cards.values()]
        return max(0.0, min(due)) if due else None


async def send_pass_ons(host: ChatTurnHost, pass_ons: PassOns) -> None:
    """Send each ``passing_on`` card's pass-on that is due, then mark its
    Step due for the read that decides (no response code is proof)."""

    now = host.client_clock()
    open_ids = set()
    for card in host.turn.questions:
        if card.status != "passing_on" or card.step_id is None:
            continue
        open_ids.add(card.interaction_id)
        state = pass_ons.cards.get(card.interaction_id)
        if state is None:
            state = pass_ons.cards[card.interaction_id] = _PassOn(started=now)
        if state.next_at > now:
            continue
        outcome = await host.client.pass_on(
            host.session_id,
            card.interaction_id,
            waits=host.task,
            deadline=now + 30.0,
        )
        state.refused = state.refused or (outcome.status, outcome.code) in _REFUSED
        sent_at = host.client_clock()
        if state.passing_since is not None:
            # The 120-s resend of a pass-on the core holds as ``passing_on``.
            state.passing_since = sent_at
            state.next_at = sent_at + PASSING_ON_RESEND_SECONDS
        else:
            delay = state.wait
            if outcome.status == 429 and outcome.retry_after:
                delay = max(delay, outcome.retry_after)
            state.next_at = sent_at + delay
            state.wait = min(state.wait * 2, PASS_ON_MAX_SECONDS)
        host.notes.due.add(card.step_id)
    for interaction_id in list(pass_ons.cards):
        if interaction_id not in open_ids:
            del pass_ons.cards[interaction_id]


def pass_on_read(
    host: ChatTurnHost,
    pass_ons: PassOns,
    card: TurnQuestion,
    status: SessionStepStatus,
) -> Literal["failed", "keep"]:
    """A ``passing_on`` card's read when its question is ``held`` or
    ``passing_on`` (4.3.3). Still held: the pass-on is sent again on its
    backoff, or has failed once the core refused it outright or the
    failing limit passed. ``passing_on``: it is sent again after 120 s."""

    now = host.client_clock()
    state = pass_ons.cards.setdefault(card.interaction_id, _PassOn(started=now))
    current = questions.card_state(card, status.question_states)
    if current is None or current == "later":
        return "keep"
    if current.status == "held":
        state.passing_since = None
        if state.refused or now - state.started >= FAILING_LIMIT_SECONDS:
            return "failed"
    elif current.status == "passing_on" and state.passing_since is None:
        state.passing_since = now
        state.next_at = now + PASSING_ON_RESEND_SECONDS
    return "keep"


async def surface_failed(host: ChatTurnHost, card: TurnQuestion) -> None:
    """The pass-on was refused or never published: the card is dropped and
    the surface entry closes with ``surface_publication_failed``, in one
    checkpoint (a restart between the two would leave the entry waiting on
    no card); the question stays held and presented. The card was never
    shown, so it has no frames."""

    run = await host._load(host.turn.turn_id)
    batches = list(run.tool_batches)
    surfaces: list[str] = []
    for batch_index, batch in enumerate(batches):
        entries = list(batch.entries)
        for entry_index, entry in enumerate(entries):
            if (
                entry.surface_for_call_record_id == card.step_id
                and entry.interaction_id == card.interaction_id
                and entry.state != "terminal"
            ):
                call = ToolCall(
                    call_id=entry.call_id, tool_name=entry.tool_name, arguments={}
                )
                entries[entry_index] = entry.model_copy(
                    update={
                        "state": "terminal",
                        "buffered_terminal_result": _tool_error(
                            call,
                            SURFACE_PUBLICATION_FAILED,
                            _SURFACE_PUBLICATION_FAILED_TEXT,
                        ),
                    }
                )
                surfaces.append(entry.call_id)
        batches[batch_index] = batch.model_copy(update={"entries": entries})
    failed = ",".join(surfaces) or f"{card.interaction_id}:{card.round}"
    cards = [
        item.model_copy(
            update={"status": "dropped", "cause": "read", "decided_by": None}
        )
        if item.open and item.interaction_id == card.interaction_id
        else item
        for item in host.turn.questions
    ]
    await host._commit(
        run,
        updates={"tool_batches": batches},
        command_id=f"chat-surface-failed:{failed}",
        turn_changes={"questions": cards},
    )


def surface_ends(
    batches: list[ToolCallBatch],
    step_id: str,
    result_of: Callable[[ToolBatchEntry], ToolResult],
) -> list[ToolCallBatch]:
    """The batches with the Step's open surface entries ended, each with
    ``result_of(entry)``: for the caller to write in the same checkpoint
    as the Step's own change, so a restart sees both or neither."""

    out = list(batches)
    for batch_index, batch in enumerate(out):
        entries = list(batch.entries)
        changed = False
        for entry_index, entry in enumerate(entries):
            if entry.surface_for_call_record_id != step_id or entry.state == "terminal":
                continue
            entries[entry_index] = entry.model_copy(
                update={
                    "state": "terminal",
                    "buffered_terminal_result": result_of(entry),
                }
            )
            changed = True
        if changed:
            out[batch_index] = batch.model_copy(update={"entries": entries})
    return out


def follow_up_result(entry: ToolBatchEntry) -> ToolResult:
    """A published question's Step asked again: its surface entry's result,
    the kernel's follow-up text (K:754-800)."""

    from execution.orchestrator.models import TextPart

    return ToolResult(
        call_id=entry.call_id,
        tool_name=entry.tool_name,
        status="completed",
        content=[TextPart(text=FOLLOW_UP_TEXT)],
        artifact_refs=[],
    )


def end_result(result: ToolResult) -> Callable[[ToolBatchEntry], ToolResult]:
    """The Step's end result, as each of its surface entries' result."""

    def result_of(entry: ToolBatchEntry) -> ToolResult:
        return result.model_copy(
            update={"call_id": entry.call_id, "tool_name": entry.tool_name}
        )

    return result_of


# -- reply (4.5.2) -------------------------------------------------------------------


def join_target(run: OrchestratorRunState, call: ToolCall) -> str | None:
    """The Step a call of an agent tool replies on: the newest presented
    question of that tool (``_find_join_target``)."""

    return _find_join_target(run, call.tool_name)


async def join(
    host: ChatTurnHost,
    run: OrchestratorRunState,
    batch_index: int,
    entry_index: int,
    call: ToolCall,
    assistant: AssistantMessage,
    step_id: str,
    lifecycle: KernelLifecycle | None,
) -> Routed:
    """Store a join: a reply to the Step's held question, sent from the turn
    wait. The fifth join in a row is refused (``auto_reply_limit_reached``);
    a join that names files is refused before it (``steps._execute``)."""

    if run.consecutive_model_joins >= MAX_CONSECUTIVE_MODEL_JOINS:
        run = await host._set_entry(
            run,
            batch_index,
            entry_index,
            state="terminal",
            result=_tool_error(
                call, "auto_reply_limit_reached", _AUTO_REPLY_LIMIT_TEXT
            ),
            command=f"join-limit:{call.call_id}",
        )
        await host._emit(
            lifecycle,
            "model_decision",
            run,
            {
                "internal_turn_id": run.active_internal_turn_id or assistant.message_id,
                "decision": "no_progress",
                "agent_label": host._tool_label(run, call.tool_name),
                "question_summary": _interaction_question_summary(
                    _parked_interaction_questions(run, step_id)
                ),
                "reason": "auto_reply_limit_reached",
            },
        )
        return "rejected"
    parent = _current_call(host, step_id)
    # The newest presented question of the Step: after a reply and a re-ask
    # it is the last join's, at the next round.
    parked = next(
        (
            entry
            for batch in reversed(run.tool_batches)
            for entry in reversed(batch.entries)
            if entry.suspended_call_record_id == step_id
            and _held(entry)
            and entry.presented
        ),
        None,
    )
    assert parent is not None and parked is not None
    from chat.orchestrator import turns

    index = len(host.turn.calls)
    stored = TurnCall(
        call_id=turns.call_id(host.turn.turn_id, index),
        tool_name=call.tool_name,
        arguments=dict(call.arguments),
        step_id=step_id,
        agent_id=parent.agent_id,
        skill_id=parent.skill_id,
        send_body=None,
        model_call_id=call.call_id,
        assistant_message_id=assistant.message_id,
        join_of=parent.call_id,
        reply_id=f"{call.call_id}:reply",
    )
    run = await _write_entry(
        host,
        run,
        batch_index,
        entry_index,
        {
            "state": "accepted",
            "opaque_public_call_id": stored.call_id,
            # The join takes the parent's question: a re-ask moves it on.
            "suspended_call_record_id": step_id,
            "interaction_id": parked.interaction_id,
            "client_question_round": parked.client_question_round,
        },
        command=f"chat-join:{call.call_id}",
        turn_changes={"calls": [*host.turn.calls, stored]},
        status="waiting",
    )
    run = await host._checkpoint(
        run,
        updates={"consecutive_model_joins": run.consecutive_model_joins + 1},
        command_id=f"join-count:{call.call_id}",
    )
    await host._emit(
        lifecycle,
        "tool_execution_started",
        run,
        {
            "call_id": call.call_id,
            "public_call_id": stored.call_id,
            "internal_turn_id": run.active_internal_turn_id or assistant.message_id,
            "tool_name": call.tool_name,
            "agent_label": host._tool_label(run, call.tool_name),
            "arguments": call.arguments,
        },
    )
    return "done"


def _join_code(outcome: CallOutcome | ClientApiError) -> tuple[str, str]:
    status = getattr(outcome, "status", None)
    code = getattr(outcome, "code", None)
    if (status, code) == (409, "reply_limit_reached"):
        return "auto_reply_limit_reached", _AUTO_REPLY_LIMIT_TEXT
    if (status, code) in _REFUSED:
        return "join_target_not_interactive", _JOIN_NOT_INTERACTIVE_TEXT
    if status in (409, 422) and code in ("request_conflict", None) or status == 422:
        return "invalid_tool_call", _REPLY_INVALID_TEXT
    return "model_reply_dispatch_failed", _REPLY_FAILED_TEXT


async def send_replies(host: ChatTurnHost, open_calls: set[str]) -> None:
    """Send each join with no receipt: ``POST .../reply`` with its stored
    ``reply_id`` and text (a retry never sends it twice). A 202 makes its
    entry ``waiting_external``; a refusal ends the join with the kernel's
    join failure code, after a read for a failure that may have committed."""

    from chat.orchestrator.client import SessionGone

    for call in list(host.turn.calls):
        if (
            call.join_of is None
            or call.receipt_at is not None
            or call.result is not None
        ):
            continue
        parent_entry = _parent_question(host, call)
        assert call.reply_id is not None and call.model_call_id is not None
        if parent_entry is None:
            await _end_join(
                host, call, "join_target_not_interactive", _JOIN_NOT_INTERACTIVE_TEXT
            )
            continue
        qid, round_ = parent_entry
        try:
            await host.client.reply(
                host.session_id,
                qid,
                reply_id=call.reply_id,
                text=str(call.arguments.get("task", "")),
                waits=host.task,
                deadline=host.client_clock() + 120.0,
            )
        except SessionGone:
            raise
        except ClientApiError as error:
            code, text = _join_code(error)
            fields: dict[str, Any] = {}
            if isinstance(error, ClientApiRefused) and error.code is not None:
                fields["code"] = log_id(error.code)
            logger.emit(
                E.CHAT_TURN_FAILED,
                turn_id=log_id(host.turn.turn_id),
                error_class=type(error).__name__,
                stage="reply",
                **fields,
            )
            if code == "model_reply_dispatch_failed" and await _replied(
                host, call, qid, round_
            ):
                await _replied_external(host, call, open_calls)
                continue
            await _end_join(host, call, code, text)
            continue
        await _replied_external(host, call, open_calls)


def _parent_question(host: ChatTurnHost, call: TurnCall) -> tuple[str, int] | None:
    run = host.turn.loop_state
    assert run is not None
    for batch in run.tool_batches:
        for entry in batch.entries:
            if entry.call_id == call.model_call_id and entry.interaction_id:
                return entry.interaction_id, entry.client_question_round or 0
    return None


async def _replied(host: ChatTurnHost, call: TurnCall, qid: str, round_: int) -> bool:
    """Whether a failed reply was committed: the read shows ``replied`` at
    the entry's round (``session/facade.py:192-195``)."""

    try:
        status = await host.client.read_step(
            host.session_id,
            call.step_id,
            waits=host.task,
            deadline=host.client_clock() + 30.0,
        )
    except ClientApiError as error:
        # Unknown: the join ends failed, and the Step's next read shows
        # whether the reply landed.
        logger.emit(
            E.CHAT_TURN_FAILED,
            turn_id=log_id(host.turn.turn_id),
            error_class=type(error).__name__,
            stage="reply_read",
        )
        return False
    return any(
        state.question_id == qid and state.round == round_ and state.status == "replied"
        for state in status.question_states
    )


async def _replied_external(
    host: ChatTurnHost, call: TurnCall, open_calls: set[str]
) -> None:
    """The reply went out: the join waits on the agent, and the questions
    it replied to move on with it, in the same checkpoint. The Step's
    earlier held entries (the parent's, an earlier join's) are no longer
    presented or held: the join stands for the Step, and only its entry
    takes the agent's next question."""

    run = await host._load(host.turn.turn_id)
    batches = list(run.tool_batches)
    for batch_index, batch in enumerate(batches):
        entries = list(batch.entries)
        for entry_index, entry in enumerate(entries):
            if entry.call_id == call.model_call_id:
                entries[entry_index] = entry.model_copy(
                    update={"state": "waiting_external"}
                )
            elif entry.suspended_call_record_id == call.step_id and _held(entry):
                entries[entry_index] = entry.model_copy(
                    update={"state": "waiting_external"}
                )
        batches[batch_index] = batch.model_copy(update={"entries": entries})
    await host._commit(
        run,
        updates={"tool_batches": batches},
        command_id=f"chat-replied:{call.call_id}",
        turn_changes={
            "calls": host.calls_with(call.call_id, receipt_at=host.clock.now())
        },
    )
    open_calls.add(call.call_id)
    host.notes.watch.add(call.step_id)


async def _end_join(host: ChatTurnHost, call: TurnCall, code: str, text: str) -> None:
    assert call.model_call_id is not None
    tool_call = ToolCall(
        call_id=call.model_call_id, tool_name=call.tool_name, arguments={}
    )
    result = _tool_error(tool_call, code, text)
    run = await host._load(host.turn.turn_id)
    batch_index, entry_index, _entry = _locate(run, call.model_call_id)
    await host._set_entry(
        run,
        batch_index,
        entry_index,
        state="terminal",
        result=result,
        command=f"chat-join-failed:{call.call_id}",
        turn_changes={
            "calls": host.calls_with(
                call.call_id,
                step_state="refused",
                result=result.model_dump(mode="json"),
            )
        },
    )


# -- ask the person (4.11) -----------------------------------------------------------


def ask_interaction_id(host: ChatTurnHost, call_id: str) -> str:
    run = host.turn.loop_state
    assert run is not None
    return host._stable_id(run, "ask", call_id)


async def ask_user(  # noqa: C901 - the kernel's checks, in its order
    host: ChatTurnHost,
    run: OrchestratorRunState,
    batch_index: int,
    entry_index: int,
    call: ToolCall,
    assistant: AssistantMessage,
    lifecycle: KernelLifecycle | None,
) -> Routed:
    """``request_user_input``: a card of the orchestrator's own, queued
    behind any shown card (4.5.5)."""

    if list(
        Draft202012Validator(
            REQUEST_USER_INPUT_TOOL_DEFINITION.input_schema
        ).iter_errors(call.arguments)
    ):
        return await _refuse(
            host,
            run,
            batch_index,
            entry_index,
            call,
            "invalid_tool_call",
            "request_user_input arguments failed schema validation",
        )
    choices = _request_user_input_choices(call.arguments)
    if any(_has_ellipsis_placeholder(choice) for choice in choices):
        return await _refuse(
            host,
            run,
            batch_index,
            entry_index,
            call,
            "invalid_tool_call",
            "request_user_input choices contain placeholder text (...). Provide "
            "real, mutually exclusive answers or omit choices for free-form input.",
        )
    if _has_presented_interactions(run):
        return await _refuse(
            host,
            run,
            batch_index,
            entry_index,
            call,
            "invalid_tool_call",
            _REQUEST_USER_INPUT_PENDING_AGENT_QUESTIONS_ERROR,
        )
    question = str(call.arguments.get("question") or "").strip()
    interaction_id = ask_interaction_id(host, call.call_id)
    public_id = _opaque_public_call_id(run.run_id, call.call_id)
    hours = host.deps.ask_deadline_hours
    now = host.clock.now()
    request = questions.user_input_request(
        interaction_id, question, choices, host.deps.frames.public_text
    )
    card = TurnQuestion(
        interaction_id=interaction_id,
        source="user_input",
        kind="user_input",
        call_id=call.call_id,
        message_id=assistant.message_id,
        status="queued",
        requests=[request],
        created_at=now,
        expires_at=None if hours is None else now + timedelta(hours=hours),
    )
    run = await _write_entry(
        host,
        run,
        batch_index,
        entry_index,
        {"state": "input_required", "opaque_public_call_id": public_id},
        command=f"ask-user:{call.call_id}",
        turn_changes={"questions": [*host.turn.questions, card]},
        status="waiting",
    )
    if run.consecutive_model_joins:
        run = await host._checkpoint(
            run,
            updates={"consecutive_model_joins": 0},
            command_id=f"join-reset-ask:{call.call_id}",
        )
    await host._emit(
        lifecycle,
        "tool_execution_started",
        run,
        {
            "public_event_id": f"public:{run.run_id}:{public_id}:start",
            "call_id": call.call_id,
            "public_call_id": public_id,
            "internal_turn_id": run.active_internal_turn_id or assistant.message_id,
            "tool_name": call.tool_name,
            "agent_label": host._tool_label(run, call.tool_name),
            "arguments": call.arguments,
        },
    )
    return "done"


async def apply_decisions(host: ChatTurnHost) -> bool:
    """Apply each stored decision of an open ``request_user_input`` card
    (the task alone applies them, 4.11). Returns whether the turn ends:
    a cancel or an expiry sets ``host.question_end``."""

    if not host.decisions_due:
        return False
    host.decisions_due = False
    applied = False
    for card in list(host.turn.questions):
        if card.source != "user_input":
            continue
        if not card.open:
            # Stored closed before its entry ended (a restart between the
            # two): finish what the close began.
            applied = await _finish_closed(host, card) or applied
            continue
        decision = await host.deps.decisions.get(card.interaction_id)
        if decision is None:
            continue
        applied = True
        await _apply_decision(host, card, decision)
    return applied


async def _finish_closed(host: ChatTurnHost, card: TurnQuestion) -> bool:
    """A closed ``request_user_input`` card whose entry is still open: an
    answer becomes its result; a cancel or an expiry ends the turn."""

    if card.call_id is None or card.status == "dropped":
        return False
    run = host.turn.loop_state
    assert run is not None
    _batch, _index, entry = _locate(run, card.call_id)
    if entry.state == "terminal":
        return False
    if card.status == "answered":
        await _end_ask(host, card, next(iter((card.answer or {}).values()), ""))
    elif host.question_end is None:
        host.question_end = "expired" if card.status == "expired" else "canceled"
    return True


async def _apply_decision(
    host: ChatTurnHost, card: TurnQuestion, decision: QuestionDecision
) -> None:
    if decision.kind == "answer":
        texts = decision.answers or {}
        answer = next(iter(texts.values()), "")
        closed = await _store_card(
            host,
            card,
            {
                "status": "answered",
                "cause": "card",
                "decided_by": "answered",
                "interaction_version": card.interaction_version + 1,
                "answer": texts,
            },
        )
        if card.status == "shown":
            await questions.write_close(
                host.deps.frames, host.turn, closed, "responded", None, resumed=True
            )
        await _end_ask(host, card, answer)
        return
    status = "expired" if decision.kind == "expiry" else "canceled"
    closed = await _store_card(
        host,
        card,
        {
            "status": status,
            "cause": decision.kind,
            "decided_by": decision.kind,
            "interaction_version": card.interaction_version + 1,
        },
    )
    if card.status == "shown":
        await questions.write_close(
            host.deps.frames, host.turn, closed, status, None, resumed=False
        )
    if host.question_end is None:
        host.question_end = "expired" if decision.kind == "expiry" else "canceled"


async def _store_card(
    host: ChatTurnHost, card: TurnQuestion, update: dict[str, object]
) -> TurnQuestion:
    closed = card.model_copy(update=update)
    cards = list(host.turn.questions)
    index = next(
        i
        for i, item in enumerate(cards)
        if item.open and item.interaction_id == card.interaction_id
    )
    cards[index] = closed
    await host._write({"questions": cards})
    return closed


async def _end_ask(host: ChatTurnHost, card: TurnQuestion, answer: str) -> None:
    """The answer becomes the tool's result (``supervisor_answer_observation``)."""

    assert card.call_id is not None
    run = await host._load(host.turn.turn_id)
    batch_index, entry_index, entry = _locate(run, card.call_id)
    if entry.state == "terminal":
        return
    observation = supervisor_answer_observation(
        run.run_id, card.call_id, answer, host.clock.now()
    )
    await host._set_entry(
        run,
        batch_index,
        entry_index,
        state="terminal",
        result=observation.outcome,
        public_id=entry.opaque_public_call_id,
        command=f"ask-answered:{card.call_id}",
    )


async def expire_asks(host: ChatTurnHost) -> float | None:
    """Insert the expiry decision of each ``request_user_input`` card past
    its ``expires_at`` (an answer already inserted wins); return the wait
    to the next expiry."""

    now = host.clock.now()
    wait: float | None = None
    for card in host.turn.questions:
        if card.source != "user_input" or not card.open or card.expires_at is None:
            continue
        if card.expires_at > now:
            left = (card.expires_at - now).total_seconds()
            wait = left if wait is None else min(wait, left)
            continue
        await host.deps.decisions.insert(
            QuestionDecision(
                interaction_id=card.interaction_id,
                room_id=host.turn.room_id,
                turn_id=host.turn.turn_id,
                kind="expiry",
                created_at=now,
            )
        )
        host.decisions_due = True
        wait = 0.0
    return wait


async def settle_asks(host: ChatTurnHost) -> None:
    """Before a ``run_settled`` with a ``request_user_input`` card open
    (4.10): its cancel decision is inserted; an answer inserted first wins
    and closes the card answered, so the port's accept stays true."""

    for card in [item for item in host.turn.questions if item.open]:
        if card.source != "user_input":
            continue
        decision = await host.deps.decisions.insert(
            QuestionDecision(
                interaction_id=card.interaction_id,
                room_id=host.turn.room_id,
                turn_id=host.turn.turn_id,
                kind="cancel",
                created_at=host.clock.now(),
            )
        )
        if decision.kind != "answer":
            continue
        closed = await _store_card(
            host,
            card,
            {
                "status": "answered",
                "cause": "card",
                "decided_by": "answered",
                "interaction_version": card.interaction_version + 1,
                "answer": decision.answers,
            },
        )
        if card.status == "shown":
            await questions.write_close(
                host.deps.frames, host.turn, closed, "responded", None, resumed=True
            )


# -- drop (4.5.3) --------------------------------------------------------------------


async def drop_parked(
    host: ChatTurnHost, run: OrchestratorRunState
) -> OrchestratorRunState:
    """A final answer with held questions: each held Step is canceled by id
    and its entries close ``interaction_abandoned``, or with the agent's
    own result if the Step ended first. A card of a dropped Step closes
    first (4.10)."""

    steps = {
        entry.suspended_call_record_id
        for batch in run.tool_batches
        for entry in batch.entries
        if entry.state != "terminal" and entry.suspended_call_record_id
    }
    for step_id in sorted(steps):
        for card in questions.open_cards(host, step_id):
            action = "canceled" if card.status == "shown" else "drop"
            await questions.close_card(host, card, action, None, cause="drop")
        ended, cancel_pending = await _cancel_held(host, step_id)
        run = await _close_step_entries(host, step_id, ended, cancel_pending)
    return run


async def _cancel_held(
    host: ChatTurnHost, step_id: str
) -> tuple[SessionStepStatus | None, bool]:
    """Cancel a held Step by id: the Step's own end when it ended first,
    and whether the cancel must be sent again at the turn's end."""

    from chat.orchestrator.client import SessionGone
    from chat.orchestrator.steps import WAITING_CALL_SECONDS
    from chat.orchestrator.stream import ENDED_STATES

    try:
        status = await host.client.cancel_step(
            host.session_id,
            step_id,
            waits=host.task,
            deadline=host.client_clock() + WAITING_CALL_SECONDS,
        )
    except SessionGone:
        # The Session's close ended its Steps.
        return None, False
    except ClientApiError as exc:
        logger.emit(
            E.CHAT_STEP_CANCEL_FAILED,
            turn_id=log_id(host.turn.turn_id),
            step_id=log_id(step_id),
            error_class=type(exc).__name__,
        )
        if isinstance(exc, ClientApiRefused):
            return None, exc.status != 404
        return None, True
    if status.state in ENDED_STATES and not _canceled(status):
        return status, False
    return None, False


def _canceled(status: SessionStepStatus) -> bool:
    """Whether the cancel ended the Step: then its entries are abandoned
    (``_parked_closeout_result``'s local cancellation)."""

    reason = status.reason or ""
    return (
        status.state == "canceled"
        or reason == "canceled"
        or reason.startswith("canceled:")
    )


async def _close_step_entries(
    host: ChatTurnHost,
    step_id: str,
    ended: SessionStepStatus | None,
    cancel_pending: bool,
) -> OrchestratorRunState:
    from chat.orchestrator.steps import step_tool_result

    run = await host._load(host.turn.turn_id)
    calls = list(host.turn.calls)
    batches = list(run.tool_batches)
    for batch_index, batch in enumerate(batches):
        entries = list(batch.entries)
        for entry_index, entry in enumerate(entries):
            if entry.state == "terminal" or entry.suspended_call_record_id != step_id:
                continue
            result = (
                step_tool_result(entry.call_id, entry.tool_name, ended)
                if ended is not None
                else _abandoned(entry)
            )
            entries[entry_index] = entry.model_copy(
                update={"state": "terminal", "buffered_terminal_result": result}
            )
            for index, call in enumerate(calls):
                if call.model_call_id == entry.call_id and call.result is None:
                    calls[index] = call.model_copy(
                        update={
                            "result": result.model_dump(mode="json"),
                            "step_state": ended.state if ended else "canceled",
                            "cancel_pending": cancel_pending,
                        }
                    )
        batches[batch_index] = batch.model_copy(update={"entries": entries})
    return await host._commit(
        run,
        updates={"tool_batches": batches},
        command_id=f"chat-drop:{step_id}",
        turn_changes={"calls": calls},
    )


def _abandoned(entry: ToolBatchEntry) -> ToolResult:
    return ToolResult(
        call_id=entry.call_id,
        tool_name=entry.tool_name,
        status="canceled",
        content=[],
        artifact_refs=[],
        error_code="interaction_abandoned",
    )


def has_parked(run: OrchestratorRunState) -> bool:
    return any(
        entry.state != "terminal" and entry.suspended_call_record_id
        for batch in run.tool_batches
        for entry in batch.entries
    )


__all__ = [
    "FOLLOW_UP_TEXT",
    "JOIN_FILES_TEXT",
    "QUESTION_TOOLS",
    "SUPERVISOR_HITL",
    "PassOns",
    "apply_decisions",
    "ask_user",
    "settle_asks",
    "decide",
    "drop_parked",
    "end_result",
    "follow_up_result",
    "surface_ends",
    "expire_asks",
    "has_parked",
    "join",
    "join_target",
    "pass_on_read",
    "publish_ends",
    "route",
    "send_pass_ons",
    "send_replies",
    "should_decide",
    "surface",
    "surface_failed",
]
