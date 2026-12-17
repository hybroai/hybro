"""Shared typed/untyped interaction parking for execute, continuation, and recovery."""

from __future__ import annotations

import inspect
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any, Literal

from pydantic import ValidationError

from common.dto.delivery import (
    DeliveryEmitStatus,
    HITLRequestEvent,
    HITLResolvedEvent,
)
from common.dto.hitl import A2AInteractionSpec, HITLQuestionAnswer
from common.observability import events as E
from common.observability.logging import log_id
from common.utils.logger import get_logger

from ..models import TextPart, ToolResult
from ..persistence import TERMINAL_RUN_STATUSES
from .errors import ObservationIngressError, RecoverableCheckpointError
from .hitl_prompt import (
    prompt_type_for_question,
    public_answer_text,
    public_question_fields,
)
from .ledger import apply_observation, transition_call
from .models import (
    TERMINAL_AGENT_CALL_STATES,
    A2AClientReplyBinding,
    A2AObservationInboxRecord,
    AgentCallLedgerRecord,
    NormalizedA2AObservation,
)
from .ports import HITLApplicationPort, NormalizedObservationRecorder

logger = get_logger(__name__)

InteractionParkKind = Literal["typed_waiting", "untyped_completed", "invalid_failed"]

CasFn = Callable[[AgentCallLedgerRecord, int], Awaitable[AgentCallLedgerRecord]]
CanonicalHITLControlPublisher = Callable[[str, str, str, list[str]], Awaitable[None]]


def _digest_json(value: object) -> str:
    canonical = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return sha256(canonical.encode()).hexdigest()


def _canonical_public_call_id(record: AgentCallLedgerRecord, run: Any) -> str:
    public_call_id = next(
        (
            entry.opaque_public_call_id
            for batch in getattr(run, "tool_batches", [])
            for entry in batch.entries
            if entry.call_id == record.invocation_id and entry.opaque_public_call_id
        ),
        None,
    )
    if not public_call_id:
        raise RuntimeError("canonical HITL call has no opaque public identity")
    return str(public_call_id)


def public_activity_message_id(
    record: AgentCallLedgerRecord,
    run: Any | None = None,
) -> str:
    call_id = (
        _canonical_public_call_id(record, run)
        if run is not None
        else record.invocation_id
    )
    return f"orchestrator:{record.run_id}:{call_id}"


def _canonical_agent_label(record: AgentCallLedgerRecord, run: Any) -> str:
    catalog = getattr(run, "tool_catalog", None)
    entry = next(
        (
            item
            for item in (catalog.entries if catalog is not None else [])
            if item.definition.name == record.tool_name
        ),
        None,
    )
    if entry is None:
        raise RuntimeError("canonical HITL call has no frozen Agent identity")
    label = (entry.agent_display_name or entry.definition.label).strip()
    if not label:
        raise RuntimeError("canonical HITL call has an empty public Agent label")
    return label[:160]


def _public_text(
    value: str,
    *,
    limit: int,
    secret_values: tuple[str, ...],
) -> str:
    from execution.orchestrator.public_text import sanitize_public_text

    return sanitize_public_text(value, secret_values=secret_values)[:limit]


def public_agent_label(
    record: AgentCallLedgerRecord,
    run: Any,
    *,
    secret_values: tuple[str, ...] = (),
) -> str:
    return _public_text(
        _canonical_agent_label(record, run),
        limit=160,
        secret_values=secret_values,
    )


async def _emit_delivery_event(
    delivery: Any,
    event: HITLRequestEvent | HITLResolvedEvent,
    *,
    canonical: bool,
) -> None:
    checked = getattr(delivery, "emit_checked", None)
    if canonical and callable(checked):
        status = checked(event)
        if inspect.isawaitable(status):
            status = await status
        if status not in {
            DeliveryEmitStatus.DELIVERED,
            DeliveryEmitStatus.ALREADY_DELIVERED,
        }:
            raise RuntimeError(
                f"canonical {event.event_type} was not durably delivered"
            )
        return
    result = delivery.emit(event)
    if inspect.isawaitable(result):
        result = await result
    if canonical and result is not True:
        raise RuntimeError(f"canonical {event.event_type} was not durably delivered")


def continuation_in_flight(call: AgentCallLedgerRecord) -> bool:
    """The call holds an answer's or a client reply's continuation."""
    command = call.continuation_command
    if command is None:
        return False
    return call.answer_applied is not None or command.reply_id is not None


def held_reply(call: AgentCallLedgerRecord) -> A2AClientReplyBinding | None:
    """The binding of the reply command the call holds, if any."""
    command = call.continuation_command
    if command is None or command.reply_id is None:
        return None
    return next(
        (
            binding
            for binding in call.client_replies
            if binding.command_id == command.command_id
        ),
        None,
    )


def acknowledge_reply(
    call: AgentCallLedgerRecord, *, at: datetime
) -> AgentCallLedgerRecord:
    """Set the held reply's proof of delivery, once, for the caller's next CAS."""
    binding = held_reply(call)
    if binding is None or binding.acknowledged_at is not None:
        return call
    replies = [
        item.model_copy(update={"acknowledged_at": at})
        if item.command_id == binding.command_id
        else item
        for item in call.client_replies
    ]
    return call.model_copy(update={"client_replies": replies})


def unproven_re_ask(
    call: AgentCallLedgerRecord, observation: NormalizedA2AObservation
) -> bool:
    """The replied question again, before the Agent acknowledged the reply.

    Such a row may be a stale snapshot of the task, so it opens no round.
    """
    binding = held_reply(call)
    if binding is None or binding.acknowledged_at is not None:
        return False
    raw_spec = observation.interaction_spec
    if raw_spec is None:
        return False
    try:
        interaction = A2AInteractionSpec.model_validate(raw_spec)
        fingerprint = _digest_json(interaction.model_dump(mode="json"))
    except (ValidationError, ValueError):
        return False
    return (
        interaction.interaction_id == binding.interaction_id
        and fingerprint == binding.interaction_fingerprint
    )


# The Agent asked again a question its call had already moved past (#332).
AGENT_QUESTION_REPEATED = "agent_question_repeated"
_QUESTION_REPEATED_TEXT = (
    "The Agent asked again a question this call had already moved past."
)
_QUESTION_REPEATED_ERROR = "The Agent asked again a superseded question."
_SUPERSEDED = "superseded_by_new_interaction"

RepeatedQuestionWrite = Literal["fence_failed", "refused", "written"]
FenceFn = Callable[[AgentCallLedgerRecord], Awaitable[AgentCallLedgerRecord | None]]


async def repeats_superseded_question(
    call: AgentCallLedgerRecord,
    observation: NormalizedA2AObservation,
    hitl: HITLApplicationPort | None,
) -> bool:
    """The Agent asks again a question this call itself superseded.

    True only for a typed question whose stored interaction this call
    abandoned as ``superseded_by_new_interaction`` under the same
    fingerprint. Parking it again would hang: the abandoned interaction can
    never be activated. A read error propagates; it never reads as False.
    """
    if hitl is None:
        return False
    if observation.event_kind not in {"input_required", "auth_required"}:
        return False
    if call.state in TERMINAL_AGENT_CALL_STATES:
        return False
    raw_spec = observation.interaction_spec
    if raw_spec is None:
        return False
    try:
        interaction = A2AInteractionSpec.model_validate(raw_spec)
        fingerprint = _digest_json(interaction.model_dump(mode="json"))
    except (ValidationError, ValueError):
        return False
    abandoned = await hitl.abandonment(interaction.interaction_id)
    return (
        abandoned is not None
        and abandoned.call_record_id == call.call_record_id
        and abandoned.fingerprint == fingerprint
        and abandoned.reason == _SUPERSEDED
    )


def repeated_question_observation(
    call: AgentCallLedgerRecord, observation: NormalizedA2AObservation
) -> NormalizedA2AObservation:
    """The terminal row that fails a call for a repeated superseded question.

    Its content carries no observation id or time, so two rows written for
    one re-ask under different observation ids settle the call once, by its
    terminal result digest.
    """
    return NormalizedA2AObservation(
        observation_id=f"question-repeated-{observation.observation_id}",
        call_record_id=call.call_record_id,
        source_kind="inspection",
        source_identity=f"question-repeated:{observation.observation_id}",
        binding_scope=call.endpoint_scope_digest,
        event_kind="terminal",
        observed_at=datetime.now(UTC),
        task_id=call.a2a_task_id,
        context_id=call.a2a_context_id,
        status="failed",
        content=[TextPart(text=_QUESTION_REPEATED_TEXT)],
        error_code=AGENT_QUESTION_REPEATED,
        error_message=_QUESTION_REPEATED_ERROR,
    )


async def fail_repeated_question(
    call: AgentCallLedgerRecord,
    observation: NormalizedA2AObservation,
    *,
    observations: NormalizedObservationRecorder,
    fence: FenceFn,
    cas: CasFn,
) -> tuple[RepeatedQuestionWrite, AgentCallLedgerRecord | None]:
    """Fail the call through a terminal inbox row, as no-progress does.

    ``fence`` is the site's own check that it may still write: it returns the
    call to apply from, or None to stop. On ``fence_failed`` the recorded row
    stays pending for the ingress to drain. ``refused`` returns the fenced
    call: a renewal moves its version. ``written`` returns the persisted call
    or the CAS winner; an error from ``cas`` propagates. The row is marked the
    executor's outcome when this write applied it, so the ingress delivers it
    to a suspended Run.
    """
    _, inbox_record = await observations.record(
        repeated_question_observation(call, observation)
    )
    fenced = await fence(call)
    if fenced is None:
        return "fence_failed", None
    row = inbox_record.observation
    if (
        row.event_kind != "terminal"
        or row.artifact_refs
        or inbox_record.state == "claimed"
        or inbox_record.delivery_route == "observation_sink"
    ):
        return "refused", fenced
    if fenced.state in TERMINAL_AGENT_CALL_STATES:
        return "written", fenced
    failed = apply_observation(
        fenced,
        row,
        recent_limit=fenced.runtime_policy.recent_observation_id_limit,
    )
    if failed.continuation_command is not None:
        failed = failed.model_copy(update={"continuation_state": "accepted"})
    persisted = await cas(failed, fenced.state_version)
    await _mark_repeated_question_outcome(observations, inbox_record, persisted, failed)
    return "written", persisted


async def _mark_repeated_question_outcome(
    observations: NormalizedObservationRecorder,
    inbox_record: A2AObservationInboxRecord,
    persisted: AgentCallLedgerRecord,
    failed: AgentCallLedgerRecord,
) -> None:
    observation_id = inbox_record.observation.observation_id
    if (
        inbox_record.delivery_route == "unresolved"
        and inbox_record.delivery_state == "pending"
        and persisted.terminal_result_digest is not None
        and observation_id in persisted.recent_observation_ids
        and persisted.terminal_result_digest == failed.terminal_result_digest
    ):
        try:
            await observations.mark_executor_outcome(
                observation_id, outcome_digest=persisted.terminal_result_digest
            )
        except ObservationIngressError:
            # The observations phase took the row after the call CAS; it
            # finishes the row, and the call is final either way.
            logger.emit(
                E.A2A_EXECUTOR_OUTCOME_ROW_TAKEN,
                call_record_id=log_id(persisted.call_record_id),
                observation_id=log_id(observation_id),
            )


async def park_call_for_interaction(
    *,
    call: AgentCallLedgerRecord,
    observation: NormalizedA2AObservation,
    hitl: HITLApplicationPort | None,
    cas: CasFn,
) -> tuple[AgentCallLedgerRecord, InteractionParkKind]:
    """Park a call on an interaction observation.

    Typed specs → ``input_required`` / ``auth_required`` with activated HITL.
    The A2A adapter derives a free-text spec from a plain ``input-required``
    status message, so those questions take the typed path too.
    Missing spec (plain ``auth-required``, or no question text) → completed
    tool result carrying whatever the Agent sent.
    Invalid spec → fail-closed failed terminal.
    """
    raw_spec = observation.interaction_spec
    if raw_spec is not None:
        if hitl is None:
            raise RuntimeError("HITL port not bound but interaction spec received")
        try:
            interaction = A2AInteractionSpec.model_validate(raw_spec)
            fingerprint = _digest_json(interaction.model_dump(mode="json"))
        except (ValidationError, ValueError):
            failed = await _invalid_failed(call, observation, cas=cas)
            return failed, "invalid_failed"
        waiting = await _typed_waiting(
            call,
            observation,
            hitl=hitl,
            interaction=interaction,
            fingerprint=fingerprint,
            cas=cas,
        )
        return waiting, "typed_waiting"

    if continuation_in_flight(call) and observation.event_kind in {
        "input_required",
        "auth_required",
    }:
        # Mid-continuation inspect/send can see input_required with a cleared
        # status.message (no typed spec). Completing that as an untyped tool
        # result ends the call and the kernel narrates the ask as a final
        # answer — breaking multi-round typed HITL.
        raise RecoverableCheckpointError(
            "refusing untyped interaction completion during HITL continuation"
        )

    completed = await _untyped_completed(call, observation, cas=cas)
    return completed, "untyped_completed"


async def _typed_waiting(
    call: AgentCallLedgerRecord,
    observation: NormalizedA2AObservation,
    *,
    hitl: HITLApplicationPort,
    interaction: A2AInteractionSpec,
    fingerprint: str,
    cas: CasFn,
) -> AgentCallLedgerRecord:
    waiting_state = (
        observation.event_kind
        if observation.event_kind in {"input_required", "auth_required"}
        else "input_required"
    )

    def parked_on_question(record: AgentCallLedgerRecord) -> bool:
        return (
            record.state == waiting_state
            and record.pending_interaction_id == interaction.interaction_id
            and record.interaction_fingerprint == fingerprint
        )

    if parked_on_question(call):
        activated = await hitl.activate(
            interaction.interaction_id,
            call_record_id=call.call_record_id,
            interaction_fingerprint=fingerprint,
        )
        if activated not in {"accepted", "replayed"}:
            raise RecoverableCheckpointError(
                f"HITL interaction {interaction.interaction_id!r} could not be activated"
            )
        return call

    pending = apply_observation(
        call,
        observation,
        recent_limit=call.runtime_policy.recent_observation_id_limit,
    )
    pending = pending.model_copy(update={"claim_owner": None, "claim_expires_at": None})
    if pending.state != "continuation_pending":
        # Already applied, or a cancel owns the call: the version check
        # refuses this write and returns the stored call.
        return await cas(pending, call.state_version)
    # One write parks the call, so no pass can see it half parked.
    try:
        interaction_id = await hitl.create_or_replay(
            call=pending,
            interaction=interaction,
            interaction_fingerprint=fingerprint,
        )
    except ValueError:
        # The Agent reused a question id. Retrying cannot help: leave the call
        # to its deadline instead of raising again in every recovery cycle.
        await cas(pending, call.state_version)
        raise
    waiting = transition_call(
        pending,
        to_state=waiting_state,
        updated_at=datetime.now(UTC),
        pending_interaction_id=interaction_id,
        interaction_revision=1,
        interaction_fingerprint=fingerprint,
        claim_owner=None,
        claim_expires_at=None,
    )
    waiting = waiting.model_copy(update={"state_version": call.state_version + 1})
    persisted = await cas(waiting, call.state_version)
    # A pass that parked the call on this question first may stop before it
    # activates the question, so this one activates it too.
    if not parked_on_question(persisted):
        return persisted

    activated = await hitl.activate(
        interaction_id,
        call_record_id=persisted.call_record_id,
        interaction_fingerprint=fingerprint,
    )
    if activated not in {"accepted", "replayed"}:
        raise RecoverableCheckpointError(
            f"HITL interaction {interaction_id!r} could not be activated"
        )
    return persisted


async def _untyped_completed(
    call: AgentCallLedgerRecord,
    observation: NormalizedA2AObservation,
    *,
    cas: CasFn,
) -> AgentCallLedgerRecord:
    content = list(observation.content or [])
    if not content:
        content = [TextPart(text="The Agent requested additional input.")]
    result = ToolResult(
        call_id=call.invocation_id,
        tool_name=call.tool_name,
        status="completed",
        content=content,
        artifact_refs=list(observation.artifact_refs or []),
        error_code=None,
        error_message=None,
    )
    terminal = transition_call(
        call,
        to_state="completed",
        updated_at=datetime.now(UTC),
        terminal_result=result,
        terminal_result_digest=sha256(result.model_dump_json().encode()).hexdigest(),
        claim_owner=None,
        claim_expires_at=None,
    )
    return await cas(terminal, call.state_version)


async def _invalid_failed(
    call: AgentCallLedgerRecord,
    observation: NormalizedA2AObservation,
    *,
    cas: CasFn,
) -> AgentCallLedgerRecord:
    result = ToolResult(
        call_id=call.invocation_id,
        tool_name=call.tool_name,
        status="failed",
        content=[TextPart(text="The Agent returned invalid interaction metadata.")],
        artifact_refs=[],
        error_code="invalid_interaction_metadata",
        error_message="Agent interaction metadata was invalid.",
    )
    terminal = transition_call(
        call,
        to_state="failed",
        updated_at=datetime.now(UTC),
        terminal_result=result,
        terminal_result_digest=sha256(result.model_dump_json().encode()).hexdigest(),
        error_code="invalid_interaction_metadata",
        error_message="Agent interaction metadata was invalid.",
        claim_owner=None,
        claim_expires_at=None,
    )
    return await cas(terminal, call.state_version)


async def _load_hitl_run(record: AgentCallLedgerRecord, run_store: Any | None) -> Any:
    if run_store is None:
        return None
    return await run_store.load(record.run_id)


async def emit_hitl_request_events(
    *,
    record: AgentCallLedgerRecord,
    interaction: A2AInteractionSpec,
    interaction_id: str,
    hitl_delivery: Any | None,
    run_store: Any | None = None,
    canonical_control: CanonicalHITLControlPublisher | None = None,
    public_secret_values: tuple[str, ...] = (),
) -> None:
    run = await _load_hitl_run(record, run_store)
    canonical = run is not None
    if hitl_delivery is None:
        if canonical:
            raise RuntimeError("canonical HITL delivery is not bound")
        return
    if canonical and canonical_control is None:
        raise RuntimeError("canonical HITL control publisher is not bound")
    related_user_message_id = run.request.user_message_id if run is not None else None
    client_request_id = run.client_request_id if run is not None else None
    if canonical and (not related_user_message_id or not client_request_id):
        raise RuntimeError("canonical HITL request has no exact Turn root")
    message_id = public_activity_message_id(record, run)
    agent_label = (
        public_agent_label(
            record,
            run,
            secret_values=public_secret_values,
        )
        if canonical
        else None
    )
    request_ids: list[str] = []
    for index, question in enumerate(interaction.questions):
        request_ids.append(question.question_id)
        choices = list(question.choices) if question.choices else None
        event = HITLRequestEvent(
            conversation_id=record.conversation_id,
            run_id=record.run_id if canonical else None,
            request_id=question.question_id,
            message_id=message_id,
            source="agent",
            prompt=(
                _public_text(
                    question.prompt,
                    limit=4_000,
                    secret_values=public_secret_values,
                )
                if canonical
                else question.prompt
            ),
            prompt_type=prompt_type_for_question(question),
            **public_question_fields(
                question,
                secret_values=public_secret_values if canonical else None,
            ),
            choices=(
                [
                    _public_text(
                        choice,
                        limit=500,
                        secret_values=public_secret_values,
                    )
                    for choice in choices[:20]
                ]
                if canonical and choices
                else choices
            ),
            agent_id=None if canonical else record.agent_id,
            agent_label=agent_label,
            source_step_id=None if canonical else record.call_record_id,
            interaction_id=interaction_id,
            interaction_status=None if canonical else "pending",
            interaction_version=None if canonical else 1,
            question_count=len(interaction.questions),
            question_index=index,
            related_message_id=(None if canonical else related_user_message_id),
            related_user_message_id=(related_user_message_id if canonical else None),
            client_request_id=client_request_id,
        )
        await _emit_delivery_event(hitl_delivery, event, canonical=canonical)
    if canonical:
        assert canonical_control is not None
        await canonical_control(
            "run_waiting_input",
            record.run_id,
            interaction_id,
            request_ids,
        )


async def emit_hitl_resolved_events(
    *,
    record: AgentCallLedgerRecord,
    interaction: A2AInteractionSpec,
    interaction_id: str,
    status: str,
    hitl_delivery: Any | None,
    run_store: Any | None = None,
    canonical_control: CanonicalHITLControlPublisher | None = None,
    answer_ref: str | None = None,
    answers: list[HITLQuestionAnswer] | None = None,
    answered_by_client_id: str | None = None,
    answered_by_person: bool = False,
    public_secret_values: tuple[str, ...] = (),
) -> None:
    run = await _load_hitl_run(record, run_store)
    canonical = run is not None
    if hitl_delivery is None:
        if canonical:
            raise RuntimeError("canonical HITL delivery is not bound")
        return
    if canonical and status == "responded" and canonical_control is None:
        raise RuntimeError("canonical HITL control publisher is not bound")
    related_user_message_id = run.request.user_message_id if run is not None else None
    client_request_id = run.client_request_id if run is not None else None
    if canonical and (not related_user_message_id or not client_request_id):
        raise RuntimeError("canonical HITL response has no exact Turn root")
    message_id = public_activity_message_id(record, run)
    answered = {answer.question_id: answer.answer for answer in answers or ()}
    request_ids: list[str] = []
    for index, question in enumerate(interaction.questions):
        request_ids.append(question.question_id)
        given = answered.get(question.question_id)
        event = HITLResolvedEvent(
            conversation_id=record.conversation_id,
            run_id=record.run_id if canonical else None,
            request_id=question.question_id,
            message_id=message_id,
            source="agent",
            status=status,
            interaction_id=interaction_id,
            interaction_status=None if canonical else status,
            interaction_version=None if canonical else 1,
            question_count=len(interaction.questions),
            question_index=index,
            answer_ref=answer_ref if canonical else None,
            answer_text=(
                public_answer_text(question, given, secret_values=public_secret_values)
                or None
                if given is not None and status == "responded"
                else None
            ),
            answered_by=(
                ("client" if answered_by_client_id else "owner")
                if status == "responded"
                else None
            ),
            answered_by_client_id=(
                answered_by_client_id if status == "responded" else None
            ),
            answered_by_person=(
                answered_by_person
                if status == "responded" and answered_by_client_id
                else None
            ),
            related_message_id=(None if canonical else related_user_message_id),
            related_user_message_id=(related_user_message_id if canonical else None),
            client_request_id=client_request_id,
        )
        await _emit_delivery_event(hitl_delivery, event, canonical=canonical)
    if canonical and status == "responded":
        latest = await _load_hitl_run(record, run_store)
        if latest is None or latest.status in {"canceling", *TERMINAL_RUN_STATUSES}:
            return
        assert canonical_control is not None
        await canonical_control(
            "run_resumed",
            record.run_id,
            interaction_id,
            request_ids,
        )


__all__ = [
    "CanonicalHITLControlPublisher",
    "InteractionParkKind",
    "acknowledge_reply",
    "continuation_in_flight",
    "emit_hitl_request_events",
    "emit_hitl_resolved_events",
    "held_reply",
    "park_call_for_interaction",
    "public_activity_message_id",
    "public_agent_label",
    "unproven_re_ask",
]
